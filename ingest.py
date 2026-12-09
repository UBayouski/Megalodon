"""Ingest files from the inbox: OCR, classify, record in SQLite, rename, and file into the archive.

Two-step flow (recommended):
    python ingest.py --dry-run             OCR + classify everything, write plan.json, move nothing
    (edit plan.json: change "category" or "filename" per item, set "skip": true to leave a file alone)
    python ingest.py --plan                apply plan.json: no OCR, no model calls, files go straight to their folders

One-step flow (unattended):
    python ingest.py                       classify and file in one go; unknown categories follow [llm] on_unknown

Options:
    --limit N        first N inbox files only
    --file PATH      one specific file
    --plan [PATH]    apply a plan (default path from config, [paths] plan)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path

import db
import dupes
import llm
import ocr
from common import Category, append_category, find_category, load_categories, load_config, slugify, unique_path

FLAG_NEW = "new-category"
FLAG_LOW = "low-confidence"
POLICIES = ("unsorted", "auto-create", "best-guess")


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_filename(meta: dict) -> str:
    date = meta.get("doc_date") or "undated"
    type_slug = slugify(meta.get("doc_type"), 20)
    party_slug = slugify(meta["parties"][0], 30) if meta.get("parties") else ""
    title_slug = slugify(meta.get("title"), 50)
    if party_slug and party_slug in title_slug:
        title_slug = slugify(title_slug.replace(party_slug, " "), 50)   # model repeated the party in the title
    if type_slug and title_slug.endswith(type_slug):
        title_slug = slugify(title_slug[: -len(type_slug)], 50)        # "... invoice" + type "invoice"
    parts = [date, type_slug, party_slug, title_slug]
    name = "_".join(p for p in parts if p)
    return name[:120].rstrip("_-") + ".pdf"


# ---------------------------------------------------------------- analysis (OCR + classify)

def analyse(path: Path, cfg: dict, categories: list[Category]) -> dict:
    """Everything that costs time or money: hash, OCR, classification. Touches no files."""
    started = time.perf_counter()
    doc = ocr.open_as_pdf(path)
    pages = ocr.extract_pages(doc, cfg["ocr"])
    is_image = path.suffix.lower() in ocr.IMAGE_EXT
    doc.close()
    full_text = ocr.join_pages(pages)
    ocr_pages = sum(1 for p in pages if p["ocr"])
    turned = sum(1 for p in pages if p.get("rotation"))
    print(f"[text] {path.name}: {len(pages)} pages, {ocr_pages} OCR'd"
          + (f", {turned} turned upright" if turned else "") + f", {len(full_text)} chars")
    if len(full_text.strip()) < 20:
        print(f"[warn] {path.name}: almost no text extracted; check the scan quality")
    read = time.perf_counter()
    meta = llm.classify(full_text, path.name, categories, cfg["llm"])
    seconds = {"text": round(read - started, 1), "classify": round(time.perf_counter() - read, 1)}
    print(f"[time] {path.name}: text {seconds['text']}s, classify {seconds['classify']}s")

    min_conf = float(cfg["llm"].get("min_confidence", 0.7))
    match = find_category(categories, meta["category"])
    flags = []
    if not match or meta.get("category_is_new"):
        flags.append(FLAG_NEW)
    if meta["confidence"] < min_conf:
        flags.append(FLAG_LOW)
    return {
        "is_image": is_image,
        "seconds": seconds,
        "pages": pages,
        "classification": meta,
        "flags": flags,
        "decision": {
            "category": match.name if match else meta["category"],
            "filename": build_filename(meta),
            "new_category_description": None if match else (meta.get("new_category_description") or ""),
            "skip": False,
        },
    }


def apply_policy(item: dict, cfg: dict, categories: list[Category]) -> tuple[str, bool, bool]:
    """For the one-step flow. Returns (folder, create_category, needs_review)."""
    policy = cfg["llm"].get("on_unknown", "unsorted")
    if policy not in POLICIES:
        sys.exit(f"[llm] on_unknown must be one of {POLICIES}, got {policy!r}")
    flags, proposed = item["flags"], item["decision"]["category"]
    if not flags:
        return proposed, False, False
    if policy == "unsorted":
        return cfg["paths"]["unsorted"], False, True
    if policy == "auto-create":
        return proposed, FLAG_NEW in flags, FLAG_LOW in flags
    # best-guess: never create; unknown falls back to the first listed category
    if FLAG_NEW in flags:
        return (categories[0].name if categories else cfg["paths"]["unsorted"]), False, True
    return proposed, False, True


# ---------------------------------------------------------------- filing (the only part that touches disk)

def file_document(path: Path, sha: str, item: dict, folder: str, needs_review: bool,
                  cfg: dict, con, create_description: str | None) -> Path:
    paths = cfg["paths"]
    originals, archive = Path(paths["originals"]), Path(paths["archive"])
    meta, pages = item["classification"], item["pages"]
    filename = item["decision"]["filename"]
    if not filename.lower().endswith(".pdf"):
        filename += ".pdf"

    if create_description is not None:
        append_category(paths["categories"], folder, create_description)
        print(f"[category] created {folder!r}")

    # 1. untouched copy of the raw scan
    originals.mkdir(parents=True, exist_ok=True)
    original_copy = unique_path(originals / path.name)
    shutil.copy2(str(path), str(original_copy))

    # 2. rows first, while the file is still in the inbox
    status = "unsorted" if folder == paths["unsorted"] else "filed"
    cur = con.execute(
        """INSERT INTO documents (sha256, original_name, original_path, current_path, filename, category,
               proposed_category, category_confidence, doc_type, doc_date, title, parties, summary, keywords,
               language, page_count, ocr_pages, status, needs_review, ingested_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (sha, path.name, str(original_copy), str(path), filename, None, meta["category"], meta["confidence"],
         meta["doc_type"], meta["doc_date"], meta["title"], json.dumps(meta["parties"], ensure_ascii=False),
         meta["summary"], " ".join(meta["keywords"]), meta.get("language"), len(pages),
         sum(1 for p in pages if p["ocr"]), "ingested", int(needs_review), now()),
    )
    doc_id = cur.lastrowid
    con.executemany(
        "INSERT INTO pages (document_id, page_no, text, ocr, rotation) VALUES (?,?,?,?,?)",
        [(doc_id, p["page_no"], p["text"], int(p["ocr"]), int(p.get("rotation") or 0)) for p in pages],
    )
    if status == "unsorted" and FLAG_NEW in item["flags"] and meta["category"]:
        con.execute(
            "INSERT INTO pending_categories (name, description, document_id, created_at) VALUES (?,?,?,?)",
            (meta["category"], meta.get("new_category_description") or "", doc_id, now()),
        )
    con.commit()

    # 3. move, then point the row at the new place
    dest_dir = archive / folder
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = unique_path(dest_dir / filename)
    turned = ocr.rotated_pdf_bytes(path, pages)      # pages scanned sideways get /Rotate so viewers show them upright
    if turned is not None:
        dest.write_bytes(turned)
        path.unlink()
    elif item["is_image"]:
        pdf = ocr.open_as_pdf(path)
        dest.write_bytes(pdf.tobytes())
        pdf.close()
        path.unlink()
    else:
        shutil.move(str(path), str(dest))
    con.execute(
        "UPDATE documents SET current_path=?, filename=?, category=?, status=?, filed_at=?, filed_sha256=? "
        "WHERE id=?",
        (str(dest), dest.name, folder, status, now(), sha256_of(dest), doc_id),
    )
    con.commit()
    review = "  [needs review]" if needs_review else ""
    print(f"[{status}] {path.name} -> {folder}/{dest.name}{review}")
    return dest


