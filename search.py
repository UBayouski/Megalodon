"""Keyword search over the archive. Each term is searched in page text and in document summaries/keywords;
the ranked lists are merged with Reciprocal Rank Fusion so documents hit by several terms float up.

    python search.py "oil change" "oil filter" "lubrication service" camaro
    python search.py --category Vehicle --since 2023-01-01 "invoice"
    python search.py --json "oil change" camaro          # machine-readable
    python search.py --question "oil change on the camaro" "oil change" camaro   # logs the question
    python search.py --show 12                            # metadata + full text of document 12
    python search.py --related 12                         # documents about the same vehicle, account or visit
    python search.py --list [--category X]                # inventory

Term semantics:
  "mercedes service"     one term: documents containing both words anywhere (default)
  mercedes service       two terms: documents containing either, ranked higher when both
  --all                  a document must match every term
  --min-terms 2          a document must match at least two terms
  --phrase               multi-word terms must appear verbatim, words adjacent and in order
  camar*                 prefix match; NEAR(oil change, 5), OR, NOT pass through to FTS5 untouched
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone

import db
from common import load_config

PER_LIST = 60
RRF_K = 60


def fts_query(term: str, phrase: bool = False) -> str:
    """A plain multi-word term matches documents containing all of its words, anywhere on the page.
    With phrase=True it must appear verbatim. FTS5 syntax (quotes, *, NEAR, OR, NOT) passes through."""
    if any(tok in term for tok in ("*", '"', "NEAR(", " OR ", " AND ", " NOT ")):
        return term
    words = [w.replace('"', '""') for w in term.split()]
    if phrase:
        return '"' + " ".join(words) + '"'
    return " ".join(f'"{w}"' for w in words)        # implicit AND between quoted words


def rrf(rankings: list[list[int]], k: int = RRF_K) -> dict[int, float]:
    scores: dict[int, float] = defaultdict(float)
    for ranked in rankings:
        for rank, doc_id in enumerate(ranked, 1):
            scores[doc_id] += 1.0 / (k + rank)
    return scores


def eligibility(category: str | None, since: str | None, until: str | None) -> tuple[str, list[str]]:
    """SQL (" AND ..." on documents d) and parameters for the category and date filters.

    doc_date may be YYYY-MM-DD, YYYY-MM or YYYY, and so may --since and --until. A partial date stands
    for the whole month or year, and a document qualifies when its period overlaps the requested range:
    one dated just "2024" is found by --since 2024-06-01, since nothing says it is older. Padding with
    "-99-99" turns a date into the end of its period for plain string comparison. Undated documents are
    left out whenever a date filter is given."""
    sql, params = "", []
    if category:
        sql += " AND d.category = ? COLLATE NOCASE"
        params.append(category)
    if since:
        sql += " AND substr(d.doc_date || '-99-99', 1, 10) >= ?"
        params.append(since)
    if until:
        sql += " AND d.doc_date <= ?"
        params.append((until + "-99-99")[:10])
    return sql, params


def search(con, terms: list[str], limit: int, category: str | None, since: str | None, until: str | None,
           phrase: bool = False, min_terms: int = 1):
    rankings: list[list[int]] = []
    best_page: dict[int, tuple[int, str]] = {}     # doc_id -> (page_no, snippet)
    hit_terms: dict[int, set[str]] = defaultdict(set)

    # The filters go into both queries, ahead of the cutoff: applied afterwards, sixty hits from other
    # categories would push the one wanted document out before it was ever looked at.
    eligible, eligible_params = eligibility(category, since, until)
    for term in terms:
        q = fts_query(term, phrase)
        try:
            # One row per document, its best page, so a long document cannot fill the list by itself.
            # FTS5 ranks only in a plain query, so the pages are read in rank order until enough
            # different documents have turned up, and the snippets are fetched for those pages alone.
            best: dict[int, tuple[int, int]] = {}       # doc_id -> (pages rowid, page_no), in rank order
            for r in con.execute(
                    f"""SELECT p.document_id AS doc_id, p.page_no, p.id AS page_id
                        FROM pages_fts JOIN pages p ON p.id = pages_fts.rowid
                                       JOIN documents d ON d.id = p.document_id
                        WHERE pages_fts MATCH ?{eligible} ORDER BY bm25(pages_fts)""",
                    (q, *eligible_params)):
                if r["doc_id"] not in best:
                    best[r["doc_id"]] = (r["page_id"], r["page_no"])
                    if len(best) >= PER_LIST:
                        break
            snippets = {r["rowid"]: r["snip"] for r in con.execute(
                f"""SELECT rowid, snippet(pages_fts, 0, '[', ']', ' ... ', 14) AS snip FROM pages_fts
                    WHERE pages_fts MATCH ? AND rowid IN ({','.join('?' * len(best))})""",
                (q, *(page_id for page_id, _ in best.values())))} if best else {}
            page_rows = [{"doc_id": doc_id, "page_no": page_no, "snip": snippets.get(page_id, "")}
                         for doc_id, (page_id, page_no) in best.items()]
            doc_rows = con.execute(
                f"""SELECT d.id AS doc_id FROM docs_fts JOIN documents d ON d.id = docs_fts.rowid
                    WHERE docs_fts MATCH ?{eligible}
                    ORDER BY bm25(docs_fts, 3.0, 2.0, 2.0, 1.0, 1.0, 1.0) LIMIT ?""",
                (q, *eligible_params, PER_LIST),
            ).fetchall()
        except Exception as e:
            print(f"[skip] bad term {term!r}: {e}", file=sys.stderr)
            continue
        seen, ranked = set(), []
        for r in page_rows:
            hit_terms[r["doc_id"]].add(term)
            if r["doc_id"] not in best_page:
                best_page[r["doc_id"]] = (r["page_no"], r["snip"])
            if r["doc_id"] not in seen:
                seen.add(r["doc_id"])
                ranked.append(r["doc_id"])
        rankings.append(ranked)
        ranked_docs = []
        for r in doc_rows:
            hit_terms[r["doc_id"]].add(term)
            ranked_docs.append(r["doc_id"])
        rankings.append(ranked_docs)

    scores = rrf(rankings)
    if not scores:
        return []
    ids = list(scores)
    placeholders = ",".join("?" * len(ids))
    docs = {r["id"]: r for r in con.execute(
        f"SELECT id, filename, current_path, category, doc_date, doc_type, title, parties, summary "
        f"FROM documents WHERE id IN ({placeholders})", ids)}

    out = []
    for doc_id in sorted(scores, key=scores.get, reverse=True):
        d = docs.get(doc_id)
        if not d or len(hit_terms[doc_id]) < min_terms:
            continue
        page_no, snip = best_page.get(doc_id, (None, None))
        out.append({
            "id": doc_id, "score": round(scores[doc_id], 4), "matched_terms": sorted(hit_terms[doc_id]),
            "filename": d["filename"], "path": d["current_path"], "category": d["category"],
            "date": d["doc_date"], "type": d["doc_type"], "title": d["title"],
            "parties": json.loads(d["parties"] or "[]"), "summary": d["summary"],
            "page": page_no, "snippet": re.sub(r"\s+", " ", snip or "").strip(),
        })
        if len(out) >= limit:
            break
    return out


# ---------------------------------------------------------------- related documents

_NUMBER = re.compile(r"(?<![A-Za-z0-9])\d(?:[\d.,/\-: ]*\d)?(?![A-Za-z0-9])")   # not the digits inside a code
_CODE = re.compile(r"\b[A-Z0-9]{11,17}\b")
_PHONE = re.compile(r"\(?\b\d{3}\)?[\s.\-]{1,2}\d{3}[\s.\-]\d{4}\b|\b\d{3}[.\-]\d{4}\b")
_VIN = re.compile(r"[A-HJ-NPR-Z0-9]{17}")           # 17 characters, never I, O or Q
RELATED_MAX_SHARE = 0.15    # an identifier in more of the archive than this is boilerplate (a phone number)


def identifiers(text: str) -> set[str]:
    """Things printed on a page that name one object or one event: invoice, order, account and policy
    numbers (6 to 12 digits once the separators are dropped) and long codes such as a VIN.
    Phone numbers are dropped first: every letterhead has one and it identifies nothing."""
    text = _PHONE.sub(" ", text)
    found = set()
    for m in _NUMBER.findall(text):
        for part in re.split(r"\s+", m):            # "853423  05/02/2019" is two numbers, not one
            digits = re.sub(r"\D", "", part)
            if 6 <= len(digits) <= 12 and not re.fullmatch(r"\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}", part):
                found.add(digits)
    for code in _CODE.findall(text.upper()):
        if re.search(r"\d", code) and re.search(r"[A-Z]", code):
            found.add(code)
    return found


def _same_period(a: str | None, b: str | None) -> bool:
    """2018-07 and 2018-07-20 can be the same day; 2018-07-20 and 2018-07-27 cannot."""
    return bool(a and b) and (a.startswith(b) or b.startswith(a))


def related(con, doc_id: int, limit: int = 15) -> list[dict] | None:
    """Documents that look like they are about the same thing as this one. Computed on the spot from
    the page text, nothing is stored, so it is never out of date.

    Two kinds of link, and the difference matters. A number found only in documents of one date names
    an occasion: one service visit's invoice, work order and card receipt share the invoice number and
    nothing dated otherwise does. A number found across dates names something lasting: a vehicle, an
    account, a customer file, but also a dealer's licence number or a part number, which is why those
    links rank lower and need a look. Rarer numbers count for more, and one found in more than
    RELATED_MAX_SHARE of the archive is ignored (a VIN is exempt: one car's papers can be a large part
    of a small archive). The same full date in the same category also counts as the same occasion.

    It is a hint for a person to check. OCR misreads a digit often enough that a missing link proves
    nothing."""
    docs = {r["id"]: r for r in con.execute(
        "SELECT id, filename, current_path, category, doc_date, doc_type, title FROM documents")}
    if doc_id not in docs:
        return None
    where: dict[str, dict[int, int]] = {}           # identifier -> {doc_id: first page it is on}
    for r in con.execute("SELECT document_id, page_no, text FROM pages ORDER BY document_id, page_no"):
        for ident in identifiers(r["text"]):
            where.setdefault(ident, {}).setdefault(r["document_id"], r["page_no"])

    me, n = docs[doc_id], len(docs)
    most = max(3, int(n * RELATED_MAX_SHARE))
    occasion: dict[int, float] = {}
    lasting: dict[int, float] = {}
    shared: dict[int, list[dict]] = {}
    for ident, found in where.items():
        df = len(found)
        if doc_id not in found or df < 2 or (df > most and not _VIN.fullmatch(ident)):
            continue
        one_date = all(_same_period(docs[d]["doc_date"], me["doc_date"]) for d in found if d != doc_id)
        weight = math.log(n / df) + 0.1
        for other, page in found.items():
            if other == doc_id:
                continue
            bucket = occasion if one_date else lasting
            bucket[other] = bucket.get(other, 0.0) + weight
            shared.setdefault(other, []).append({"value": ident, "page": page, "page_here": found[doc_id],
                                                 "in_documents": df, "one_date": one_date})
    same_day = set()
    if me["doc_date"] and len(me["doc_date"]) == 10:
        for other, d in docs.items():
            if other != doc_id and d["doc_date"] == me["doc_date"] and d["category"] == me["category"]:
                same_day.add(other)
                occasion[other] = occasion.get(other, 0.0) + 1.0

    out = []
    for other in sorted(set(occasion) | set(lasting),
                        key=lambda d: (-occasion.get(d, 0.0), -lasting.get(d, 0.0)))[:limit]:
        d = docs[other]
        out.append({"id": other, "same_occasion": other in occasion,
                    "score": round(occasion.get(other, 0.0) or lasting.get(other, 0.0), 2),
                    "filename": d["filename"], "path": d["current_path"], "category": d["category"],
                    "date": d["doc_date"], "type": d["doc_type"], "title": d["title"],
                    "same_date": other in same_day,
                    "shared": sorted(shared.get(other, []), key=lambda s: (not s["one_date"], s["in_documents"]))})
    return out


def show_related(con, doc_id: int, limit: int, as_json: bool) -> int:
    results = related(con, doc_id, limit)
    if results is None:
        print(f"no document #{doc_id}")
        return 1
    if as_json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    if not results:
        print(f"nothing in the archive shares an identifier or a date with #{doc_id}")
        return 0
    heading = None
    for r in results:
        if r["same_occasion"] != heading:
            heading = r["same_occasion"]
            print("Same occasion (same date, or a number found on that date only):" if heading
                  else "\nSame vehicle, account or issuer (numbers found across dates; check them):")
        print(f"#{r['id']:<4} {r['score']:5.2f}  {r['date'] or 'undated':10} {r['category'] or '':12} {r['filename']}")
        why = ["same date and category"] if r["same_date"] else []
        why += [f"{s['value']} (p.{s['page']}, in {s['in_documents']} documents)" for s in r["shared"][:3]]
        if len(r["shared"]) > 3:
            why.append(f"and {len(r['shared']) - 3} more")
        print(f"       shares: {'; '.join(why)}")
    return 0


def show(con, doc_id: int) -> int:
    d = con.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not d:
        print(f"no document #{doc_id}")
        return 1
    for k in ("id", "filename", "current_path", "original_name", "category", "proposed_category",
              "category_confidence", "doc_date", "doc_type", "title", "parties", "language", "page_count",
              "ocr_pages", "status", "ingested_at"):
        print(f"{k:20} {d[k]}")
    print(f"{'summary':20} {d['summary']}")
    print(f"{'keywords':20} {d['keywords']}")
    for p in con.execute("SELECT page_no, ocr, text FROM pages WHERE document_id=? ORDER BY page_no", (doc_id,)):
        print(f"\n===== page {p['page_no']}{' (OCR)' if p['ocr'] else ''} =====\n{p['text']}")
    return 0


def list_docs(con, category: str | None) -> int:
    where, params = "", []
    if category:
        where, params = "WHERE category = ?", [category]
    rows = con.execute(f"SELECT id, doc_date, category, filename, status FROM documents {where} "
                       f"ORDER BY category, doc_date", params).fetchall()
    for r in rows:
        print(f"{r['id']:5}  {r['doc_date'] or 'undated':10}  {r['category'] or '':14}  {r['filename']}  [{r['status']}]")
    print(f"{len(rows)} documents")
    return 0


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("terms", nargs="*")
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--category")
    ap.add_argument("--since", help="dated on or after YYYY-MM-DD (YYYY-MM or YYYY also work)")
    ap.add_argument("--until", help="dated on or before YYYY-MM-DD (YYYY-MM or YYYY also work)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--phrase", action="store_true", help="multi-word terms must appear verbatim")
    ap.add_argument("--all", action="store_true", help="a document must match every term")
    ap.add_argument("--min-terms", type=int, default=1, metavar="N", help="a document must match at least N terms")
    ap.add_argument("--question", help="the original natural-language question, stored in search_log")
    ap.add_argument("--show", type=int, metavar="ID")
    ap.add_argument("--related", type=int, metavar="ID",
                    help="documents sharing an invoice, account or vehicle number, or a date, with this one")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()

    cfg = load_config()
    con = db.connect(cfg["paths"]["db"])
    if args.show:
        return show(con, args.show)
    if args.related:
        return show_related(con, args.related, args.limit, args.json)
    if args.list:
        return list_docs(con, args.category)
    if not args.terms:
        ap.print_help()
        return 2

    min_terms = len(args.terms) if args.all else max(1, args.min_terms)
    results = search(con, args.terms, args.limit, args.category, args.since, args.until,
                     phrase=args.phrase, min_terms=min_terms)
    con.execute("INSERT INTO search_log (question, terms, result_ids, created_at) VALUES (?,?,?,?)",
                (args.question, json.dumps(args.terms, ensure_ascii=False),
                 json.dumps([r["id"] for r in results]), datetime.now(timezone.utc).isoformat(timespec="seconds")))
    con.commit()

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0
    if not results:
        print("no matches")
        return 0
    for r in results:
        page = f" p.{r['page']}" if r["page"] else ""
        print(f"#{r['id']:<4} {r['score']:.4f}  {r['date'] or 'undated':10} {r['category'] or '':12} {r['filename']}{page}")
        print(f"       terms: {', '.join(r['matched_terms'])}")
        if r["snippet"]:
            print(f"       {r['snippet']}")
        print(f"       {r['path']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
