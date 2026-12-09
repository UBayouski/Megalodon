# Megalodon — Design and Architecture

Status: implemented and verified on synthetic documents, 2026-09-03. This document is the source of truth for how the system is meant to work. When code and this document disagree, fix one of them.

## 1. Purpose

Megalodon turns a growing pile of scanned personal documents into three things:

1. A searchable text store that a Claude Code session can query to answer "find me the document about X".
2. A tidy file tree in OneDrive where every document has a meaningful name and sits in a category folder.
3. A record, per document, of what it is: date, type, parties, a plain-language summary, and search keywords.

The operator is a person working through Claude Code. There is no web UI, no daemon, no server. Every action is a script run on demand.

## 2. Goals and non-goals

Goals:

- Each document is read by OCR and by Claude exactly once. Search never calls a model to index.
- Search survives vocabulary mismatch: a query for "oil change" finds an invoice that says "lubrication service".
- The file tree in OneDrive is usable without the database. Names and folders carry the meaning on their own.
- Every automated decision that can be wrong (category, name) is reviewable and reversible through scripts that keep files and database in sync.
- Everything lives in one SQLite file plus the files themselves. Backup is a copy.

Non-goals, deliberately:

- No vector search. Revisited only when `misses.md` shows vocabulary-mismatch failures that summaries and query expansion do not cover.
- No text layer written back into PDFs. That would need OCRmyPDF and Ghostscript; the database holds the text.
- No automatic watching of the inbox. Ingest is a manual, supervised run.
- No multi-user access. One person, one machine, one database.

## 3. Decisions and why

| Decision | Alternatives considered | Why this one |
|---|---|---|
| SQLite + FTS5 as the only index | Vector store; Claude reading files directly | FTS5 is in the standard library, needs no service, gives BM25 ranking, prefix and phrase queries, and one-file backup. Direct file reading does not scale past a few hundred documents and cannot rank. |
| Claude writes a plain-language summary and keywords at ingest | Embeddings for semantic match | The summary is written by a model that has the whole page in front of it, in the words a person would search for. This closes most of the vocabulary gap before any query runs, and it is inspectable text rather than an opaque vector. |
| Query expansion by Claude Code at search time | Single literal query | Claude supplies domain vocabulary per question. Combined with summaries this is two independent chances to bridge wording. |
| Reciprocal Rank Fusion to merge result lists | Score normalisation; single combined query | BM25 scores from different tables and terms are not comparable; RRF uses rank only and rewards documents hit by several terms. It is ten lines and later accepts a vector ranking as one more list. |
| Page-level rows for text | Document-level text; fixed-size chunks | A page is a natural boundary on scanned material, gives page-number citations for free, and is the right chunk size if embeddings are ever added. |
| PyMuPDF built-in OCR with Tesseract language data | OCRmyPDF; pytesseract; cloud OCR | One Python dependency, no Ghostscript, no subprocess. OCR is only run on pages whose text layer is empty, so born-digital PDFs cost nothing. |
| `claude -p` as the default classification backend | Anthropic SDK with an API key | Bills to the existing Claude Code subscription and needs no key. The SDK backend exists in the same module for large batches where per-token billing is cheaper. |
| Structured output via JSON schema | Free-text parsing | Both backends support a schema; the result is a validated object and the parser has nothing to guess. |
| New categories are proposals, not decisions | Let the model create folders freely | Left alone the model drifts into near-duplicates ("Auto", "Vehicle", "Car"). Proposals wait in `_unsorted` until a person approves, merges, or rejects. |
| Filenames carry date, type, party, title | Keep original scanner names; ID-based names | The OneDrive tree must be useful without the database. Date-first sorts chronologically inside a category. |
| Originals are kept untouched | Only keep the filed copy | Costs disk, buys the ability to redo everything. Nothing in the pipeline ever writes into `originals/`. |

## 4. System overview

```
 scanner / phone                                    OneDrive (local folder)
       │                                                     ▲
       ▼                                                     │ move + rename
  inbox/  ──►  ingest.py  ──►  ocr.py  ──►  llm.py  ──►  archive/<Category>/<name>.pdf
                  │             (PyMuPDF     (one call:                │
                  │              + Tesseract) date, type,              │ _unsorted/ when
                  │                            parties,                │ category is new
                  ▼                            summary,                │ or uncertain
             originals/                        keywords,               ▼
             (write-once copy)                 category)      pending_categories
                  │
                  ▼
           db/archive.sqlite
           documents · pages · pages_fts · docs_fts · pending_categories · search_log
                  ▲                                        ▲
                  │ FTS5 MATCH + RRF                       │ approve / merge / refile
             search.py  ◄── terms ──  Claude Code  ──►  categories.py
                                       (operator: expands the question,
                                        reads the hits, answers)
```

