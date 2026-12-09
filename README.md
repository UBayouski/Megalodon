# Megalodon

Turn a pile of scanned documents into a searchable, tidily named archive. Drop scans in a folder; each one is OCR'd, read once by Claude, renamed to `2024-03-15_invoice_bobs-garage_oil-change.pdf`, and filed under a category folder in your cloud drive. Full text and metadata go into one SQLite file. Claude Code then answers "find the document about X" against that database.

No server, no vector store, no daemon. Three scripts and a SQLite file.

## How it works

```
inbox/  →  OCR (Tesseract)  →  one Claude call  →  archive/<Category>/<date>_<type>_<party>_<title>.pdf
                                   │
                                   └──►  db/archive.sqlite  (page text + summary + keywords, FTS5)
```

- **Ingest once.** Text is read from the PDF's text layer, or OCR'd when there is none. Claude returns the date, type, parties, a plain-language summary, search keywords, and a category. The file is renamed and moved. An untouched copy of the raw scan is kept.
- **Search locally.** Keyword search over page text and over the summaries, merged by rank. No model call at search time. Claude Code expands your question into terms and reads the top hits.
- **Categories stay tidy.** Unknown categories are proposals, not folders. They wait in `_unsorted` until you approve, merge, or reject them.

## Requirements

- Python 3.11 or newer, with SQLite FTS5 (python.org and Homebrew builds have it; `python megalodon.py doctor` checks).
- Tesseract language data. Install Tesseract and the pipeline finds it:
  - Windows: `winget install UB-Mannheim.TesseractOCR`
  - macOS: `brew install tesseract`
  - Debian/Ubuntu: `sudo apt install tesseract-ocr` (plus `tesseract-ocr-<lang>` for other languages)
- One of:
  - **Claude Code** installed and logged in. Classification runs through `claude -p` on your subscription. No API key.
  - **An Anthropic API key**, for large backlogs or no subscription. Set `backend = "anthropic"`.

## Setup

```bash
git clone https://github.com/<you>/megalodon
cd megalodon
pip install -r requirements.txt
python megalodon.py init        # creates config.toml, categories.md, .env, and the working folders
```

Then edit `config.toml`. The one setting you must change is `archive`, the folder where filed documents go. Point it at something your cloud drive syncs:

```toml
[paths]
archive = "%OneDrive%/Documents/Archive"        # Windows OneDrive
# archive = "~/Library/CloudStorage/Dropbox/Archive"
# archive = "~/Google Drive/Archive"
```

If you use the API backend, put the key in `.env`:

```
ANTHROPIC_API_KEY=sk-ant-...
```

Check everything:

```bash
python megalodon.py doctor
```

Edit `categories.md` to match your life. The descriptions matter more than the names; the classifier matches on them.

## Use

The recommended flow is two steps: a dry run that does all the OCR and classification and writes a plan, then an apply that moves files exactly as the plan says.

```bash
python megalodon.py ingest --dry-run      # OCR everything, set rescans and blank sheets aside, classify the rest, write db/plan.json, move nothing
#   ... review the table; edit db/plan.json to change a category or filename, or set "skip": true
python megalodon.py ingest --plan         # apply the plan: no model calls, files go straight to their folders
```

The plan is where you decide. A proposed category you do not like becomes whatever you type; a new category is created the moment the plan is applied, with the description from the plan. Nothing waits in a holding folder.

For an unattended run there is a one-step mode, `python megalodon.py ingest`, which follows the `on_unknown` policy in the config: park unknowns in `_unsorted`, let the model create categories, or file under a best guess. Whatever it filed by guesswork is listed by `categories review`.

```bash
python megalodon.py search "oil change" camaro    # keyword search, rank-merged
python megalodon.py search --show 7               # metadata and full text of document 7
python megalodon.py categories list               # categories with document counts
python megalodon.py categories assign 7 Insurance # move one document (category created if new)
python megalodon.py categories merge Auto Vehicle # fold a duplicate category
python megalodon.py categories sync --apply       # after moving or renaming files by hand in the archive
python megalodon.py search --related 12            # documents of the same occasion, vehicle or account
python megalodon.py fix meta 12 --date 2018-07-20 # correct a date, title or type; the file is renamed to match
python megalodon.py fix reocr 13 --dry-run        # re-read garbled or upside-down pages from originals/
```

`sync` walks the archive folder, recognises every file by content hash, and updates paths, names, and categories in the database to match what you did in Explorer or your cloud drive. Run it without `--apply` to see the differences first.

