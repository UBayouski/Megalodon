"""Manage the category list and the documents filed under it.

    python categories.py list                       # current categories with document counts
    python categories.py pending                    # categories the classifier proposed
    python categories.py approve NAME [-d "desc"]   # add to categories.md and file the waiting documents
    python categories.py reject NAME                # drop the proposal (documents stay in _unsorted)
    python categories.py merge FROM INTO            # move FROM's documents into INTO, remove FROM
    python categories.py rename OLD NEW
    python categories.py refile [--all]             # re-classify _unsorted documents (or every document)
    python categories.py assign ID NAME [-d "desc"] # move one document to a category (created if new)
    python categories.py review                     # documents filed by policy or still unsorted
    python categories.py sync [--apply]             # reconcile the database with files moved by hand in the archive
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import db
import llm
from common import (append_category, find_category, load_categories, load_config, remove_category, unique_path)


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def move_doc(con, cfg, doc_id: int, folder: str, status: str = "filed") -> None:
    d = con.execute("SELECT current_path, filename FROM documents WHERE id=?", (doc_id,)).fetchone()
    src = Path(d["current_path"])
    dest_dir = Path(cfg["paths"]["archive"]) / folder
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = unique_path(dest_dir / (d["filename"] or src.name))
    if src.exists():
        shutil.move(str(src), str(dest))
    else:
        print(f"[warn] #{doc_id}: file missing at {src}; updating record only", file=sys.stderr)
    con.execute("UPDATE documents SET current_path=?, filename=?, category=?, status=?, filed_at=? WHERE id=?",
                (str(dest), dest.name, folder, status, now(), doc_id))
    con.commit()


def cmd_list(con, cfg) -> int:
    counts = {r["category"]: r["n"] for r in con.execute(
        "SELECT category, COUNT(*) AS n FROM documents GROUP BY category")}
    for c in load_categories(cfg["paths"]["categories"]):
        print(f"{counts.get(c.name, 0):5}  {c.name:16} {c.description}")
    print(f"{counts.get(cfg['paths']['unsorted'], 0):5}  {cfg['paths']['unsorted']:16} (awaiting review)")
    return 0


def cmd_pending(con, cfg) -> int:
    rows = con.execute(
        """SELECT name, MAX(description) AS description, COUNT(*) AS n, GROUP_CONCAT(document_id) AS docs
           FROM pending_categories WHERE status='pending' GROUP BY lower(name) ORDER BY n DESC""").fetchall()
    if not rows:
        print("no pending category proposals")
        return 0
    for r in rows:
        print(f"{r['n']:3}x  {r['name']:20} {r['description']}   docs: {r['docs']}")
    return 0


def cmd_approve(con, cfg, name: str, description: str | None) -> int:
    cats = load_categories(cfg["paths"]["categories"])
    existing = find_category(cats, name)
    if not existing:
        if not description:
            row = con.execute("SELECT description FROM pending_categories WHERE lower(name)=lower(?) "
                              "AND description != '' ORDER BY id DESC LIMIT 1", (name,)).fetchone()
            description = row["description"] if row else ""
        append_category(cfg["paths"]["categories"], name, description)
        print(f"added category {name!r}")
        canonical = name
    else:
        canonical = existing.name
        print(f"category {canonical!r} already exists; filing pending documents into it")
    docs = con.execute("SELECT id FROM documents WHERE status='unsorted' AND lower(proposed_category)=lower(?)",
                       (name,)).fetchall()
    for d in docs:
        move_doc(con, cfg, d["id"], canonical)
        print(f"  filed #{d['id']} -> {canonical}")
    con.execute("UPDATE pending_categories SET status='approved' WHERE lower(name)=lower(?)", (name,))
    con.commit()
    return 0


def cmd_reject(con, cfg, name: str) -> int:
    n = con.execute("UPDATE pending_categories SET status='rejected' WHERE lower(name)=lower(?) AND status='pending'",
                    (name,)).rowcount
    con.commit()
    print(f"rejected {n} proposal(s) for {name!r}; run `refile` to re-classify the documents")
    return 0


def cmd_merge(con, cfg, src: str, dst: str) -> int:
    cats = load_categories(cfg["paths"]["categories"])
    s, d = find_category(cats, src), find_category(cats, dst)
    if not d:
        print(f"target category {dst!r} does not exist")
        return 1
    docs = con.execute("SELECT id FROM documents WHERE category=?", (s.name if s else src,)).fetchall()
    for r in docs:
        move_doc(con, cfg, r["id"], d.name)
    con.execute("UPDATE documents SET proposed_category=? WHERE lower(proposed_category)=lower(?)", (d.name, src))
    con.commit()
    if s:
        remove_category(cfg["paths"]["categories"], s.name)
        old_dir = Path(cfg["paths"]["archive"]) / s.name
        if old_dir.exists() and not any(old_dir.iterdir()):
            old_dir.rmdir()
    print(f"moved {len(docs)} document(s) from {src!r} into {d.name!r}")
    return 0


def cmd_rename(con, cfg, old: str, new: str) -> int:
    cats = load_categories(cfg["paths"]["categories"])
    c = find_category(cats, old)
    if not c:
        print(f"category {old!r} does not exist")
        return 1
    remove_category(cfg["paths"]["categories"], c.name)
    append_category(cfg["paths"]["categories"], new, c.description)
    docs = con.execute("SELECT id FROM documents WHERE category=?", (c.name,)).fetchall()
    for r in docs:
        move_doc(con, cfg, r["id"], new)
    old_dir = Path(cfg["paths"]["archive"]) / c.name
    if old_dir.exists() and not any(old_dir.iterdir()):
        old_dir.rmdir()
    print(f"renamed {c.name!r} -> {new!r}, moved {len(docs)} document(s)")
    return 0


def cmd_refile(con, cfg, everything: bool) -> int:
    cats = load_categories(cfg["paths"]["categories"])
    min_conf = float(cfg["llm"].get("min_confidence", 0.7))
    where = "" if everything else "WHERE status='unsorted'"
    docs = con.execute(f"SELECT id, original_name, category FROM documents {where}").fetchall()
    for d in docs:
        text = "\n\n".join(f"--- page {p['page_no']} ---\n{p['text']}" for p in con.execute(
            "SELECT page_no, text FROM pages WHERE document_id=? ORDER BY page_no", (d["id"],)))
        meta = llm.classify(text, d["original_name"], cats, cfg["llm"])
        match = find_category(cats, meta["category"])
        con.execute("UPDATE documents SET proposed_category=?, category_confidence=?, summary=?, keywords=? WHERE id=?",
                    (meta["category"], meta["confidence"], meta["summary"], " ".join(meta["keywords"]), d["id"]))
        if match and not meta["category_is_new"] and meta["confidence"] >= min_conf:
            if match.name != d["category"]:
                move_doc(con, cfg, d["id"], match.name)
            print(f"#{d['id']}: {match.name} ({meta['confidence']:.2f})")
        else:
            if d["category"] != cfg["paths"]["unsorted"]:
                move_doc(con, cfg, d["id"], cfg["paths"]["unsorted"], status="unsorted")
            if meta["category_is_new"] and meta["category"]:
                con.execute("INSERT INTO pending_categories (name, description, document_id, created_at) "
                            "VALUES (?,?,?,?)", (meta["category"], meta.get("new_category_description") or "",
                                                  d["id"], now()))
            print(f"#{d['id']}: still unsorted (proposed {meta['category']!r}, {meta['confidence']:.2f})")
        con.commit()
    print(f"re-classified {len(docs)} document(s)")
    return 0


def cmd_assign(con, cfg, doc_id: int, name: str, description: str | None) -> int:
    """Move one document into a category through the pipeline, creating the category if needed."""
    d = con.execute("SELECT id, category FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not d:
        print(f"no document #{doc_id}")
        return 1
    cats = load_categories(cfg["paths"]["categories"])
    match = find_category(cats, name)
    if match:
        target = match.name
    else:
        append_category(cfg["paths"]["categories"], name, description or "")
        target = name
        print(f"created category {name!r}")
    move_doc(con, cfg, doc_id, target)
    con.execute("UPDATE documents SET needs_review=0 WHERE id=?", (doc_id,))
    con.commit()
    print(f"#{doc_id}: {d['category']} -> {target}")
    return 0


def cmd_review(con, cfg) -> int:
    rows = con.execute(
        "SELECT id, doc_date, category, proposed_category, category_confidence, filename FROM documents "
        "WHERE needs_review=1 OR status='unsorted' ORDER BY category, doc_date").fetchall()
    if not rows:
        print("nothing waiting for review")
        return 0
    for r in rows:
        print(f"{r['id']:5}  {r['doc_date'] or 'undated':10}  {r['category']:14}  "
              f"(proposed {r['proposed_category']!r}, {r['category_confidence']:.2f})  {r['filename']}")
    print(f"{len(rows)} document(s); fix with: python categories.py assign ID CATEGORY")
    return 0


def cmd_sync(con, cfg, apply: bool) -> int:
    """Reconcile the database with files moved or renamed by hand inside the archive folder."""
    import hashlib

    archive = Path(cfg["paths"]["archive"])
    if not archive.is_dir():
        print(f"archive folder not found: {archive}")
        return 1
    def digest(path: Path) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    rows = con.execute("SELECT id, sha256, filed_sha256, current_path, category, status FROM documents").fetchall()
    by_sha = {}
    for r in rows:
        by_sha[r["sha256"]] = r
        if r["filed_sha256"]:
            by_sha[r["filed_sha256"]] = r
        elif Path(r["current_path"]).is_file():          # older row: learn the archived file's hash now
            fh = digest(Path(r["current_path"]))
            by_sha[fh] = r
            if apply:
                con.execute("UPDATE documents SET filed_sha256=? WHERE id=?", (fh, r["id"]))
    seen, moved, unknown = set(), [], []
    for f in archive.rglob("*.pdf"):
        if f.name.startswith("~$"):
            continue
        fh = digest(f)
        row = by_sha.get(fh)
        if not row:
            unknown.append(f)
            continue
        seen.add(row["id"])
        rel = f.relative_to(archive)
        folder = rel.parts[0] if len(rel.parts) > 1 else ""
        if str(f) != row["current_path"] or folder != row["category"]:
            moved.append((row, f, folder, fh))
    missing = [r for r in rows if r["id"] not in seen and r["status"] != "ingested"]

    # last resort: an unknown file and a missing row with the same generated filename are the same document
    # (covers rows from before filed_sha256 existed whose file was moved)
    by_name = {Path(r["current_path"]).name: r for r in missing}
    still_unknown = []
    for f in unknown:
        row = by_name.pop(f.name, None)
        if row:
            rel = f.relative_to(archive)
            moved.append((row, f, rel.parts[0] if len(rel.parts) > 1 else "", digest(f)))
            missing.remove(row)
        else:
            still_unknown.append(f)
    unknown = still_unknown

    for row, f, folder, fh in moved:
        print(f"[moved] #{row['id']}: {row['category']}/{Path(row['current_path']).name} -> {folder}/{f.name}")
        if apply:
            status = "unsorted" if folder == cfg["paths"]["unsorted"] else "filed"
            con.execute("UPDATE documents SET current_path=?, filename=?, category=?, status=?, needs_review=0, "
                        "filed_sha256=? WHERE id=?", (str(f), f.name, folder, status, fh, row["id"]))
            cats = load_categories(cfg["paths"]["categories"])
            if folder and folder != cfg["paths"]["unsorted"] and not find_category(cats, folder):
                append_category(cfg["paths"]["categories"], folder, "")
                print(f"[category] added {folder!r} to categories.md (add a description)")
    for f in unknown:
        print(f"[unknown] {f.relative_to(archive)}  (not in the database; drop it in the inbox to ingest)")
    for r in missing:
        print(f"[missing] #{r['id']}: file gone from {r['current_path']}")
    if apply:
        con.commit()
    print(f"{len(moved)} moved, {len(unknown)} unknown, {len(missing)} missing"
          + ("" if apply else "   (dry run; add --apply to update the database)"))
    return 0


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("assign"); p.add_argument("id", type=int); p.add_argument("name"); p.add_argument("-d", "--description")
    sub.add_parser("review")
    p = sub.add_parser("sync"); p.add_argument("--apply", action="store_true")
    sub.add_parser("list")
    sub.add_parser("pending")
    p = sub.add_parser("approve"); p.add_argument("name"); p.add_argument("-d", "--description")
    p = sub.add_parser("reject"); p.add_argument("name")
    p = sub.add_parser("merge"); p.add_argument("src"); p.add_argument("dst")
    p = sub.add_parser("rename"); p.add_argument("old"); p.add_argument("new")
    p = sub.add_parser("refile"); p.add_argument("--all", action="store_true")
    args = ap.parse_args()

    cfg = load_config()
    con = db.connect(cfg["paths"]["db"])
    match args.cmd:
        case "list": return cmd_list(con, cfg)
        case "pending": return cmd_pending(con, cfg)
        case "approve": return cmd_approve(con, cfg, args.name, args.description)
        case "reject": return cmd_reject(con, cfg, args.name)
        case "merge": return cmd_merge(con, cfg, args.src, args.dst)
        case "rename": return cmd_rename(con, cfg, args.old, args.new)
        case "refile": return cmd_refile(con, cfg, args.all)
        case "assign": return cmd_assign(con, cfg, args.id, args.name, args.description)
        case "review": return cmd_review(con, cfg)
        case "sync": return cmd_sync(con, cfg, args.apply)
    return 2


if __name__ == "__main__":
    sys.exit(main())
