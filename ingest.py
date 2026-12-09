"""Ingest files from the inbox: OCR, classify, record in SQLite, rename, and file into the archive.

Two-step flow (recommended):
    python ingest.py --dry-run             read and OCR everything, look for rescans and blank sheets, classify
                                           the rest, write plan.json, move nothing
    (edit plan.json per item under "decision": category, filename, doc_date, doc_type, title, parties,
     skip: true to leave a file in the inbox, skip: "duplicate" + duplicate_of to quarantine a rescan)
    python ingest.py --plan                apply plan.json: no OCR, no model calls, files go straight to their folders

Running --dry-run again picks up where the plan left off: files already read are not OCR'd again, files
already classified are not classified again, and your decisions are kept. Use --fresh to start over.

One-step flow (unattended):
    python ingest.py                       classify and file in one go; unknown categories follow [llm] on_unknown

Options:
    --limit N        first N inbox files only
    --file PATH      one specific file
    --plan [PATH]    apply a plan (default path from config, [paths] plan)
    --fresh          with --dry-run: ignore an existing plan
    --classify-all   with --dry-run: also classify files that look like a complete rescan of another
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

import db
import dupes
import llm
import ocr
from common import Category, append_category, find_category, load_categories, load_config, slugify, unique_path

FLAG_NEW = "new-category"
FLAG_LOW = "low-confidence"
FLAG_LOW_TEXT = "low-text"
FLAG_SAME_NAME = "same-name"
FLAG_UNCLASSIFIED = "not-classified"
POLICIES = ("unsorted", "auto-create", "best-guess")
MIN_TEXT_CHARS = 20         # less text than this across all pages: OCR found next to nothing
META_FIELDS = ("doc_date", "doc_type", "title", "parties")
DONE = ("filed", "unsorted")  # statuses of a document whose file reached the archive


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def owner_names(cfg: dict) -> list[str]:
    return list((cfg.get("owner") or {}).get("names") or [])


def build_filename(meta: dict, owners: list[str] | tuple = ()) -> str:
    """YYYY-MM-DD_type_party_title.pdf. The party is the first one that is not the archive's owner:
    every document here is the owner's, so their name in the file name says nothing."""
    date = meta.get("doc_date") or "undated"
    type_slug = slugify(meta.get("doc_type"), 20)
    own = {slugify(n, 60) for n in owners}
    party = next((p for p in meta.get("parties") or [] if slugify(p, 60) not in own), "")
    party_slug = slugify(party, 30)
    title_slug = slugify(meta.get("title"), 50)
    if party_slug and party_slug in title_slug:
        title_slug = slugify(title_slug.replace(party_slug, " "), 50)   # model repeated the party in the title
    if type_slug and title_slug.endswith(type_slug):
        title_slug = slugify(title_slug[: -len(type_slug)], 50)        # "... invoice" + type "invoice"
    parts = [date, type_slug, party_slug, title_slug]
    name = "_".join(p for p in parts if p)
    return name[:120].rstrip("_-") + ".pdf"


def known_document(con, sha: str):
    """The row for a file already recorded, by the hash of the raw scan or of the archived copy
    (they differ when a page was turned or an image converted)."""
    return con.execute("SELECT id, filename, status FROM documents WHERE sha256=? OR filed_sha256=?",
                       (sha, sha)).fetchone()


def is_duplicate(row) -> bool:
    """A row still at 'ingested' is a filing that was interrupted before the file moved. The file in
    the inbox is that document, not a second copy of it: it has to be filed, not quarantined."""
    return row is not None and row["status"] != "ingested"


# ---------------------------------------------------------------- analysis (OCR, then classify)

