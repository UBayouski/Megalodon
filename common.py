"""Shared helpers: config discovery and loading, slugs, category file parsing."""
from __future__ import annotations

import os
import re
import sys
import tomllib
import unicodedata
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CONFIG_ENV = "MEGALODON_CONFIG"

DEFAULTS = {
    "paths": {
        "inbox": "inbox",
        "originals": "originals",
        "archive": "~/Documents/Archive",
        "unsorted": "_unsorted",
        "db": "db/archive.sqlite",
        "categories": "categories.md",
        "plan": "plan.json",
    },
    "ocr": {
        "languages": "eng",
        "dpi": 300,
        "tessdata": "",
        "min_chars_per_page": 40,
        "auto_rotate": True,
        "min_word_ratio": 0.35,
        "min_clean_ratio": 0.75,
        "osd_min_confidence": 1.5,
        "rotation_order": [90, 270, 180],
    },
    "llm": {
        "backend": "claude-cli",
        "model": "sonnet",
        "anthropic_model": "claude-opus-5",
        "max_chars": 40000,
        "min_confidence": 0.7,
        "on_unknown": "unsorted",
    },
    "owner": {
        "names": [],
    },
    "ingest": {
        "ocr_workers": 0,
        "classify_workers": 3,
    },
}

TESSDATA_CANDIDATES = [
    "C:/Program Files/Tesseract-OCR/tessdata",
    "C:/Program Files (x86)/Tesseract-OCR/tessdata",
    "~/AppData/Local/Programs/Tesseract-OCR/tessdata",
    "/opt/homebrew/share/tessdata",
    "/usr/local/share/tessdata",
    "/usr/share/tesseract-ocr/5/tessdata",
    "/usr/share/tesseract-ocr/4.00/tessdata",
    "/usr/share/tessdata",
]


# ---------------------------------------------------------------- config

def config_path() -> Path | None:
    """First existing of: $MEGALODON_CONFIG, ./config.toml, ~/.megalodon/config.toml."""
    candidates = []
    if os.environ.get(CONFIG_ENV):
        candidates.append(Path(os.environ[CONFIG_ENV]).expanduser())
    candidates.append(ROOT / "config.toml")
    candidates.append(Path.home() / ".megalodon" / "config.toml")
    for c in candidates:
        if c.is_file():
            return c
    return None


def expand(value: str, base: Path) -> str:
    """Expand ~ and $VARS / %VARS%; make relative paths relative to `base`."""
    s = os.path.expandvars(os.path.expanduser(str(value)))
    s = re.sub(r"%([A-Za-z_][A-Za-z0-9_]*)%", lambda m: os.environ.get(m.group(1), m.group(0)), s)
    p = Path(s)
    if not p.is_absolute():
        p = base / p
    return str(p)


def load_dotenv(path: Path) -> None:
    """Minimal .env loader: KEY=value lines, no expansion, never overrides existing environment."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


def detect_tessdata() -> str:
    env = os.environ.get("TESSDATA_PREFIX")
    if env and Path(env).is_dir():
        return env
    for cand in TESSDATA_CANDIDATES:
        p = Path(cand).expanduser()
        if p.is_dir():
            return str(p)
    return ""


def load_config(require: bool = True) -> dict:
    """Merge defaults <- config file <- environment. Paths are expanded and made absolute."""
    path = config_path()
    if path is None and require:
        sys.exit(f"No config found. Run `python megalodon.py init` to create config.toml "
                 f"(or set {CONFIG_ENV}).")
    load_dotenv((path.parent if path else ROOT) / ".env")
    load_dotenv(ROOT / ".env")

    cfg = {section: dict(vals) for section, vals in DEFAULTS.items()}
    if path:
        with open(path, "rb") as f:
            user = tomllib.load(f)
        for section, vals in user.items():
            cfg.setdefault(section, {}).update(vals)

    # environment overrides for the things people most often want outside the file
    env_map = {
        "MEGALODON_ARCHIVE": ("paths", "archive"),
        "MEGALODON_INBOX": ("paths", "inbox"),
        "MEGALODON_DB": ("paths", "db"),
        "MEGALODON_BACKEND": ("llm", "backend"),
        "MEGALODON_MODEL": ("llm", "model"),
        "MEGALODON_ANTHROPIC_MODEL": ("llm", "anthropic_model"),
        "MEGALODON_OCR_LANGUAGES": ("ocr", "languages"),
    }
    for env, (section, key) in env_map.items():
        if os.environ.get(env):
            cfg[section][key] = os.environ[env]

    base = path.parent if path else ROOT
    for key in ("inbox", "originals", "archive", "db", "categories"):
        cfg["paths"][key] = expand(cfg["paths"][key], base)
    if cfg["ocr"].get("tessdata"):
        cfg["ocr"]["tessdata"] = expand(cfg["ocr"]["tessdata"], base)
    else:
        cfg["ocr"]["tessdata"] = detect_tessdata()
    cfg["_config_path"] = str(path) if path else ""
    return cfg


# ---------------------------------------------------------------- slugs

def slugify(text: str, max_len: int = 40) -> str:
    text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    text = re.sub(r"['’`]", "", text)          # bob's -> bobs, not bob-s
    text = re.sub(r"[^A-Za-z0-9]+", "-", text).strip("-").lower()
    text = re.sub(r"-{2,}", "-", text)
    if len(text) > max_len:                     # cut at a word boundary, not mid-word ("financial-servic")
        cut = text.rfind("-", 0, max_len + 1)
        text = text[:cut] if cut > max_len // 2 else text[:max_len]
    return text.rstrip("-")


def unique_path(dest: Path) -> Path:
    """Return dest, or dest with _2, _3 ... appended before the suffix if it exists."""
    if not dest.exists():
        return dest
    n = 2
    while True:
        cand = dest.with_name(f"{dest.stem}_{n}{dest.suffix}")
        if not cand.exists():
            return cand
        n += 1


# ---------------------------------------------------------------- categories

@dataclass
class Category:
    name: str
    description: str


CAT_LINE = re.compile(r"^\s*-\s*([^:]+?)\s*:\s*(.*)$")


def load_categories(path: str | Path) -> list[Category]:
    p = Path(path)
    if not p.is_file():
        sys.exit(f"Category list not found at {p}. Run `python megalodon.py init` or create it.")
    cats: list[Category] = []
    for line in p.read_text(encoding="utf-8").splitlines():
        m = CAT_LINE.match(line)
        if m:
            cats.append(Category(m.group(1).strip(), m.group(2).strip()))
    return cats


def find_category(cats: list[Category], name: str) -> Category | None:
    key = (name or "").strip().lower()
    for c in cats:
        if c.name.lower() == key:
            return c
    return None


def append_category(path: str | Path, name: str, description: str) -> None:
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    if not text.endswith("\n"):
        text += "\n"
    p.write_text(text + f"- {name}: {description}\n", encoding="utf-8")


def remove_category(path: str | Path, name: str) -> None:
    p = Path(path)
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
    keep = []
    for ln in lines:
        m = CAT_LINE.match(ln)
        if m and m.group(1).strip().lower() == name.lower():
            continue
        keep.append(ln)
    p.write_text("".join(keep), encoding="utf-8")
