"""Near-duplicate detection for rescans.

The same paper scanned twice gives two different files, so the SHA-256 check cannot see it. This compares
the extracted text instead, page against page: the words, and separately the numbers (dates, amounts,
account and reference numbers), which are what tell a rescan apart from next month's statement or another
receipt on the same template.

Pages are compared one to one because OCR of a dense invoice is noisy: two scans of the same page share
only about 60% of their words, and a second scan often has a page more or a page less. Two documents are
flagged when at least half the pages of the shorter one turn up in the other.

It only flags. Whether two documents really are the same is for a person to decide.
"""
from __future__ import annotations

import re

FLAG = "possible-duplicate"

MIN_WORDS = 20              # a page with fewer distinct words has too little text to compare
MIN_NUMBERS = 5             # below this the numbers cannot tell two pages apart
WORDS_JACCARD = 0.5         # shared words / all words of the two pages, when the numbers agree too
NUMBERS_JACCARD = 0.5
WORDS_ONLY_JACCARD = 0.8    # stricter bar for a page with hardly any numbers on it

_WORD = re.compile(r"[^\W\d_]{3,}")
_NUMBER = re.compile(r"\d(?:[\d.,/\-:]*\d)?")
_NOT_DIGIT = re.compile(r"\D")

Fingerprint = tuple[frozenset, frozenset]


def fingerprint(text: str | None) -> Fingerprint:
    """(words, numbers) of one page."""
    text = (text or "").lower()
    digits = (_NOT_DIGIT.sub("", m) for m in _NUMBER.findall(text))
    return frozenset(_WORD.findall(text)), frozenset(d for d in digits if len(d) >= 3)


def _jaccard(a: frozenset, b: frozenset) -> float:
    return len(a & b) / len(a | b)


def page_similarity(a: Fingerprint, b: Fingerprint) -> float | None:
    """Share of words in common if the two look like the same page, else None."""
    (words_a, numbers_a), (words_b, numbers_b) = a, b
    words = _jaccard(words_a, words_b)
    if min(len(numbers_a), len(numbers_b)) < MIN_NUMBERS:
        return words if words >= WORDS_ONLY_JACCARD else None
    if words >= WORDS_JACCARD and _jaccard(numbers_a, numbers_b) >= NUMBERS_JACCARD:
        return words
    return None


def compare(a: list[Fingerprint], b: list[Fingerprint]) -> dict | None:
    """Two documents as lists of page fingerprints. None unless they look like the same document."""
    if not a or not b:
        return None
    scores: list[dict[int, float]] = []         # page of a -> {page of b: score} for the pairs that match
    for page_a in a:
        row = {}
        for j, page_b in enumerate(b):
            score = page_similarity(page_a, page_b)
            if score is not None:
                row[j] = score
        scores.append(row)

    # Pair the pages off one to one, so a cover sheet that resembles every page of the other document
    # counts once. Augmenting paths; the documents are a handful of pages each.
    owner: dict[int, int] = {}                  # page of b -> the page of a it is paired with

    def place(i: int, tried: set[int]) -> bool:
        for j in sorted(scores[i], key=scores[i].get, reverse=True):
            if j in tried:
                continue
            tried.add(j)
            if j not in owner or place(owner[j], tried):
                owner[j] = i
                return True
        return False

    for i in range(len(a)):
        place(i, set())
    matched = len(owner)
    if not matched or matched * 2 < min(len(a), len(b)):
        return None
    return {"pages_matched": matched, "pages": [len(a), len(b)],
            "similarity": round(sum(scores[i][j] for j, i in owner.items()) / matched, 2)}


def fingerprints(texts) -> list[Fingerprint]:
    """Fingerprints of the pages that have enough text to compare."""
    return [fp for fp in map(fingerprint, texts) if len(fp[0]) >= MIN_WORDS]


class Index:
    """Fingerprints of everything a new document can be a rescan of: the database, then this run's files."""

    def __init__(self) -> None:
        # (ref, label, page fingerprints, total pages). ref is "#12" for a filed document, else a file name.
        self.entries: list[tuple[str, str, list[Fingerprint], int]] = []

    @classmethod
    def from_db(cls, con) -> "Index":
        index = cls()
        texts: dict[int, list[str]] = {}
        labels: dict[int, str] = {}
        for r in con.execute("SELECT d.id, d.filename, d.original_name, p.text FROM documents d "
                             "JOIN pages p ON p.document_id = d.id ORDER BY d.id, p.page_no"):
            texts.setdefault(r["id"], []).append(r["text"])
            labels[r["id"]] = f"#{r['id']} {r['filename'] or r['original_name']}"
        for doc_id, pages in texts.items():
            index.entries.append((f"#{doc_id}", labels[doc_id], fingerprints(pages), len(pages)))
        return index

    def add(self, name: str, pages: list[dict]) -> None:
        self.entries.append((name, name, fingerprints(p["text"] for p in pages), len(pages)))

    def matches(self, pages: list[dict], exclude: str | None = None) -> list[dict]:
        """Known documents this one looks like, closest first:
        [{"of": label, "ref": "#12", "pages_matched": 2, "pages": [3, 2], "total_pages": [3, 2],
          "similarity": 0.61, "contained": False}, ...]
        `pages` counts the comparable pages of this document and of the other, `total_pages` all of them.
        `contained` means every page of this document was found in the other: it adds nothing to it."""
        fps = fingerprints(p["text"] for p in pages)
        found = []
        for ref, label, other, total in self.entries:
            if ref == exclude:
                continue
            result = compare(fps, other)
            if result:
                found.append({"of": label, "ref": ref, **result, "total_pages": [len(pages), total],
                              "contained": result["pages_matched"] == len(pages)})
        return sorted(found, key=lambda m: (-m["pages_matched"], -m["similarity"]))


def describe(match: dict) -> str:
    """One line for the plan table and the log."""
    n, (mine, theirs) = match["pages_matched"], match.get("total_pages") or match["pages"]
    return (f"{n} page{'s' if n != 1 else ''} also in {match['of']} "
            f"({mine} vs {theirs} pages, {match['similarity']:.0%} of the words)")
