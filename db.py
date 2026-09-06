"""SQLite schema and connection. One file holds documents, page text, FTS5 indexes, and category proposals."""
from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id                  INTEGER PRIMARY KEY,
    sha256              TEXT UNIQUE NOT NULL,
    original_name       TEXT NOT NULL,
    original_path       TEXT NOT NULL,      -- untouched copy under originals/
    current_path        TEXT NOT NULL,      -- where the file lives now
    filename            TEXT,               -- generated name
    category            TEXT,               -- folder it was filed under, or '_unsorted'
    proposed_category   TEXT,               -- what the classifier wanted, even if not accepted
    category_confidence REAL,
    doc_type            TEXT,
    doc_date            TEXT,               -- YYYY-MM-DD, YYYY-MM, YYYY, or NULL
    title               TEXT,
    parties             TEXT,               -- JSON array
    summary             TEXT,
    keywords            TEXT,               -- space-separated
    language            TEXT,
    page_count          INTEGER,
    ocr_pages           INTEGER,            -- pages that needed OCR
    status              TEXT NOT NULL,      -- ingested | filed | unsorted | error
    needs_review        INTEGER NOT NULL DEFAULT 0,  -- filed by policy, not by a person
    filed_sha256        TEXT,               -- hash of the archived PDF (differs from sha256 for converted images)
    error               TEXT,
    ingested_at         TEXT NOT NULL,
    filed_at            TEXT
);

CREATE TABLE IF NOT EXISTS pages (
    id          INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    page_no     INTEGER NOT NULL,
    text        TEXT NOT NULL,
    ocr         INTEGER NOT NULL DEFAULT 0,
    rotation    INTEGER NOT NULL DEFAULT 0,  -- clockwise turn applied to read a sideways scan
    UNIQUE(document_id, page_no)
);

CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5(
    text, content='pages', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS pages_ai AFTER INSERT ON pages BEGIN
    INSERT INTO pages_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS pages_ad AFTER DELETE ON pages BEGIN
    INSERT INTO pages_fts(pages_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;
CREATE TRIGGER IF NOT EXISTS pages_au AFTER UPDATE ON pages BEGIN
    INSERT INTO pages_fts(pages_fts, rowid, text) VALUES ('delete', old.id, old.text);
    INSERT INTO pages_fts(rowid, text) VALUES (new.id, new.text);
END;

CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(
    title, summary, keywords, parties, doc_type, filename,
    content='documents', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS docs_ai AFTER INSERT ON documents BEGIN
    INSERT INTO docs_fts(rowid, title, summary, keywords, parties, doc_type, filename)
    VALUES (new.id, new.title, new.summary, new.keywords, new.parties, new.doc_type, new.filename);
END;
CREATE TRIGGER IF NOT EXISTS docs_ad AFTER DELETE ON documents BEGIN
    INSERT INTO docs_fts(docs_fts, rowid, title, summary, keywords, parties, doc_type, filename)
    VALUES ('delete', old.id, old.title, old.summary, old.keywords, old.parties, old.doc_type, old.filename);
END;
CREATE TRIGGER IF NOT EXISTS docs_au AFTER UPDATE ON documents BEGIN
    INSERT INTO docs_fts(docs_fts, rowid, title, summary, keywords, parties, doc_type, filename)
    VALUES ('delete', old.id, old.title, old.summary, old.keywords, old.parties, old.doc_type, old.filename);
    INSERT INTO docs_fts(rowid, title, summary, keywords, parties, doc_type, filename)
    VALUES (new.id, new.title, new.summary, new.keywords, new.parties, new.doc_type, new.filename);
END;

CREATE TABLE IF NOT EXISTS pending_categories (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    description TEXT,
    document_id INTEGER REFERENCES documents(id) ON DELETE SET NULL,
    status      TEXT NOT NULL DEFAULT 'pending',   -- pending | approved | rejected
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS search_log (
    id          INTEGER PRIMARY KEY,
    question    TEXT,
    terms       TEXT NOT NULL,
    result_ids  TEXT,
    created_at  TEXT NOT NULL
);
"""


def connect(path: str | Path) -> sqlite3.Connection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA)
    _migrate(con)
    return con


def _migrate(con: sqlite3.Connection) -> None:
    """Add columns introduced after a database was first created."""
    cols = {r["name"] for r in con.execute("PRAGMA table_info(documents)")}
    if "needs_review" not in cols:
        con.execute("ALTER TABLE documents ADD COLUMN needs_review INTEGER NOT NULL DEFAULT 0")
    if "filed_sha256" not in cols:
        # hash of the file in the archive; differs from sha256 when an image was converted to PDF
        con.execute("ALTER TABLE documents ADD COLUMN filed_sha256 TEXT")
    pcols = {r["name"] for r in con.execute("PRAGMA table_info(pages)")}
    if "rotation" not in pcols:
        con.execute("ALTER TABLE pages ADD COLUMN rotation INTEGER NOT NULL DEFAULT 0")
    con.commit()
