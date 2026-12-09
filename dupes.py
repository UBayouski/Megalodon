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
    best_a: dict[int, float] = {}       # page of a -> its best score against any page of b
    hit_b: set[int] = set()
    for i, page_a in enumerate(a):
        for j, page_b in enumerate(b):
            score = page_similarity(page_a, page_b)
            if score is not None:
                best_a[i] = max(score, best_a.get(i, 0.0))
                hit_b.add(j)
    matched = min(len(best_a), len(hit_b))      # one page matching two pages of the other counts once
    if matched * 2 < min(len(a), len(b)):
        return None
    return {"pages_matched": matched, "pages": [len(a), len(b)],
            "similarity": round(sum(best_a.values()) / len(best_a), 2)}


def fingerprints(texts) -> list[Fingerprint]:
    """Fingerprints of the pages that have enough text to compare."""
    return [fp for fp in map(fingerprint, texts) if len(fp[0]) >= MIN_WORDS]


class Index:
    """Fingerprints of everything a new document can be a rescan of: the database, then this run's files."""

    def __init__(self) -> None:
        self.entries: list[tuple[str, list[Fingerprint]]] = []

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
            index.entries.append((labels[doc_id], fingerprints(pages)))
        return index

    def add(self, label: str, pages: list[dict]) -> None:
        self.entries.append((label, fingerprints(p["text"] for p in pages)))

    def matches(self, pages: list[dict]) -> list[dict]:
        """Known documents this one looks like, closest first:
        [{"of": label, "pages_matched": 2, "pages": [3, 2], "similarity": 0.61}, ...]
        `pages` is the number of comparable pages in this document and in the other one."""
        fps = fingerprints(p["text"] for p in pages)
        found = []
        for label, other in self.entries:
            result = compare(fps, other)
            if result:
                found.append({"of": label, **result})
        return sorted(found, key=lambda m: (-m["pages_matched"], -m["similarity"]))


def describe(match: dict) -> str:
    """One line for the plan table and the log."""
    n, (mine, theirs) = match["pages_matched"], match["pages"]
    return (f"{n} page{'s' if n != 1 else ''} also in {match['of']} "
            f"({mine} vs {theirs} pages, {match['similarity']:.0%} of the words)")