def read_text(path: Path, cfg: dict) -> dict:
    """OCR and text extraction. No model call. Returns the start of a plan item."""
    started = time.perf_counter()
    doc = ocr.open_as_pdf(path)
    pages = ocr.extract_pages(doc, cfg["ocr"])
    chars = sum(len(p["text"].strip()) for p in pages)
    blank = chars < MIN_TEXT_CHARS and ocr.is_blank(doc)
    doc.close()
    seconds = round(time.perf_counter() - started, 1)
    ocr_pages = sum(1 for p in pages if p["ocr"])
    turned = sum(1 for p in pages if p.get("rotation"))
    print(f"[text] {path.name}: {len(pages)} pages, {ocr_pages} OCR'd"
          + (f", {turned} turned upright" if turned else "") + f", {chars} chars, {seconds}s")
    flags = []
    if blank:
        print(f"[blank] {path.name}: no text and no ink on any page")
    elif chars < MIN_TEXT_CHARS:
        print(f"[warn] {path.name}: almost no text extracted; check the scan (handwriting, photo, other language?)")
        flags.append(FLAG_LOW_TEXT)
    return {"action": "blank" if blank else "file", "is_image": path.suffix.lower() in ocr.IMAGE_EXT,
            "seconds": {"text": seconds}, "pages": pages, "classification": None, "flags": flags,
            "decision": {"skip": False}}


def classify(item: dict, path: Path, cfg: dict, categories: list[Category]) -> None:
    """The model call. Fills in the item's classification, flags and decision."""
    started = time.perf_counter()
    meta = llm.classify(ocr.join_pages(item["pages"]), path.name, categories, cfg["llm"])
    item["seconds"]["classify"] = round(time.perf_counter() - started, 1)
    print(f"[classified] {path.name}: {item['seconds']['classify']}s")

    min_conf = float(cfg["llm"].get("min_confidence", 0.7))
    match = find_category(categories, meta["category"])
    flags = [f for f in item["flags"] if f in (FLAG_LOW_TEXT, dupes.FLAG)]
    if not match or meta.get("category_is_new"):
        flags.append(FLAG_NEW)
    if meta["confidence"] < min_conf:
        flags.append(FLAG_LOW)
    item["classification"] = meta
    item["flags"] = flags
    item["decision"] = {
        "category": match.name if match else meta["category"],
        "filename": build_filename(meta, owner_names(cfg)),
        # what gets stored; change them here and the file name follows unless you changed that too
        "doc_date": meta["doc_date"],
        "doc_type": meta["doc_type"],
        "title": meta["title"],
        "parties": list(meta["parties"]),
        "new_category_description": None if match else (meta.get("new_category_description") or ""),
        "skip": False,
    }


def analyse(path: Path, cfg: dict, categories: list[Category]) -> dict:
    """Everything that costs time or money for one file. Touches no files."""
    item = read_text(path, cfg)
    if item["action"] == "file":
        classify(item, path, cfg, categories)
    return item


def final_meta(item: dict, cfg: dict) -> tuple[dict, str]:
    """(metadata to store, file name) after the reviewer's edits in the plan.

    The file name is rebuilt from the edited metadata unless the reviewer set a name of their own, which
    shows as a name that differs from the one the classifier's metadata produces."""
    meta, decision = dict(item["classification"]), item["decision"]
    for key in META_FIELDS:
        if key in decision:
            meta[key] = decision[key]
    meta["parties"] = [str(p).strip() for p in (meta.get("parties") or []) if str(p).strip()]
    owners = owner_names(cfg)
    filename = decision.get("filename") or ""
    if not filename or filename == build_filename(item["classification"], owners):
        filename = build_filename(meta, owners)
    if not filename.lower().endswith(".pdf"):
        filename += ".pdf"
    return meta, filename