def handle_duplicate(path: Path, dup, cfg: dict) -> None:
    inbox = Path(cfg["paths"]["inbox"])
    print(f"[duplicate] {path.name} is already document #{dup['id']} ({dup['filename']})")
    dest = unique_path(inbox / "_duplicates" / path.name)
    dest.parent.mkdir(exist_ok=True)
    shutil.move(str(path), str(dest))


# ---------------------------------------------------------------- modes

def inbox_files(cfg: dict, args) -> list[Path]:
    inbox = Path(cfg["paths"]["inbox"])
    inbox.mkdir(parents=True, exist_ok=True)
    if args.file:
        return [args.file.resolve()]
    files = sorted(p for p in inbox.iterdir() if p.is_file() and p.suffix.lower() in ocr.SUPPORTED_EXT)
    return files[: args.limit] if args.limit else files


def mode_dry_run(files: list[Path], cfg: dict, con, categories: list[Category], plan_path: Path) -> int:
    items, failed = [], 0
    known = dupes.Index.from_db(con)     # rescans: same paper, different file, so the hash cannot see them
    for path in files:
        sha = sha256_of(path)
        dup = con.execute("SELECT id, filename FROM documents WHERE sha256=?", (sha,)).fetchone()
        if dup:
            print(f"[duplicate] {path.name} is already document #{dup['id']} ({dup['filename']})")
            items.append({"file": str(path), "sha256": sha, "action": "duplicate", "duplicate_of": dup["id"]})
            continue
        try:
            item = analyse(path, cfg, categories)
        except Exception as e:
            failed += 1
            print(f"[error] {path.name}: {e}", file=sys.stderr)
            traceback.print_exc(limit=2, file=sys.stderr)
            items.append({"file": str(path), "sha256": sha, "action": "error", "error": str(e)})
            continue
        near = known.matches(item["pages"])
        if near:
            item["flags"].append(dupes.FLAG)
            item["possible_duplicates"] = near
        known.add(path.name, item["pages"])
        items.append({"file": str(path), "sha256": sha, "action": "file", **item})

    plan ={"created_at": now(), "categories_at_plan_time": [c.name for c in categories], "items": items}
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    plan_path.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"\n{'#':>3}  {'file':32} {'->':2} {'category':16} {'conf':4}  proposed name / flags")
    for i, it in enumerate(items, 1):
        name = Path(it["file"]).name[:32]
        if it["action"] == "duplicate":
            print(f"{i:>3}  {name:32}    duplicate of #{it['duplicate_of']}")
        elif it["action"] == "error":
            print(f"{i:>3}  {name:32}    ERROR {it['error'][:60]}")
        else:
            d, c = it["decision"], it["classification"]
            flags = ("  [" + ", ".join(it["flags"]) + "]") if it["flags"] else ""
            print(f"{i:>3}  {name:32} -> {d['category']:16} {c['confidence']:.2f}  {d['filename']}{flags}")
            for m in it.get("possible_duplicates", []):
                print(f"{'':41}{dupes.describe(m)}")
    n_file = sum(1 for it in items if it["action"] == "file")
    n_near = sum(1 for it in items if it.get("possible_duplicates"))
    print(f"\nplan written to {plan_path}: {n_file} to file, "
          f"{sum(1 for it in items if it['action'] == 'duplicate')} duplicates, {failed} errors")
    timed = [it["seconds"] for it in items if it.get("seconds")]
    if timed:
        text, classify = sum(s["text"] for s in timed), sum(s["classify"] for s in timed)
        print(f"time: reading text and OCR {text:.0f}s ({text / len(timed):.1f}s per file), "
              f"classification {classify:.0f}s ({classify / len(timed):.1f}s per file)")
    if n_near:
        print(f"{n_near} look like a rescan of another document: compare each pair and set \"skip\": true "
              "on the copy you do not want filed")
    print("Edit \"category\" / \"filename\" / \"skip\" per item if needed, then: python ingest.py --plan")
    return 1 if failed else 0


