"""Correct a document that is already filed, keeping the file, its row and the search index in step.

    python fix.py meta ID [--date YYYY-MM-DD] [--title TEXT] [--type TEXT] [--parties "A; B"] [--filename NAME]
        Change the date, title, type or parties the classifier got wrong. A generated file name
        (YYYY-MM-DD_type_party_title.pdf) is rebuilt to match; a name a person chose is left alone;
        --filename sets it outright. The file stays in its folder; use `categories.py assign` to change
        the category.

    python fix.py reocr ID [ID ...] | --all  [--dry-run] [--languages eng+rus] [--pages 4,5]
        Read the text again from the untouched copy in originals/, for pages that came out garbled or the
        wrong way up, or that are in a language the archive is not normally read in (--languages applies
        to these documents only; the language data must be installed). A second language adds stray letters
        to pages that are not in it, so name the pages with --pages when only some are. Only pages whose text changes are rewritten. If a page's turn changes, the archived
        PDF is rebuilt from the original so it displays upright. No model call: summary and keywords stay.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from pathlib import Path

import db
import ocr
from common import load_config, unique_path
from ingest import build_filename, owner_names, sha256_of

DATE = re.compile(r"\d{4}(-\d{2}(-\d{2})?)?")


def get_doc(con, doc_id: int):
    d = con.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    if not d:
        sys.exit(f"no document #{doc_id}")
    return d


def cmd_meta(con, cfg, args) -> int:
    d = get_doc(con, args.id)
    if args.date and not DATE.fullmatch(args.date):
        sys.exit("--date must be YYYY-MM-DD, YYYY-MM or YYYY")
    if not (args.date or args.title or args.type or args.filename or args.parties):
        sys.exit("nothing to change: give --date, --title, --type, --parties or --filename")
    owners = owner_names(cfg)
    before = {"doc_date": d["doc_date"], "doc_type": d["doc_type"], "title": d["title"],
              "parties": json.loads(d["parties"] or "[]")}
    meta = dict(before)
    if args.date:
        meta["doc_date"] = args.date
    if args.type:
        meta["doc_type"] = args.type
    if args.title:
        meta["title"] = args.title
    if args.parties:
        meta["parties"] = [p.strip() for p in args.parties.split(";") if p.strip()]

    src = Path(d["current_path"])
    if args.filename:
        filename = args.filename
    elif src.stem.rstrip("0123456789").rstrip("_") + ".pdf" == build_filename(before, owners) \
            or src.name == build_filename(before, owners):
        filename = build_filename(meta, owners)     # the name was generated: keep it in step
    else:
        filename = src.name                         # the name was chosen by a person: leave it alone
    if not filename.lower().endswith(".pdf"):
        filename += ".pdf"

    dest = src
    if filename != src.name:
        if not src.exists():
            sys.exit(f"#{args.id}: file missing at {src}; run `categories.py sync` first")
        dest = unique_path(src.with_name(filename))
        src.rename(dest)
    con.execute("UPDATE documents SET doc_date=?, doc_type=?, title=?, parties=?, filename=?, current_path=? "
                "WHERE id=?", (meta["doc_date"], meta["doc_type"], meta["title"],
                               json.dumps(meta["parties"], ensure_ascii=False), dest.name, str(dest), args.id))
    con.commit()
    for label, key in (("date", "doc_date"), ("type", "doc_type"), ("title", "title"), ("parties", "parties")):
        if meta[key] != before[key]:
            print(f"#{args.id} {label}: {before[key]} -> {meta[key]}")
    print(f"#{args.id} file: {src.name}\n{'':>{len(str(args.id)) + 5}}-> {dest.name}" if dest != src
          else f"#{args.id} file name unchanged")
    return 0


def reocr(con, cfg, doc_id: int, dry_run: bool = False, languages: str | None = None,
          only_pages: set[int] | None = None) -> bool:
    """Returns True if anything changed (or would, with dry_run)."""
    d = get_doc(con, doc_id)
    original, filed = Path(d["original_path"]), Path(d["current_path"])
    if not original.is_file():
        print(f"[error] #{doc_id}: original missing at {original}", file=sys.stderr)
        return False
    ocr_cfg = dict(cfg["ocr"], languages=languages) if languages else cfg["ocr"]
    doc = ocr.open_as_pdf(original)
    pages = ocr.extract_pages(doc, ocr_cfg)
    doc.close()
    old = {r["page_no"]: r for r in con.execute("SELECT * FROM pages WHERE document_id=?", (doc_id,))}
    if set(old) != {p["page_no"] for p in pages}:
        print(f"[error] #{doc_id}: page count differs from the record; not touched", file=sys.stderr)
        return False

    if only_pages:      # keep every other page exactly as recorded, turn included
        pages = [p if p["page_no"] in only_pages else
                 {"page_no": p["page_no"], "text": old[p["page_no"]]["text"], "ocr": bool(old[p["page_no"]]["ocr"]),
                  "rotation": old[p["page_no"]]["rotation"]} for p in pages]
    changed = [p for p in pages if p["text"] != old[p["page_no"]]["text"]
               or int(p["rotation"] or 0) != old[p["page_no"]]["rotation"]]
    if not changed:
        print(f"#{doc_id} {d['filename']}: no change")
        return False
    turned = any(int(p["rotation"] or 0) != old[p["page_no"]]["rotation"] for p in changed)
    if dry_run:
        for p in changed:
            was = old[p["page_no"]]
            print(f"#{doc_id} p{p['page_no']} would change: turn {was['rotation']} -> {int(p['rotation'] or 0)}, "
                  f"{len(was['text'])} -> {len(p['text'])} chars: {' '.join(p['text'].split())[:70]}")
        return True
    if turned:
        if not filed.is_file():
            print(f"[error] #{doc_id}: filed copy missing at {filed}; run `categories.py sync` first", file=sys.stderr)
            return False
        data = ocr.rotated_pdf_bytes(original, pages)
        tmp = filed.with_name(filed.name + ".tmp")
        if data is not None:
            tmp.write_bytes(data)
        elif original.suffix.lower() in ocr.IMAGE_EXT:
            pdf = ocr.open_as_pdf(original)
            tmp.write_bytes(pdf.tobytes())
            pdf.close()
        else:
            shutil.copy2(str(original), str(tmp))
        os.replace(tmp, filed)
    for p in changed:
        was = old[p["page_no"]]
        con.execute("UPDATE pages SET text=?, ocr=?, rotation=? WHERE id=?",
                    (p["text"], int(p["ocr"]), int(p["rotation"] or 0), was["id"]))
        print(f"#{doc_id} p{p['page_no']}: turn {was['rotation']} -> {int(p['rotation'] or 0)}, "
              f"{len(was['text'])} -> {len(p['text'])} chars: {' '.join(p['text'].split())[:70]}")
    con.execute("UPDATE documents SET ocr_pages=? WHERE id=?", (sum(1 for p in pages if p["ocr"]), doc_id))
    if turned:
        con.execute("UPDATE documents SET filed_sha256=? WHERE id=?", (sha256_of(filed), doc_id))
    con.commit()
    return True


def cmd_reocr(con, cfg, args) -> int:
    ids = [r["id"] for r in con.execute("SELECT id FROM documents ORDER BY id")] if args.all else args.ids
    if not ids:
        sys.exit("give document ids or --all")
    only = {int(x) for x in args.pages.split(",")} if args.pages else None
    if only and len(ids) != 1:
        sys.exit("--pages needs exactly one document id")
    n = sum(reocr(con, cfg, i, args.dry_run, args.languages, only) for i in ids)
    print(f"done: {n} of {len(ids)} documents {'would change' if args.dry_run else 'changed'}")
    return 0


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("meta")
    p.add_argument("id", type=int)
    p.add_argument("--date")
    p.add_argument("--title")
    p.add_argument("--type")
    p.add_argument("--parties", help="all parties, separated by ';', most important first")
    p.add_argument("--filename")
    p = sub.add_parser("reocr")
    p.add_argument("ids", type=int, nargs="*")
    p.add_argument("--all", action="store_true")
    p.add_argument("--dry-run", action="store_true", help="report what would change; write nothing")
    p.add_argument("--languages", help="Tesseract languages for these documents only, e.g. eng+rus")
    p.add_argument("--pages", help="only these pages of the one document given, e.g. 4 or 2,5")
    args = ap.parse_args()

    cfg = load_config()
    con = db.connect(cfg["paths"]["db"])
    return cmd_meta(con, cfg, args) if args.cmd == "meta" else cmd_reocr(con, cfg, args)


if __name__ == "__main__":
    sys.exit(main())
