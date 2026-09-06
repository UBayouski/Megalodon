"""Keyword search over the archive. Each term is searched in page text and in document summaries/keywords;
the ranked lists are merged with Reciprocal Rank Fusion so documents hit by several terms float up.

    python search.py "oil change" "oil filter" "lubrication service" camaro
    python search.py --category Vehicle --since 2023-01-01 "invoice"
    python search.py --json "oil change" camaro          # machine-readable
    python search.py --question "oil change on the camaro" "oil change" camaro   # logs the question
    python search.py --show 12                            # metadata + full text of document 12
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


def search(con, terms: list[str], limit: int, category: str | None, since: str | None, until: str | None,
           phrase: bool = False, min_terms: int = 1):
    rankings: list[list[int]] = []
    best_page: dict[int, tuple[int, str]] = {}     # doc_id -> (page_no, snippet)
    hit_terms: dict[int, set[str]] = defaultdict(set)

    for term in terms:
        q = fts_query(term, phrase)
        try:
            page_rows = con.execute(
                """SELECT p.document_id AS doc_id, p.page_no,
                          snippet(pages_fts, 0, '[', ']', ' ... ', 14) AS snip
                   FROM pages_fts JOIN pages p ON p.id = pages_fts.rowid
                   WHERE pages_fts MATCH ? ORDER BY bm25(pages_fts) LIMIT ?""",
                (q, PER_LIST),
            ).fetchall()
            doc_rows = con.execute(
                """SELECT d.id AS doc_id FROM docs_fts JOIN documents d ON d.id = docs_fts.rowid
                   WHERE docs_fts MATCH ? ORDER BY bm25(docs_fts, 3.0, 2.0, 2.0, 1.0, 1.0, 1.0) LIMIT ?""",
                (q, PER_LIST),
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
    where, params = [f"id IN ({placeholders})"], list(ids)
    if category:
        where.append("category = ?")
        params.append(category)
    if since:
        where.append("doc_date >= ?")
        params.append(since)
    if until:
        where.append("doc_date <= ?")
        params.append(until)
    docs = {r["id"]: r for r in con.execute(
        f"SELECT id, filename, current_path, category, doc_date, doc_type, title, parties, summary "
        f"FROM documents WHERE {' AND '.join(where)}", params)}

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
    ap.add_argument("--since", help="doc_date >= YYYY-MM-DD")
    ap.add_argument("--until", help="doc_date <= YYYY-MM-DD")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--phrase", action="store_true", help="multi-word terms must appear verbatim")
    ap.add_argument("--all", action="store_true", help="a document must match every term")
    ap.add_argument("--min-terms", type=int, default=1, metavar="N", help="a document must match at least N terms")
    ap.add_argument("--question", help="the original natural-language question, stored in search_log")
    ap.add_argument("--show", type=int, metavar="ID")
    ap.add_argument("--list", action="store_true")
    args = ap.parse_args()

    cfg = load_config()
    con = db.connect(cfg["paths"]["db"])
    if args.show:
        return show(con, args.show)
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