def mode_apply_plan(plan_path: Path, cfg: dict, con, categories: list[Category]) -> int:
    if not plan_path.is_file():
        sys.exit(f"no plan at {plan_path}; run --dry-run first")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    ok = skipped = failed = 0
    for it in plan["items"]:
        path = Path(it["file"])
        if it.get("action") != "file":
            if it.get("action") == "duplicate" and path.exists():
                dup = con.execute("SELECT id, filename FROM documents WHERE id=?", (it["duplicate_of"],)).fetchone()
                handle_duplicate(path, dup, cfg)
            continue
        if it["decision"].get("skip"):
            print(f"[skip] {path.name}")
            skipped += 1
            continue
        try:
            if not path.exists():
                raise FileNotFoundError(f"{path} is no longer in the inbox")
            if sha256_of(path) != it["sha256"]:
                raise ValueError(f"{path.name} changed since the plan was made; re-run --dry-run")
            dup = con.execute("SELECT id, filename FROM documents WHERE sha256=?", (it["sha256"],)).fetchone()
            if dup:
                handle_duplicate(path, dup, cfg)
                continue
            folder = (it["decision"].get("category") or "").strip()
            if not folder:
                raise ValueError("decision.category is empty")
            match = find_category(categories, folder)
            create_desc = None
            if match:
                folder = match.name
            elif folder != cfg["paths"]["unsorted"]:
                create_desc = it["decision"].get("new_category_description") or \
                    it["classification"].get("new_category_description") or ""
                categories.append(Category(folder, create_desc))
            file_document(path, it["sha256"], it, folder, needs_review=False, cfg=cfg, con=con,
                          create_description=create_desc)
            ok += 1
        except Exception as e:
            failed += 1
            print(f"[error] {path.name}: {e}", file=sys.stderr)
            traceback.print_exc(limit=2, file=sys.stderr)
    print(f"done: {ok} filed, {skipped} skipped, {failed} failed")
    if not failed:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        plan_path.replace(plan_path.with_name(f"{plan_path.stem}.applied-{stamp}.json"))
    return 1 if failed else 0


