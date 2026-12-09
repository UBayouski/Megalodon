"""Megalodon command line.

    python megalodon.py init        create config.toml, categories.md and the working folders
    python megalodon.py doctor      check Python, SQLite FTS5, Tesseract data, the LLM backend, and paths
    python megalodon.py ingest ...  same as ingest.py
    python megalodon.py search ...  same as search.py
    python megalodon.py categories ...  same as categories.py
    python megalodon.py fix ...     same as fix.py
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import sys
from pathlib import Path

from common import CONFIG_ENV, ROOT, config_path, load_config


def cmd_init(argv: list[str]) -> int:
    force = "--force" in argv
    created = []
    templates = [
        ("config.example.toml", "config.toml", True),
        ("categories.example.md", "categories.md", True),
        (".env.example", ".env", False),
        ("misses.example.md", "misses.md", False),
    ]
    for src_name, dst_name, forceable in templates:
        src, dst = ROOT / src_name, ROOT / dst_name
        if not src.exists():
            print(f"[warn] template {src_name} missing; skipped {dst_name}")
            continue
        if not dst.exists() or (force and forceable):
            shutil.copy(src, dst)
            created.append(dst_name)
    cfg = load_config()
    for key in ("inbox", "originals"):
        Path(cfg["paths"][key]).mkdir(parents=True, exist_ok=True)
    Path(cfg["paths"]["db"]).parent.mkdir(parents=True, exist_ok=True)
    print("created: " + (", ".join(created) if created else "nothing, all files already exist"))
    print(f"\nNext: edit {ROOT / 'config.toml'} (at least `archive`), then run `python megalodon.py doctor`.")
    return 0


def _ok(label: str, detail: str = "") -> None:
    print(f"  [ok]   {label}" + (f"  {detail}" if detail else ""))


def _bad(label: str, fix: str) -> None:
    print(f"  [FAIL] {label}\n         fix: {fix}")


def _warn(label: str, note: str) -> None:
    print(f"  [warn] {label}\n         {note}")


def cmd_doctor(argv: list[str]) -> int:
    failures = 0
    print("Megalodon doctor\n")

    # Python
    if sys.version_info >= (3, 11):
        _ok(f"Python {sys.version.split()[0]}")
    else:
        _bad(f"Python {sys.version.split()[0]} is too old", "install Python 3.11 or newer"); failures += 1

    # SQLite FTS5
    try:
        con = sqlite3.connect(":memory:")
        con.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        _ok(f"SQLite {sqlite3.sqlite_version} with FTS5")
    except sqlite3.OperationalError:
        _bad("SQLite has no FTS5", "use python.org or Homebrew Python, or `pip install pysqlite3-binary`")
        failures += 1

    # PyMuPDF
    try:
        import fitz  # noqa: F401
        _ok(f"PyMuPDF {fitz.version[0]}")
    except ImportError:
        _bad("PyMuPDF missing", "pip install -r requirements.txt"); failures += 1

    # config
    path = config_path()
    if path:
        _ok("config", str(path))
    else:
        _bad("no config.toml", f"run `python megalodon.py init` or set {CONFIG_ENV}"); return failures + 1
    cfg = load_config()

    # tessdata
    td = cfg["ocr"]["tessdata"]
    langs = cfg["ocr"]["languages"].split("+")
    if td and Path(td).is_dir():
        missing = [l for l in langs if not (Path(td) / f"{l}.traineddata").exists()]
        if missing:
            _bad(f"tessdata at {td} lacks {', '.join(missing)}.traineddata",
                 "download from https://github.com/tesseract-ocr/tessdata into that folder"); failures += 1
        else:
            _ok("Tesseract data", f"{td}  languages: {cfg['ocr']['languages']}")
    else:
        _bad("Tesseract data folder not found",
             "install Tesseract (Windows: winget install UB-Mannheim.TesseractOCR; macOS: brew install tesseract; "
             "Debian/Ubuntu: apt install tesseract-ocr) or set [ocr] tessdata in config.toml"); failures += 1

    # LLM backend
    backend = cfg["llm"]["backend"]
    if backend == "claude-cli":
        exe = shutil.which("claude")
        if exe:
            _ok("claude CLI", f"{exe}  model: {cfg['llm']['model']}")
        else:
            _bad("claude CLI not on PATH", "install Claude Code, or set backend = \"anthropic\""); failures += 1
    elif backend == "anthropic":
        try:
            import anthropic  # noqa: F401
            if os.environ.get("ANTHROPIC_API_KEY"):
                _ok("Anthropic SDK", f"API key set  model: {cfg['llm']['anthropic_model']}")
            else:
                _bad("ANTHROPIC_API_KEY not set", "export it, or put it in .env next to config.toml"); failures += 1
        except ImportError:
            _bad("anthropic package missing", "pip install anthropic"); failures += 1
    else:
        _bad(f"unknown backend {backend!r}", "use claude-cli or anthropic"); failures += 1

    # paths
    for key in ("inbox", "originals"):
        p = Path(cfg["paths"][key])
        if p.is_dir():
            _ok(key, str(p))
        else:
            _warn(f"{key} folder missing: {p}", "it will be created on first ingest")
    archive = Path(cfg["paths"]["archive"])
    if archive.is_dir():
        if os.access(archive, os.W_OK):
            _ok("archive", str(archive))
        else:
            _bad(f"archive not writable: {archive}", "fix permissions or choose another folder"); failures += 1
    else:
        parent = archive.parent
        if parent.is_dir():
            _warn(f"archive folder does not exist yet: {archive}", "it will be created on first ingest")
        else:
            _bad(f"archive parent folder does not exist: {parent}",
                 "set [paths] archive in config.toml to a folder your cloud drive syncs"); failures += 1
    cats = Path(cfg["paths"]["categories"])
    if cats.is_file():
        _ok("categories", str(cats))
    else:
        _bad(f"category list missing: {cats}", "run `python megalodon.py init`"); failures += 1

    print(f"\n{'all good' if not failures else f'{failures} problem(s)'}")
    return 1 if failures else 0


def main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print(__doc__)
        return 0
    cmd, rest = sys.argv[1], sys.argv[2:]
    if cmd == "init":
        return cmd_init(rest)
    if cmd == "doctor":
        return cmd_doctor(rest)
    if cmd in ("ingest", "search", "categories", "fix"):
        import importlib
        sys.argv = [f"{cmd}.py", *rest]
        return importlib.import_module(cmd).main()
    print(f"unknown command {cmd!r}\n{__doc__}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