Three scripts form the surface. Everything else is a module they share.

| File | Role |
|---|---|
| `config.toml` | All paths and tunables. Read at start of every script. |
| `ingest.py` | Inbox to archive, one file at a time. Idempotent per file via SHA-256. |
| `search.py` | Term search, RRF merge, document show, inventory list. Logs every search. |
| `categories.py` | Category list and lifecycle; every file move that is not an ingest. |
| `ocr.py` | Open PDF or image as PDF; per-page text with OCR fallback. |
| `llm.py` | Prompt, JSON schema, two backends, normalisation. |
| `db.py` | Schema and connection. Creates tables and triggers on first use. |
| `common.py` | Config loading, slugs, category file parsing, unique paths. |
| `search.py --related ID` | Related documents, computed at query time from page text: nothing is stored. A number found only in documents of one date (an invoice or work-order number) marks the same occasion; a number found across dates (VIN, account, customer file, but also a dealer's licence or a part number) marks something longer-lived and ranks below. Phone numbers and anything in more than 15% of the archive are ignored. A stored graph or identifier table was considered and left out: OCR misreads identifiers, raw co-occurrence over-links (one shared number joined 29 of 42 documents), and nothing stored means nothing to keep in step after a re-OCR. |
| `fix.py` | Corrections to a filed document: `meta` changes date, title or type and renames the file to match; `reocr` reads the text again from `originals/` and rebuilds the archived PDF if a page's turn changed. |
| `dupes.py` | Rescan detection: compares a new document's words and numbers with the database and the current run. Flags, never decides. |
| `categories.md` | The category list, human-edited, model-read. |
| `CLAUDE.md` | Operating instructions for the Claude Code session. |
| `misses.md` | Log of searches that should have hit. Input to the embeddings decision. |

## 4a. Configuration

The project is meant to be cloned and run by other people, so nothing personal is tracked. `config.toml`, `categories.md`, `.env`, `misses.md`, and all data folders are git-ignored; `*.example.*` templates are tracked and `megalodon.py init` copies them.

Lookup order for the config file: `$MEGALODON_CONFIG`, `./config.toml`, `~/.megalodon/config.toml`. Values merge as defaults, then file, then environment (`MEGALODON_ARCHIVE`, `MEGALODON_BACKEND`, and so on). Paths accept `~` and environment variables and resolve relative to the config file's folder, so a config can live outside the checkout. Secrets never go in the config; `ANTHROPIC_API_KEY` comes from the environment or a `.env` file next to the config, loaded without overriding existing variables.

Tesseract data is auto-detected from `TESSDATA_PREFIX` and the standard install locations on Windows, macOS, and Linux, with a config override. `megalodon.py doctor` verifies every external dependency and prints the fix for each failure.

## 5. File system contract

| Location | Rule |
|---|---|
| `inbox/` | Drop zone. PDF, PNG, JPG, TIF, BMP, WEBP. Files leave after ingest. Unsupported extensions are ignored. |
| `inbox/_duplicates/` | Files whose SHA-256 already exists in `documents`, and rescans the reviewer confirmed in the plan. Left for the person to delete. |
| `originals/` | Untouched copy of every raw scan under its original name, collision-suffixed. Write-once. |
| `archive/<Category>/` | Filed documents. Folder name equals the `category` column. |
| `archive/_unsorted/` | Documents with a new or low-confidence category. Cleared by `categories.py approve` or `refile`. |
| `db/archive.sqlite` | The database, WAL mode. Delete it to start over. |

Nobody renames or moves files under `archive/` by hand. The database row is the authority on where a file is; `categories.py` is how it changes.

## 6. Data model

`documents`: one row per file.

| Column | Meaning |
|---|---|
| `sha256` | Content hash, unique. Duplicate detection and idempotent re-runs. |
| `original_name`, `original_path` | What the scanner called it; where the untouched copy lives. |
| `current_path`, `filename` | Where the filed copy is now and its generated name. |
| `category` | Folder it is in. `_unsorted` until approved. |
| `proposed_category`, `category_confidence` | What the classifier wanted and how sure it was, kept even when overridden. |
| `doc_type`, `doc_date`, `title`, `parties`, `summary`, `keywords`, `language` | Classification output. `parties` is JSON; `keywords` is space-joined for FTS. |
| `page_count`, `ocr_pages` | Size and how much of it needed OCR. A quality signal. |
| `status` | `ingested` (rows written, file not yet moved), `filed`, `unsorted`, `error`. |
| `ingested_at`, `filed_at` | UTC timestamps. |

`pages`: one row per page, `(document_id, page_no)` unique, with the text and an `ocr` flag.

Two FTS5 external-content indexes, kept in sync by triggers:

- `pages_fts` over `pages.text`. Where the literal words live.
- `docs_fts` over `title, summary, keywords, parties, doc_type, filename`. Where the plain-language vocabulary lives. Column weights at query time favour title and summary.

Both use the `unicode61` tokenizer with diacritics removed, so "café" and "cafe" match.

`pending_categories`: name, description, the document that prompted it, and `pending | approved | rejected`.

`search_log`: question, terms, result ids, time. Together with `misses.md` this is the evidence base for whether search is good enough.

## 7. Ingest flow

Ingest is split into analysis, which costs time and money and touches no files, and filing, which is cheap and touches disk. The split is what makes the plan flow possible: analysis runs once, a person reviews the result, filing runs later from the stored result.

### Plan flow (default)

`ingest --dry-run` runs analysis on every inbox file and writes `plan.json`: per file, the hash, the extracted page text, the classification, flags (`new-category`, `low-confidence`, `possible-duplicate`, `low-text`, `same-name`), and a `decision` block with the proposed category, filename, date, type, title and parties, and a description for a category that does not exist yet. What is in `decision` is what gets stored: editing the date or a party there changes the row, and the file name follows unless the reviewer set one of their own.

The dry-run works in three passes. First every file is hashed and read (OCR), with no model call. Then every file is compared with the database and with the rest of the batch, in both directions: a file whose every page is found in another document is a rescan that adds nothing, so it is not classified and its decision is preset to `{"skip": "duplicate", "duplicate_of": ...}`; of two scans with the same pages the later file name is the rescan, of a short and a long one the short one. A sheet with no text and no ink is marked `blank` and left in the inbox. Only then is the rest classified. The plan is written after every file, and a second `--dry-run` picks it up: nothing already read is OCR'd again, nothing already classified is classified again, and decisions are kept. To keep a file the dry-run set aside as a rescan, set its decision to `{"skip": false}` and run `--dry-run` again; only that file is classified. `--fresh` ignores the existing plan, `--classify-all` classifies rescans too.

The first and third passes run in parallel. OCR is CPU-bound and PyMuPDF is not thread-safe, so files are read in separate processes (`[ingest] ocr_workers`, one Tesseract thread each); the text is identical to reading one file at a time. Classification waits on the model, so it uses threads (`classify_workers`, three by default to stay clear of rate limits). Measured on this machine: 42 files, 98 pages, read in 40 s with 8 processes against about 250 s serially; six classification calls in 16 s against 44 s. The one-step unattended run stays serial.

At `--plan`, `skip: true` leaves a file in the inbox, and `skip: "duplicate"` moves it to `inbox/_duplicates/`, but only after the filing, and only if the document named in `duplicate_of` (a `#id` or a file name from the same plan) is in the archive. Otherwise it stays where it is: the only copy of something is never quarantined. Every move re-checks the file's hash against the plan. Nothing moves. The operator reviews the printed table, edits decisions in the plan, and runs `ingest --plan`. Apply re-hashes each file to confirm it is unchanged, creates any category the decisions name, and files. No OCR and no model call happen during apply, so the review can take as long as it needs and the apply is seconds.

This is the flow Claude Code drives: it presents the table, asks about flagged items, edits the plan, applies. No document is ever parked in a holding folder in this flow.

### One-step flow (unattended)

`ingest` with no flags does analysis and filing in one pass. Documents with flags follow the `on_unknown` policy: `unsorted` parks them under `_unsorted` with a category proposal, `auto-create` trusts the model and creates the folder, `best-guess` never creates folders and uses the first listed category. Anything filed by policy rather than by a person carries `needs_review = 1`, and `categories review` lists it.

### Per file, in order

1. Hash the file. If the hash exists, move the file to `inbox/_duplicates/` and stop.
2. Open as PDF. Images are converted in memory.
3. Extract text per page. A page with fewer than `min_chars_per_page` characters in its text layer is OCR'd at `dpi` with `languages`. If the OCR output has too few word-like tokens (`min_word_ratio`) or too few well-formed words (`min_clean_ratio`), the page was probably scanned sideways or upside down: Tesseract's orientation detector is asked first when the executable is present, then the page is OCR'd at the candidate turns and the one with the most well-formed words wins. Well-formed means letters only, cased as lower, UPPER or Title; text read upside down still comes out as letters, but in mixed case with symbols inside the words, which is why a plain count of word-like tokens cannot tell the two apart. The turn is recorded per page.
4. Classify: one call with the joined page text (truncated at `max_chars`), the original filename, and the category list with descriptions.
5. Compare the text with every document in the database and every file already seen in this run. A rescan of the same paper has a different hash, so step 1 cannot catch it. Pages are compared one to one: two pages match when they share at least half their words and half their numbers; the numbers (dates, amounts, references) are what separate a rescan from next month's statement or another receipt on the same template. Two documents match when at least half the pages of the shorter one have a matching page in the other, so a scan with a page more or less still matches. The bar is this low because OCR of a dense invoice is noisy: two scans of the same page share only about 60% of their words. `--dry-run` adds the `possible-duplicate` flag and a `possible_duplicates` list to the plan item; the one-step run files the document and sets `needs_review`. Nothing is skipped automatically.
6. Decide the folder: from the plan, or from the policy.
7. Copy the raw file to `originals/`. Insert the `documents` row with `status = ingested` and `current_path` still pointing at the inbox, then the `pages` rows and any proposal. Commit.
8. Move the file to its folder under its generated name. If any page was turned, the archived copy gets that page's `/Rotate` flag set so viewers show it upright; the original keeps the scan as it came. Update `current_path`, `filename`, `category`, `status`, `filed_at`, and `filed_sha256`, the hash of the archived PDF, which differs from `sha256` when an image was converted or a page was turned. Commit.

Failure behaviour:

- OCR or classification error: nothing is written, the file stays in the inbox, the run continues with the next file and exits non-zero at the end.
- Failure between 7 and 8 (a locked file, a full disk, a crash): a row with `status = ingested` points at the inbox path and the file is still there. Such a row is not a duplicate. The next run files the document again and `file_document()` picks the row up: it reuses the copy in `originals/`, rewrites the metadata and pages, and completes the move.
- Model refusal or malformed output: two attempts, then the file is skipped with the error printed.

`--dry-run` performs steps 1 through 6 and prints the plan. Use it on every new kind of document.

## 8. Classification contract

One call returns one object. Fields, and what they are for:

| Field | Used by |
|---|---|
| `doc_date` | Filename prefix, date filters in search. Partial dates allowed. |
| `doc_type` | Filename, `docs_fts`, filter. One or two lowercase words from a suggested list. |
| `title` | Filename tail. No dates, no party names, at most six words. |
| `parties` | Filename (first party), `docs_fts`. |
| `summary` | `docs_fts`. Two to four sentences in everyday words. This is the semantic layer. |
| `keywords` | `docs_fts`. Eight to fifteen terms including synonyms for formal wording, identifiers, models, amounts. |
| `language` | Recorded; future per-language OCR or tokenizer choices. |
| `category`, `category_is_new`, `new_category_description`, `confidence` | Folder decision and proposal. |

Prompt principles: prefer an existing category; do not stretch one across domains (a vet record is not Medical); write summary and keywords in the words a person would search for; infer through OCR errors where obvious.

The `claude -p` backend runs with tools disabled, no MCP servers, no settings or CLAUDE.md, no session persistence, and the JSON schema attached. That keeps a call to roughly 9K tokens instead of the 98K a fully loaded session would carry. `--bare` is not used because it bypasses the credential store.

## 9. Naming convention

```
YYYY-MM-DD_type_party_title.pdf
2024-03-15_invoice_bobs-garage_oil-change.pdf
undated_letter_city-council_parking-permit-renewal.pdf
```

Parts are slugified: ASCII only, lowercase, hyphens, apostrophes dropped rather than replaced. The party is dropped from the title if the model repeated it; a trailing type word is dropped from the title if it equals `doc_type`. Total length is capped at 120 characters. Collisions get `_2`, `_3`.

## 10. Category lifecycle

Document states: `ingested → filed` or `ingested → unsorted → filed`.

Category states: a name the model proposes becomes a `pending` row. A person then does one of:

- `approve NAME`: appended to `categories.md` with the proposal's description; every unsorted document that proposed it is moved into the new folder.
- `reject NAME`: proposals marked rejected; documents stay unsorted until `refile`.
- `merge FROM INTO`: documents move, `FROM` is removed from the list, its empty folder is deleted.
- `rename OLD NEW`: list entry and folder renamed, documents moved.
- `refile [--all]`: re-classify unsorted documents (or all) against the current list. Also refreshes summary and keywords.
- `assign ID NAME`: move one document to a category through the pipeline, creating the category if needed, and clear its review flag. The single-document correction.
- `review`: list documents filed by policy or still unsorted.
- `sync [--apply]`: walk the archive folder, identify every PDF by content hash (`sha256` or `filed_sha256`, with a filename match as last resort), and update path, name, and category for files a person moved or renamed in Explorer or the cloud drive. Reports files it does not know and rows whose file is gone. This is what makes manual reorganisation safe: the database follows the folder, not the other way round.

Descriptions matter more than names. The classifier matches on them, so a good description says what does not belong as well as what does.

## 11. Search design

Input is a list of terms, produced by Claude Code from the user's question. Guidance in `CLAUDE.md`: literal words, synonyms, trade vocabulary, product and organisation names, identifiers, and the important single words on their own since multi-word terms match as exact phrases.

Per term, two FTS5 queries: `pages_fts` for the literal text and `docs_fts` for the summary vocabulary, each returning the top 60 by BM25. That yields up to two ranked lists per term. RRF with k = 60 merges them all into one document ranking; a document found by several terms or in both indexes rises. The best page and snippet per document come from the first page hit.

Filters (`--category`, `--since`, `--until`) apply after ranking. The natural-language question, the terms, and the result ids are logged.

Term syntax passes through to FTS5: plain words become a quoted phrase, `camar*` is a prefix match, `NEAR(...)`, `OR`, `AND`, `NOT` are honoured.

Claude Code then reads the top hits with `--show` and judges relevance from content. Retrieval narrows; the model decides.

## 12. Operating model

Claude Code is the operator. The session reads `CLAUDE.md`, which defines two workflows:

- Ingest: list the inbox, dry-run, report anomalies, wait for go-ahead, run, report pending proposals.
- Search: expand terms, run `search.py`, open the top hits, answer with paths and page numbers, log misses.

Everything is also runnable by hand from a terminal; Claude Code adds judgment, not capability.

## 13. Privacy and cost

Document text is sent to Anthropic once per document for classification. Nothing is sent at search time. OneDrive syncs the filed PDFs but not the database or originals, which stay on the local disk.

Per document, one classification call at about 9K tokens on the subscription. OCR runs locally. For thousands of documents, the SDK backend with the Batch API halves the cost; switching is a config change.

## 14. Evolution path

Each step below is additive; none requires redoing OCR.

1. Tune from evidence: read `misses.md` and `search_log`; adjust prompt wording for summaries and keywords; refine category descriptions.
2. Embeddings, if warranted: a `page_vectors` table via sqlite-vec, a local or hosted embedding model, one more ranked list fed into the same RRF. Chunk = page, prefixed with document title and date.
3. Searchable PDFs in OneDrive: run OCRmyPDF over `originals/` into a sidecar tree if Windows search over the files themselves becomes valuable. Needs Ghostscript.
4. Batch ingest: SDK backend with the Message Batches API for large backlogs.
5. Re-classification on schema change: `refile --all` already re-runs the model over stored text.

## 15. Open questions

- Multi-document scans in one PDF need splitting before ingest. Not handled; a page-range split tool is the likely answer.
- Non-English scans: `languages = "eng+xxx"` needs the matching Tesseract data files installed. Not yet exercised.
- Handwriting: Tesseract will produce noise. A vision-model OCR fallback for pages with very low text yield is the obvious extension, gated on `ocr_pages` and character count.
