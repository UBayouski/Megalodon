"""Text extraction with OCR fallback and orientation detection.

Uses PyMuPDF's built-in Tesseract; needs only tessdata, no OCRmyPDF or Ghostscript. When the tesseract
executable is also present, its orientation detector (OSD) is used to find sideways scans quickly;
otherwise the page is OCR'd at the candidate rotations and the most word-like result wins.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

import fitz  # PyMuPDF

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
SUPPORTED_EXT = IMAGE_EXT | {".pdf"}

TESSERACT_CANDIDATES = [
    "C:/Program Files/Tesseract-OCR/tesseract.exe",
    "C:/Program Files (x86)/Tesseract-OCR/tesseract.exe",
    "~/AppData/Local/Programs/Tesseract-OCR/tesseract.exe",
]


def open_as_pdf(path: Path) -> fitz.Document:
    """Open a PDF or image file as a PDF document (images are converted in memory)."""
    if path.suffix.lower() in IMAGE_EXT:
        img = fitz.open(str(path))
        pdf_bytes = img.convert_to_pdf()
        img.close()
        return fitz.open("pdf", pdf_bytes)
    return fitz.open(str(path))


def extract_pages(doc: fitz.Document, ocr_cfg: dict) -> list[dict]:
    """Return [{page_no, text, ocr, rotation}] for every page. Pages with a usable text layer are read
    directly; image-only pages are OCR'd, and turned if they were scanned sideways."""
    out = []
    min_chars = int(ocr_cfg.get("min_chars_per_page", 40))
    for i, page in enumerate(doc):
        text = page.get_text("text") or ""
        used_ocr, rotation = False, 0
        if len(text.strip()) < min_chars:
            text, rotation = ocr_page(page, ocr_cfg)
            used_ocr = True
        out.append({"page_no": i + 1, "text": _clean(text), "ocr": used_ocr, "rotation": rotation})
    return out


BLANK_INK = 0.0005      # measured: a blank scanned sheet 0.00003, the emptiest real page 0.006


def ink_ratio(page: fitz.Page) -> float:
    """Share of pixels clearly darker than the paper, ignoring a 5% margin where scanners leave shadows.
    Tells a blank sheet from a page OCR could not read (handwriting, a photo, another script).
    The paper is the median grey level, so a cream or grey sheet is not mistaken for ink."""
    r = page.rect
    clip = fitz.Rect(r.x0 + r.width * 0.05, r.y0 + r.height * 0.05, r.x1 - r.width * 0.05, r.y1 - r.height * 0.05)
    samples = page.get_pixmap(dpi=72, colorspace=fitz.csGRAY, clip=clip, alpha=False).samples
    if not samples:
        return 0.0
    levels = Counter(samples)
    half, seen, paper = len(samples) / 2, 0, 255
    for level in range(256):
        seen += levels.get(level, 0)
        if seen >= half:
            paper = level
            break
    cut = int(paper * 0.75)
    return sum(n for level, n in levels.items() if level < cut) / len(samples)


def is_blank(doc: fitz.Document) -> bool:
    return all(ink_ratio(page) < BLANK_INK for page in doc)


# ---------------------------------------------------------------- OCR with orientation

def ocr_page(page: fitz.Page, ocr_cfg: dict) -> tuple[str, int]:
    """OCR one page. Returns (text, rotation) where rotation is the clockwise turn, in degrees,
    that made the text readable (0 if the page was already upright)."""
    text0 = _ocr_at(page, 0, ocr_cfg)
    if not ocr_cfg.get("auto_rotate", True):
        return text0, 0
    threshold = float(ocr_cfg.get("min_word_ratio", 0.35))
    min_clean = float(ocr_cfg.get("min_clean_ratio", 0.75))
    clean0, score0 = readability(text0)
    if word_ratio(text0) >= threshold and clean0 >= min_clean:
        return text0, 0

    # A page read the wrong way up still yields letters ("UOIjeN0}ny"), and a form full of tick boxes
    # scores low on word_ratio the right way up, so the turns are ranked on well-formed words instead.
    best_text, best_rot, best_score = text0, 0, score0 * UPRIGHT_BIAS
    candidates: list[int] = []
    osd = osd_rotation(page, ocr_cfg)
    if osd:
        candidates.append(osd)
    order = [int(r) % 360 for r in ocr_cfg.get("rotation_order", (90, 270, 180))]
    candidates += [r for r in order if r not in candidates and r != 0]
    for rot in candidates:
        text = _ocr_at(page, rot, ocr_cfg)
        clean, score = readability(text)
        if clean >= TURN_MIN_CLEAN and score > best_score:
            best_text, best_rot, best_score = text, rot, score
        if osd and rot == osd and best_rot == rot and clean >= min_clean:
            break               # the detector was right; no need to try the rest
    return best_text, best_rot