def apply_policy(item: dict, cfg: dict, categories: list[Category]) -> tuple[str, bool, bool]:
    """For the one-step flow. Returns (folder, create_category, needs_review)."""
    policy = cfg["llm"].get("on_unknown", "unsorted")
    if policy not in POLICIES:
        sys.exit(f"[llm] on_unknown must be one of {POLICIES}, got {policy!r}")
    flags = [f for f in item["flags"] if f in (FLAG_NEW, FLAG_LOW)]
    proposed = item["decision"]["category"]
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
    pages = item["pages"]
    meta, filename = final_meta(item, cfg)
    classified = item["classification"]

    if create_description is not None:
        append_category(paths["categories"], folder, create_description)
        print(f"[category] created {folder!r}")

    # An earlier run may have got as far as the row and stopped before the move. Pick that row up
    # instead of inserting a second one (sha256 is unique) or copying the original a second time.
    resumed = con.execute("SELECT id, original_path FROM documents WHERE sha256=? AND status='ingested'",
                          (sha,)).fetchone()

    # 1. untouched copy of the raw scan
    originals.mkdir(parents=True, exist_ok=True)
    if resumed and Path(resumed["original_path"]).is_file():
        original_copy = Path(resumed["original_path"])
    else:
        original_copy = unique_path(originals / path.name)
        shutil.copy2(str(path), str(original_copy))

    # 2. rows first, while the file is still in the inbox
    status = "unsorted" if folder == paths["unsorted"] else "filed"
    values = (path.name, str(original_copy), str(path), filename, classified["category"], classified["confidence"],
              meta["doc_type"], meta["doc_date"], meta["title"], json.dumps(meta["parties"], ensure_ascii=False),
              classified["summary"], " ".join(classified["keywords"]), classified.get("language"), len(pages),
              sum(1 for p in pages if p["ocr"]), int(needs_review))
    if resumed:
        doc_id = resumed["id"]
        print(f"[resume] {path.name}: completing the interrupted filing of #{doc_id}")
        con.execute(
            """UPDATE documents SET original_name=?, original_path=?, current_path=?, filename=?,
                   proposed_category=?, category_confidence=?, doc_type=?, doc_date=?, title=?, parties=?,
                   summary=?, keywords=?, language=?, page_count=?, ocr_pages=?, needs_review=? WHERE id=?""",
            (*values, doc_id))
        con.execute("DELETE FROM pages WHERE document_id=?", (doc_id,))
        con.execute("DELETE FROM pending_categories WHERE document_id=? AND status='pending'", (doc_id,))
    else:
        cur = con.execute(
            """INSERT INTO documents (sha256, original_name, original_path, current_path, filename,
                   proposed_category, category_confidence, doc_type, doc_date, title, parties, summary, keywords,
                   language, page_count, ocr_pages, needs_review, status, ingested_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'ingested',?)""",
            (sha, *values, now()))
        doc_id = cur.lastrowid
    con.executemany(
        "INSERT INTO pages (document_id, page_no, text, ocr, rotation) VALUES (?,?,?,?,?)",
        [(doc_id, p["page_no"], p["text"], int(p["ocr"]), int(p.get("rotation") or 0)) for p in pages],
    )
    if status == "unsorted" and FLAG_NEW in item["flags"] and classified["category"]:
        con.execute(
            "INSERT INTO pending_categories (name, description, document_id, created_at) VALUES (?,?,?,?)",
            (classified["category"], classified.get("new_category_description") or "", doc_id, now()),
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


def quarantine(path: Path, cfg: dict, why: str) -> None:
    """Move a file the archive already has to inbox/_duplicates/, for the person to delete."""
    dest = unique_path(Path(cfg["paths"]["inbox"]) / "_duplicates" / path.name)
    dest.parent.mkdir(exist_ok=True)
    shutil.move(str(path), str(dest))
    print(f"[duplicate] {path.name} {why}")


def handle_duplicate(path: Path, dup, cfg: dict) -> None:
    quarantine(path, cfg, f"is already document #{dup['id']} ({dup['filename']})")


# ---------------------------------------------------------------- the plan

def inbox_files(cfg: dict, args) -> list[Path]:
    inbox = Path(cfg["paths"]["inbox"])
    inbox.mkdir(parents=True, exist_ok=True)
    if args.file:
        return [args.file.resolve()]
    files = sorted(p for p in inbox.iterdir() if p.is_file() and p.suffix.lower() in ocr.SUPPORTED_EXT)
    return files[: args.limit] if args.limit else files


def worker_counts(cfg: dict) -> tuple[int, int]:
    """(processes for OCR, classification calls at a time), from [ingest] in the config.
    OCR defaults to half the logical processors, eight at most; 1 turns the parallelism off."""
    section = cfg.get("ingest") or {}
    ocr_workers = int(section.get("ocr_workers", 0)) or min(8, max(1, (os.cpu_count() or 2) // 2))
    return max(1, ocr_workers), max(1, int(section.get("classify_workers", 3)))


def _reader_start() -> None:
    """Runs once in each OCR process."""
    os.environ.setdefault("OMP_THREAD_LIMIT", "1")      # one Tesseract thread each: the processes are the parallelism
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


def write_plan(plan_path: Path, items: list[dict], categories: list[Category], complete: bool) -> None:
    """Written after every file, so an interrupted run loses one file's work, not the batch."""
    plan = {"created_at": now(), "complete": complete,
            "categories_at_plan_time": [c.name for c in categories], "items": items}
    plan_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = plan_path.with_name(plan_path.name + ".tmp")
    tmp.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, plan_path)


def previous_items(plan_path: Path) -> dict[tuple[str, str], dict]:
    """Items of a plan that was written but not applied, by (file, hash)."""
    if not plan_path.is_file():
        return {}
    try:
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return {(it["file"], it.get("sha256")): it for it in plan.get("items", []) if it.get("pages")}


def mark_rescans(items: list[dict], con, classify_all: bool) -> None:
    """Compare every file with the database and with the rest of the batch, in both directions.

    A file whose every page is found in another document adds nothing to the archive. Unless the
    reviewer already decided otherwise it is set to be quarantined as a rescan of that document, and
    it is not classified: the classification of the copy that is kept already says what it is.
    Of two scans with the same pages the later file name is the rescan; of a short and a long one, the
    short one. A file that only overlaps another is flagged and classified as usual."""
    readable = [it for it in items if it["action"] == "file"]
    known = dupes.Index.from_db(con)
    for it in readable:
        known.add(Path(it["file"]).name, it["pages"])
    order = {Path(it["file"]).name: n for n, it in enumerate(readable)}

    kept_in: dict[str, str] = {}        # file name -> ref of the document that contains it
    for it in readable:
        name = Path(it["file"]).name
        near = known.matches(it["pages"], exclude=name)
        it["flags"] = [f for f in it["flags"] if f != dupes.FLAG] + ([dupes.FLAG] if near else [])
        if near:
            it["possible_duplicates"] = near
        else:
            it.pop("possible_duplicates", None)
        for m in near:
            mine, theirs = m["total_pages"]
            in_db = m["ref"].startswith("#")
            if m["contained"] and (in_db or theirs > mine or (theirs == mine and order[m["ref"]] < order[name])):
                kept_in[name] = m["ref"]
                break

    def root(ref: str) -> str:          # a rescan of a rescan is a rescan of whatever that one is kept in
        seen = set()
        while ref in kept_in and ref not in seen:
            seen.add(ref)
            ref = kept_in[ref]
        return ref

    for it in readable:
        name = Path(it["file"]).name
        undecided = it["classification"] is None and it["decision"].get("skip") is False \
            and not it.get("reviewed")
        if name in kept_in and undecided and not classify_all:
            it["decision"] = {"skip": "duplicate", "duplicate_of": root(name)}
            it["flags"] = [f for f in it["flags"] if f != FLAG_UNCLASSIFIED] + [FLAG_UNCLASSIFIED]
        it["reviewed"] = True           # from here on the decision is the reviewer's; a re-run leaves it alone


def mode_dry_run(files: list[Path], cfg: dict, con, categories: list[Category], plan_path: Path,
                 fresh: bool = False, classify_all: bool = False) -> int:
    earlier = {} if fresh else previous_items(plan_path)
    items, failed = [], 0

    started = time.perf_counter()
    ocr_workers, classify_workers = worker_counts(cfg)

    # 1. read everything: hashes, text, OCR. No model calls yet.
    slots: list[dict | None] = []           # one per file, in file order; None while it is being read
    to_read: list[tuple[int, Path, str]] = []
    for path in files:
        sha = sha256_of(path)
        dup = known_document(con, sha)
        if is_duplicate(dup):
            print(f"[duplicate] {path.name} is already document #{dup['id']} ({dup['filename']})")
            slots.append({"file": str(path), "sha256": sha, "action": "duplicate", "duplicate_of": dup["id"]})
        elif (str(path), sha) in earlier:
            print(f"[kept] {path.name}: read in an earlier run")
            slots.append(earlier[(str(path), sha)])
        else:
            to_read.append((len(slots), path, sha))
            slots.append(None)

    def done_reading(n: int, path: Path, sha: str, result: dict | None, error: Exception | None) -> None:
        nonlocal failed
        if error is not None:
            failed += 1
            print(f"[error] {path.name}: {error}", file=sys.stderr)
            slots[n] = {"file": str(path), "sha256": sha, "action": "error", "error": str(error)}
        else:
            slots[n] = {"file": str(path), "sha256": sha, **result}
        write_plan(plan_path, [s for s in slots if s is not None], categories, complete=False)

    if min(ocr_workers, len(to_read)) > 1:
        # Tesseract is CPU-bound and PyMuPDF is not thread-safe, so the files are read in separate processes.
        print(f"reading {len(to_read)} files in {min(ocr_workers, len(to_read))} processes")
        with ProcessPoolExecutor(max_workers=min(ocr_workers, len(to_read)), initializer=_reader_start) as pool:
            jobs = {pool.submit(read_text, path, cfg): (n, path, sha) for n, path, sha in to_read}
            for job in as_completed(jobs):
                error = job.exception()
                done_reading(*jobs[job], None if error else job.result(), error)
    else:
        for n, path, sha in to_read:
            try:
                done_reading(n, path, sha, read_text(path, cfg), None)
            except Exception as e:
                traceback.print_exc(limit=2, file=sys.stderr)
                done_reading(n, path, sha, None, e)
    items = slots
    read_seconds = time.perf_counter() - started

    # 2. rescans, against the database and the whole batch
    mark_rescans(items, con, classify_all)
    write_plan(plan_path, items, categories, complete=False)

    # 3. classify what is left. The call waits on the model, so threads are enough; each item is its own dict.
    started = time.perf_counter()
    todo = [it for it in items if it["action"] == "file" and it["classification"] is None
            and it["decision"].get("skip") != "duplicate"]
    with ThreadPoolExecutor(max_workers=max(1, min(classify_workers, len(todo) or 1))) as pool:
        jobs = {pool.submit(classify, it, Path(it["file"]), cfg, categories): it for it in todo}
        for job in as_completed(jobs):
            it, error = jobs[job], job.exception()
            if error is not None:
                failed += 1
                print(f"[error] {Path(it['file']).name}: {error}", file=sys.stderr)
                it.update({"action": "error", "error": str(error)})
            write_plan(plan_path, items, categories, complete=False)
    classify_seconds = time.perf_counter() - started

    # two files heading for the same name would be told apart only by a _2 suffix
    names: dict[tuple[str, str], list[dict]] = {}
    for it in items:
        if it["action"] == "file" and it["classification"] and not it["decision"].get("skip"):
            it["flags"] = [f for f in it["flags"] if f != FLAG_SAME_NAME]
            names.setdefault((it["decision"]["category"].lower(), final_meta(it, cfg)[1].lower()), []).append(it)
    for same in names.values():
        if len(same) > 1:
            for it in same:
                it["flags"].append(FLAG_SAME_NAME)
    write_plan(plan_path, items, categories, complete=True)
    print_plan(items, cfg, plan_path, failed)
    if to_read or todo:
        print(f"elapsed: reading {read_seconds:.0f}s with up to {ocr_workers} processes, "
              f"classification {classify_seconds:.0f}s with {classify_workers} at a time")
    return 1 if failed else 0


def print_plan(items: list[dict], cfg: dict, plan_path: Path, failed: int) -> None:
    print(f"\n{'#':>3}  {'file':32} {'->':2} {'category':16} {'conf':4}  proposed name / flags")
    counts = {"file": 0, "rescan": 0, "skip": 0, "duplicate": 0, "blank": 0}
    for i, it in enumerate(items, 1):
        name = Path(it["file"]).name[:32]
        if it["action"] == "duplicate":
            counts["duplicate"] += 1
            print(f"{i:>3}  {name:32}    same file as #{it['duplicate_of']}: goes to _duplicates")
        elif it["action"] == "error":
            print(f"{i:>3}  {name:32}    ERROR {it['error'][:60]}")
        elif it["action"] == "blank":
            counts["blank"] += 1
            print(f"{i:>3}  {name:32}    blank sheet: no text, no ink; stays in the inbox")
        elif it["decision"].get("skip") == "duplicate":
            counts["rescan"] += 1
            classified = "" if it["classification"] else "; not classified"
            print(f"{i:>3}  {name:32}    rescan of {it['decision'].get('duplicate_of')}: goes to _duplicates{classified}")
        elif it["classification"] is None:
            print(f"{i:>3}  {name:32}    not classified yet: run --dry-run again")
        else:
            counts["skip" if it["decision"].get("skip") else "file"] += 1
            skip = "SKIP  " if it["decision"].get("skip") else ""
            flags = ("  [" + ", ".join(it["flags"]) + "]") if it["flags"] else ""
            print(f"{i:>3}  {name:32} -> {it['decision']['category']:16} {it['classification']['confidence']:.2f}  "
                  f"{skip}{final_meta(it, cfg)[1]}{flags}")
        for m in it.get("possible_duplicates", []):
            print(f"{'':41}{dupes.describe(m)}")

    print(f"\nplan written to {plan_path}: {counts['file']} to file, {counts['rescan']} rescans and "
          f"{counts['duplicate']} identical files for _duplicates, {counts['blank']} blank, "
          f"{counts['skip']} skipped, {failed} errors")
    timed = [it["seconds"] for it in items if it.get("seconds")]
    if timed:
        text = sum(s.get("text", 0) for s in timed)
        called = [s["classify"] for s in timed if "classify" in s]
        print(f"time: reading text and OCR {text:.0f}s ({text / len(timed):.1f}s per file), "
              f"classification {sum(called):.0f}s for {len(called)} files"
              + (f" ({sum(called) / len(called):.1f}s per file)" if called else ""))
    if counts["rescan"]:
        print("Check each rescan against the document named. To keep one after all, set its decision to "
              "{\"skip\": false} and run --dry-run again: only that file is classified.")
    print("Edit the \"decision\" of an item if needed, then: python ingest.py --plan")


def filed_copy(con, plan: dict, ref: str):
    """The archived document a rescan is a copy of, or None if it has not reached the archive."""
    if ref.startswith("#"):
        row = con.execute("SELECT id, filename, status, current_path FROM documents WHERE id=?",
                          (ref[1:],)).fetchone() if ref[1:].isdigit() else None
    else:
        kept = next((it for it in plan["items"] if Path(it["file"]).name == ref), None)
        row = con.execute("SELECT id, filename, status, current_path FROM documents WHERE sha256=?",
                          (kept["sha256"],)).fetchone() if kept else None
    if row and row["status"] in DONE and Path(row["current_path"]).is_file():
        return row
    return None


def mode_apply_plan(plan_path: Path, cfg: dict, con, categories: list[Category]) -> int:
    if not plan_path.is_file():
        sys.exit(f"no plan at {plan_path}; run --dry-run first")
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    if plan.get("complete") is False:
        sys.exit(f"the plan at {plan_path} is unfinished; run --dry-run again to complete it")
    ok = skipped = failed = moved = 0
    rescans = []
    for it in plan["items"]:
        path = Path(it["file"])
        decision = it.get("decision") or {}
        try:
            if it.get("action") == "duplicate":
                if path.exists():
                    if sha256_of(path) != it["sha256"]:
                        raise ValueError(f"{path.name} changed since the plan was made; re-run --dry-run")
                    dup = con.execute("SELECT id, filename FROM documents WHERE id=?", (it["duplicate_of"],)).fetchone()
                    if not dup:
                        raise ValueError(f"document #{it['duplicate_of']} is gone; re-run --dry-run")
                    handle_duplicate(path, dup, cfg)
                    moved += 1
                continue
            if it.get("action") != "file":
                continue
            if decision.get("skip") == "duplicate":
                rescans.append(it)          # after the filing, when the copy it duplicates is in the archive
                continue
            if decision.get("skip"):
                print(f"[skip] {path.name}")
                skipped += 1
                continue
            if not path.exists():
                raise FileNotFoundError(f"{path} is no longer in the inbox")
            if sha256_of(path) != it["sha256"]:
                raise ValueError(f"{path.name} changed since the plan was made; re-run --dry-run")
            if not it.get("classification"):
                raise ValueError(f"{path.name} was not classified; run --dry-run again, then --plan")
            dup = known_document(con, it["sha256"])
            if is_duplicate(dup):
                handle_duplicate(path, dup, cfg)
                moved += 1
                continue
            folder = (decision.get("category") or "").strip()
            if not folder:
                raise ValueError("decision.category is empty")
            match = find_category(categories, folder)
            create_desc = None
            if match:
                folder = match.name
            elif folder != cfg["paths"]["unsorted"]:
                create_desc = decision.get("new_category_description") or \
                    it["classification"].get("new_category_description") or ""
                categories.append(Category(folder, create_desc))
            file_document(path, it["sha256"], it, folder, needs_review=False, cfg=cfg, con=con,
                          create_description=create_desc)
            ok += 1
        except Exception as e:
            failed += 1
            print(f"[error] {path.name}: {e}", file=sys.stderr)
            traceback.print_exc(limit=2, file=sys.stderr)

    for it in rescans:
        path, ref = Path(it["file"]), str(it["decision"].get("duplicate_of") or "")
        try:
            if not path.exists():
                raise FileNotFoundError(f"{path} is no longer in the inbox")
            if sha256_of(path) != it["sha256"]:
                raise ValueError(f"{path.name} changed since the plan was made; re-run --dry-run")
            kept = filed_copy(con, plan, ref)
            if not kept:        # never quarantine the only copy
                raise ValueError(f"the document it is a rescan of ({ref or 'duplicate_of is empty'}) is not "
                                 f"in the archive; {path.name} stays in the inbox")
            quarantine(path, cfg, f"is a rescan of #{kept['id']} ({kept['filename']})")
            moved += 1
        except Exception as e:
            failed += 1
            print(f"[error] {path.name}: {e}", file=sys.stderr)
    print(f"done: {ok} filed, {moved} moved to _duplicates, {skipped} skipped, {failed} failed")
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
            dup = known_document(con, sha)
            if is_duplicate(dup):
                handle_duplicate(path, dup, cfg)
                continue
            item = analyse(path, cfg, categories)
            if item["action"] == "blank":
                continue                    # stays in the inbox; nothing to file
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
    ap.add_argument("--fresh", action="store_true", help="with --dry-run: ignore an existing plan")
    ap.add_argument("--classify-all", action="store_true",
                    help="with --dry-run: also classify files that look like a complete rescan")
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
        return mode_dry_run(files, cfg, con, categories, plan_path, args.fresh, args.classify_all)
    return mode_direct(files, cfg, con, categories)


if __name__ == "__main__":
    sys.exit(main())