Or open Claude Code in this folder and ask. `CLAUDE.md` tells it how to run the dry-run and plan flow, how to expand a question into search terms, and how to log misses.

## Configuration

Config is looked up in this order: `$MEGALODON_CONFIG`, `./config.toml`, `~/.megalodon/config.toml`. Every key has a default; `config.example.toml` lists them all with comments. Paths accept `~` and environment variables, and relative paths are relative to the config file.

Environment variables override the file for the common cases: `MEGALODON_ARCHIVE`, `MEGALODON_INBOX`, `MEGALODON_DB`, `MEGALODON_BACKEND`, `MEGALODON_MODEL`, `MEGALODON_ANTHROPIC_MODEL`, `MEGALODON_OCR_LANGUAGES`. A `.env` file next to the config is loaded automatically and never overrides variables already set.

| Setting | Default | Notes |
|---|---|---|
| `paths.archive` | `~/Documents/Archive` | Where filed documents go. Set this. |
| `paths.inbox`, `paths.originals`, `paths.db` | relative to the config | Working folders and the database. |
| `ocr.languages` | `eng` | `+`-joined Tesseract codes. Each needs its `.traineddata`. |
| `ocr.dpi` | `300` | Raise to 400 for small print. |
| `ocr.tessdata` | auto-detected | Set only if detection fails. |
| `ocr.auto_rotate` | `true` | Detect sideways or upside-down scans and OCR them upright. |
| `llm.backend` | `claude-cli` | or `anthropic`. |
| `llm.model` | `sonnet` | CLI model: `opus` gives the best summaries and ingest is one-time. |
| `llm.anthropic_model` | `claude-opus-5` | API model id. |
| `llm.min_confidence` | `0.7` | Below this a document is flagged `low-confidence` in the plan. |
| `ingest.ocr_workers` | `0` | Processes reading files at once in `--dry-run`. `0` is half the logical processors, at most 8; `1` is one at a time. |
| `ingest.classify_workers` | `3` | Classification calls at once in `--dry-run`. |
| `owner.names` | `[]` | Your own name(s). Kept out of generated file names; the next party is used. |
| `llm.on_unknown` | `unsorted` | One-step mode only: `unsorted`, `auto-create`, or `best-guess`. |
| `paths.plan` | `db/plan.json` | Where the dry run writes its plan. |

## What happens to a file

1. SHA-256 is computed. Known hashes are moved to `inbox/_duplicates/` untouched. A file whose row says `ingested` is a filing that was interrupted: it is completed, not treated as a duplicate.
2. Text is read per page. Pages with fewer than `min_chars_per_page` characters are OCR'd. A page scanned sideways or upside down is detected and OCR'd the right way up, and the filed PDF gets a rotation flag so it also displays upright. Images become single-page PDFs.
3. A copy of the raw scan is written to `originals/`. This folder is never modified afterwards.
4. One classification call, with the category list and descriptions in the prompt.
   The text is also compared with every document already in the database and in the same run. The same paper scanned twice has a different hash, so it gets past step 1; when the words and the numbers on at least half the pages match, the plan flags it `possible-duplicate` and names the other document. It is a flag for you to judge, never an automatic skip.
5. Rows are written to `documents` and `pages` while the file is still in the inbox.
6. The file is moved to `archive/<Category>/<new name>.pdf`, or to `archive/_unsorted/` if the category is new or confidence is under the threshold. The row is updated with the new path.

Never rename or move files under the archive by hand; use `categories.py` so the database stays in sync. See `DESIGN.md` for the full architecture, the data model, and the reasoning behind each decision.

## Privacy and cost

Document text is sent to Anthropic once per document for classification and never at search time. Your cloud drive syncs the filed PDFs; the database and originals stay on the local disk unless you put them elsewhere.

On the Claude Code subscription each document costs roughly 9K tokens of plan usage. With the API backend it is about 3K tokens per document, and the Batch API halves the price. A backlog of a few thousand documents runs to tens of dollars either way.

## Not included, on purpose

- **No vector search.** Query expansion plus the plain-language summaries cover most vocabulary mismatch. Track failures in `misses.md`; the design has a slot for embeddings if that list grows.
- **No text layer written into the PDFs.** OCRmyPDF can do that if you also install Ghostscript. The database holds the text.
- **No inbox watcher.** Ingest is a supervised run with a dry-run step.

## License

MIT.