def mode_direct(files: list[Path], cfg: dict, con, categories: list[Category]) -> int:
    ok = failed = 0
    known = dupes.Index.from_db(con)
    for path in files:
        try:
            sha = sha256_of(path)
            dup = con.execute("SELECT id, filename FROM documents WHERE sha256=?", (sha,)).fetchone()
            if dup:
                handle_duplicate(path, dup, cfg)
                continue
            item = analyse(path, cfg, categories)
            folder, create, needs_review = apply_policy(item, cfg, categories)
            for m in known.matches(item["pages"]):
                # nobody is here to ask, so file it and leave it on the review list
                print(f"[{dupes.FLAG}] {path.name}: {dupes.describe(m)}")
                needs_review = True
            known.add(path.name, item["pages"])
            create_desc = None
            if create:
                create_desc = item["classification"].get("new_category_description") or ""
                categories.append(Category(folder, create_desc))
            file_document(path, sha, item, folder, needs_review, cfg, con, create_desc)
            ok += 1
        except Exception as e:
            failed += 1
            print(f"[error] {path.name}: {e}", file=sys.stderr)
            traceback.print_exc(limit=2, file=sys.stderr)
    print(f"done: {ok} processed, {failed} failed")
    return 1 if failed else 0


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--file", type=Path)
    ap.add_argument("--dry-run", action="store_true", help="analyse and write a plan; move nothing")
    ap.add_argument("--plan", nargs="?", const="", metavar="PATH", help="apply a plan written by --dry-run")
    args = ap.parse_args()

    cfg = load_config()
    con = db.connect(cfg["paths"]["db"])
    categories = load_categories(cfg["paths"]["categories"])
    plan_path = Path(args.plan) if args.plan else Path(cfg["paths"].get("plan", "plan.json"))
    if not plan_path.is_absolute():
        plan_path = Path(cfg["paths"]["db"]).parent / plan_path

    if args.plan is not None:
        return mode_apply_plan(plan_path, cfg, con, categories)
    files = inbox_files(cfg, args)
    if not files:
        print(f"nothing to ingest in {cfg['paths']['inbox']}")
        return 0
    if args.dry_run:
        return mode_dry_run(files, cfg, con, categories, plan_path)
    return mode_direct(files, cfg, con, categories)


if __name__ == "__main__":
    sys.exit(main())