def _ocr_at(page: fitz.Page, rotation: int, ocr_cfg: dict) -> str:
    # Tesseract's own messages ("Image too small to scale!!" etc.) are left on stderr on purpose:
    # they are diagnostic and cheap, and hiding them would also hide real trouble.
    dpi = int(ocr_cfg.get("dpi", 300))
    tessdata = ocr_cfg.get("tessdata") or None
    language = ocr_cfg.get("languages", "eng")
    if rotation == 0:
        tp = page.get_textpage_ocr(language=language, dpi=dpi, full=True, tessdata=tessdata)
        return page.get_text(textpage=tp) or ""
    # dpi= would override the matrix, so bake the scale into the matrix together with the turn
    mat = fitz.Matrix(dpi / 72, dpi / 72).prerotate(rotation)
    pix = page.get_pixmap(matrix=mat)
    # Without this the PNG is taken to be 96 dpi, the page comes out 3.1 times too large, and the OCR
    # below renders it again at `dpi`: about ten times the pixels for no better text and twice the time.
    pix.set_dpi(dpi, dpi)
    img = fitz.open("png", pix.tobytes("png"))
    ipage = img[0]
    tp = ipage.get_textpage_ocr(language=language, dpi=dpi, full=True, tessdata=tessdata)
    text = ipage.get_text(textpage=tp) or ""
    img.close()
    return text


def word_ratio(text: str) -> float:
    """Share of tokens that look like words (letters, 3+ long). Sideways OCR output scores near zero."""
    toks = re.findall(r"\S+", text)
    if not toks:
        return 0.0
    words = [t for t in toks if re.fullmatch(r"[^\W\d_][^\W\d_]{2,}", t)]
    return len(words) / len(toks)


UPRIGHT_BIAS = 1.15     # a turn has to read clearly better than the page as scanned to be chosen
# ...and has to read as text at all. A page in a language Tesseract was not given (Russian read as English)
# is noise at every turn; without this floor the least bad noise would win and the page would be flipped.
TURN_MIN_CLEAN = 0.7
_EDGE_PUNCTUATION = ".,;:!?()[]{}'\"*-_/|\\<>‘’“”#$%&"


def readability(text: str) -> tuple[float, float]:
    """(share of word tokens that are well formed, score for ranking turns of the same page).

    Well formed means letters only, in one of the three ways a real word is cased: lower, UPPER or Title.
    Text read upside down or sideways comes out as letters in mixed case with symbols inside them. The
    score is that share times the number of such words, so a turn that produces a handful of tidy
    fragments does not beat one that reads the whole page."""
    toks = [t.strip(_EDGE_PUNCTUATION) for t in re.findall(r"\S+", text)]
    toks = [t for t in toks if len(t) >= 3 and any(ch.isalpha() for ch in t)]
    if not toks:
        return 0.0, 0.0
    good = sum(1 for t in toks if t.isalpha()
               and (t.islower() or t.isupper() or t.istitle() or t.lower() == t.upper()))
    return good / len(toks), good * good / len(toks)


def find_tesseract() -> str | None:
    exe = shutil.which("tesseract")
    if exe:
        return exe
    for cand in TESSERACT_CANDIDATES:
        p = Path(cand).expanduser()
        if p.is_file():
            return str(p)
    return None


def osd_rotation(page: fitz.Page, ocr_cfg: dict) -> int:
    """Ask Tesseract's orientation detector how far to turn the page. 0 if unavailable or unsure."""
    exe = find_tesseract()
    if not exe:
        return 0
    tmp = Path(tempfile.gettempdir()) / f"megalodon_osd_{os.getpid()}.png"
    try:
        page.get_pixmap(dpi=150).save(str(tmp))
        env = dict(os.environ)
        if ocr_cfg.get("tessdata"):
            env["TESSDATA_PREFIX"] = ocr_cfg["tessdata"]
        proc = subprocess.run([exe, str(tmp), "-", "--psm", "0"], capture_output=True, text=True,
                              env=env, timeout=60)
        rot = conf = None
        for line in proc.stdout.splitlines():
            if line.startswith("Rotate:"):
                rot = int(line.split(":")[1])
            elif line.startswith("Orientation confidence:"):
                conf = float(line.split(":")[1])
        if rot and conf is not None and conf >= float(ocr_cfg.get("osd_min_confidence", 1.5)):
            return rot % 360
    except Exception:
        pass
    finally:
        tmp.unlink(missing_ok=True)
    return 0


# ---------------------------------------------------------------- helpers

def _clean(text: str) -> str:
    lines = [ln.rstrip() for ln in text.replace("\r", "").split("\n")]
    cleaned, blank = [], 0
    for ln in lines:
        if ln.strip():
            cleaned.append(ln)
            blank = 0
        else:
            blank += 1
            if blank == 1:
                cleaned.append("")
    return "\n".join(cleaned).strip()


def join_pages(pages: list[dict]) -> str:
    return "\n\n".join(f"--- page {p['page_no']} ---\n{p['text']}" for p in pages)


def rotated_pdf_bytes(path: Path, pages: list[dict]) -> bytes | None:
    """If any page needed turning, return the document with those pages' /Rotate set so viewers show
    them upright. Returns None when nothing needs to change."""
    if not any(p.get("rotation") for p in pages):
        return None
    doc = open_as_pdf(path)
    for p in pages:
        if p.get("rotation"):
            page = doc[p["page_no"] - 1]
            page.set_rotation((page.rotation + p["rotation"]) % 360)
    data = doc.tobytes()
    doc.close()
    return data
