"""Regression tests. Standard library only; no OCR and no model calls (both are stubbed).

    python -m unittest discover -s tests
"""
from __future__ import annotations

import io
import json
import random
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db          # noqa: E402
import dupes       # noqa: E402
import fix         # noqa: E402
import ingest      # noqa: E402
import ocr         # noqa: E402
import search      # noqa: E402
from common import Category  # noqa: E402

STATEMENT = """Northern Power and Light  Customer service 0800 555 0199
Electricity statement for account 4471-2290-18  Service address 12 Harbour Lane, Portsmouth PO1 3AX
Statement date {date}   Billing period {period}
Previous balance {prev}   Payment received thank you {paid}
Meter reading previous {m1} current {m2} usage {kwh} kWh at 0.2843 per kWh
Standing charge 30 days at 0.6012   Energy charge {energy}   VAT at 5 percent {vat}
Total amount due {total}  Please pay by {due}  Direct debit will be collected automatically
If you are struggling to pay your bill please contact us so we can discuss the options available
Reference {ref}"""
JAN = STATEMENT.format(date="14/01/2026", period="15/12/2025 to 14/01/2026", prev="88.40", paid="88.40",
                       m1="20417", m2="20801", kwh="384", energy="109.17", vat="6.36", total="133.57",
                       due="28/01/2026", ref="INV-90031877")
FEB = STATEMENT.format(date="14/02/2026", period="15/01/2026 to 14/02/2026", prev="133.57", paid="133.57",
                       m1="20801", m2="21236", kwh="435", energy="123.67", vat="7.09", total="148.80",
                       due="28/02/2026", ref="INV-90118452")
LETTER = """Dear tenant, we write to confirm that the annual inspection of the boiler and the smoke alarms
in your flat will take place next month. An engineer from our approved contractor will call between nine
and five. Please make sure that somebody over eighteen is at home, that pets are kept in another room and
that the cupboard holding the boiler is clear. If the date is not convenient, telephone the office and we
will arrange another visit. Yours faithfully, the lettings team"""
CONTRACT_1 = """Vehicle purchase agreement number 77120 dated 03/09/2026 between Castle Motors Limited
and the buyer for one used estate car registration KX19 ZPT chassis 1G1FB1RS5K0123456 mileage 41250
Price agreed 18950.00 deposit paid 2000.00 balance due on collection 16950.00 warranty twelve months
The seller confirms the vehicle is free of finance and has not been recorded as an insurance write off"""
CONTRACT_2 = """Terms continued. The buyer has inspected the vehicle and accepts its condition. Title
passes on payment in full. Collection by 17/09/2026 after which storage is charged at 15.00 per day.
Signed for Castle Motors Limited sales manager and signed by the buyer on the date shown above
Service history stamps 9 of 9 present two keys supplied MOT valid until 21/06/2027 certificate 880412377"""


def noisy(text: str, rate: float = 0.04, seed: int = 7) -> str:
    """A second scan of the same page: some characters misread, a few words dropped."""
    rng = random.Random(seed)
    out = []
    for word in text.split(" "):
        r = rng.random()
        if r < rate / 2:
            continue
        if r < rate * 2 and len(word) > 3:
            i = rng.randrange(len(word))
            word = word[:i] + rng.choice("lI1|0Oo.rn") + word[i + 1:]
        out.append(word)
    return " ".join(out)


def pages(*texts: str) -> list[dict]:
    return [{"page_no": i, "text": t, "ocr": True, "rotation": 0} for i, t in enumerate(texts, 1)]


def quiet(fn, *args, **kwargs):
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(out):
        result = fn(*args, **kwargs)
    return result, out.getvalue()


# ---------------------------------------------------------------- dupes

class Dupes(unittest.TestCase):
    def match(self, a, b):
        return dupes.compare(dupes.fingerprints(p["text"] for p in a), dupes.fingerprints(p["text"] for p in b))

    def test_noisy_rescan_matches(self):
        self.assertIsNotNone(self.match(pages(noisy(JAN)), pages(JAN)))
        self.assertIsNotNone(self.match(pages(noisy(LETTER, 0.02)), pages(LETTER)))

    def test_same_template_other_numbers_does_not_match(self):
        self.assertIsNone(self.match(pages(JAN), pages(FEB)))

    def test_unrelated_and_empty_do_not_match(self):
        self.assertIsNone(self.match(pages(JAN), pages(LETTER)))
        self.assertIsNone(self.match(pages("  "), pages(JAN)))

    def test_single_page_contained_in_longer_scan(self):
        index = dupes.Index()
        index.add("both.pdf", pages(CONTRACT_1, CONTRACT_2))
        index.add("first.pdf", pages(noisy(CONTRACT_1, 0.02)))
        short = index.matches(pages(noisy(CONTRACT_1, 0.02)), exclude="first.pdf")
        self.assertEqual([m["ref"] for m in short], ["both.pdf"])
        self.assertTrue(short[0]["contained"])
        long = index.matches(pages(CONTRACT_1, CONTRACT_2), exclude="both.pdf")
        self.assertEqual([m["ref"] for m in long], ["first.pdf"])
        self.assertFalse(long[0]["contained"])

    def test_pages_are_paired_one_to_one(self):
        # six copies of one page against a document that has that page twice: two pairs, not six
        other = [LETTER.replace("boiler", f"appliance{k}").replace("tenant", f"resident{k} " * 30) for k in range(4)]
        result = self.match(pages(*[JAN] * 6), pages(JAN, JAN, *other))
        self.assertIsNone(result)           # 2 of 6 is under half
        result = self.match(pages(*[JAN] * 3), pages(JAN, JAN, *other))
        self.assertEqual(result["pages_matched"], 2)


# ---------------------------------------------------------------- search

class Search(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.con = db.connect(self.dir / "t.sqlite")
        self.n = 0

    def tearDown(self):
        self.con.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def add(self, category: str, date: str | None, texts: list[str]) -> int:
        self.n += 1
        cur = self.con.execute(
            "INSERT INTO documents (sha256, original_name, original_path, current_path, filename, category, "
            "doc_date, title, summary, keywords, parties, status, ingested_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,'filed','t')",
            (f"h{self.n}", "o.pdf", "o", "c", f"doc{self.n}.pdf", category, date, "t", "s", "k", "[]"))
        self.con.executemany("INSERT INTO pages (document_id, page_no, text) VALUES (?,?,?)",
                             [(cur.lastrowid, i, t) for i, t in enumerate(texts, 1)])
        self.con.commit()
        return cur.lastrowid

    def ids(self, **kw):
        args = {"category": None, "since": None, "until": None}
        args.update(kw)
        return {r["id"] for r in search.search(self.con, ["brake"], 50, **args)}

    def test_category_filter_applies_before_the_cutoff(self):
        self.add("Home", "2024-01-01", ["brake brake brake brake"] * 70)
        wanted = self.add("Vehicle", "2024-01-01", ["one mention of a brake in a long page " + "filler " * 200])
        self.assertEqual(self.ids(category="Vehicle"), {wanted})
        self.assertEqual(self.ids(category="vehicle"), {wanted})

    def test_long_document_does_not_fill_the_list(self):
        big = self.add("Vehicle", "2024-01-01", ["brake brake brake brake"] * 70)
        small = [self.add("Vehicle", "2024-01-01", ["brake once " + "filler " * 200]) for _ in range(5)]
        self.assertEqual(self.ids(), {big, *small})

    def test_partial_dates_overlap_the_range(self):
        year = self.add("Vehicle", "2024", ["brake"])
        month = self.add("Vehicle", "2024-03", ["brake"])
        day = self.add("Vehicle", "2024-03-20", ["brake"])
        self.add("Vehicle", None, ["brake"])
        self.assertEqual(self.ids(since="2024-06-01"), {year})
        self.assertEqual(self.ids(since="2024-03-01"), {year, month, day})
        self.assertEqual(self.ids(since="2025-01-01"), set())
        self.assertEqual(self.ids(until="2024-03-15"), {year, month})
        self.assertEqual(self.ids(until="2024-03"), {year, month, day})
        self.assertEqual(self.ids(until="2023"), set())
        self.assertEqual(self.ids(since="2024", until="2024"), {year, month, day})


    def test_related_separates_one_occasion_from_lasting_links(self):
        invoice = self.add("Vehicle", "2019-05-02", ["Invoice # 853423 customer 3935091 VIN 1G1FB1RS5K0123456 call (408) 983-5230"])
        receipt = self.add("Vehicle", "2019-05-02", ["Card payment Invoice No.: 853423 amount 86.42 call (408) 983-5230"])
        later = self.add("Vehicle", "2020-01-31", ["Invoice # 882012 customer 3935091 VIN 1G1FB1RS5K0123456 call (408) 983-5230"])
        other = self.add("Home", "2019-05-02", ["Water bill account 55120077 call (408) 983-5230"])
        for _ in range(8):
            self.add("Medical", "2021-01-01", ["nothing in common here"])
        found = {r["id"]: r for r in search.related(self.con, invoice)}
        self.assertEqual(set(found), {receipt, later})                 # the phone number links nothing
        self.assertTrue(found[receipt]["same_occasion"])
        self.assertFalse(found[later]["same_occasion"])
        self.assertEqual([r["id"] for r in search.related(self.con, invoice)], [receipt, later])
        self.assertEqual({s["value"] for s in found[later]["shared"]}, {"3935091", "1G1FB1RS5K0123456"})
        self.assertEqual(search.related(self.con, other), [])
        self.assertIsNone(search.related(self.con, 9999))

    def test_identifiers(self):
        ids = search.identifiers("Invoice #: 853423 dated 05/02/2019 phone (408) 983-5230 or 983-5220 "
                                 "acct 4471-2290-18 VIN 5N1DL1ES2RC344946 total 133.57")
        self.assertEqual(ids, {"853423", "4471229018", "5N1DL1ES2RC344946"})


# ---------------------------------------------------------------- ingest

DOCS = {
    "a_jan.pdf": pages(JAN),
    "b_jan_again.pdf": pages(noisy(JAN)),
    "c_feb.pdf": pages(FEB),
    "d_contract_page1.pdf": pages(noisy(CONTRACT_1, 0.02)),
    "e_contract.pdf": pages(CONTRACT_1, CONTRACT_2),
    "f_blank.pdf": pages(""),
    "g_letter.pdf": pages(LETTER),
}
META = {
    "a_jan.pdf": ("2026-01-14", "statement", "electricity statement", ["Jo Owner", "Northern Power"]),
    "b_jan_again.pdf": ("2026-01-14", "statement", "electricity statement", ["Jo Owner", "Northern Power"]),
    "c_feb.pdf": ("2026-02-14", "statement", "electricity statement", ["Northern Power", "Jo Owner"]),
    "d_contract_page1.pdf": ("2026-09-03", "contract", "vehicle purchase agreement", ["Castle Motors"]),
    "e_contract.pdf": ("2026-09-03", "contract", "vehicle purchase agreement", ["Castle Motors"]),
    "g_letter.pdf": ("2026", "letter", "boiler inspection", ["Lettings Team"]),
}


class Ingest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        for sub in ("inbox", "originals", "archive", "db"):
            (self.dir / sub).mkdir()
        (self.dir / "categories.md").write_text("- Home: house\n- Vehicle: cars\n", encoding="utf-8")
        self.cfg = {"paths": {"inbox": str(self.dir / "inbox"), "originals": str(self.dir / "originals"),
                              "archive": str(self.dir / "archive"), "unsorted": "_unsorted",
                              "db": str(self.dir / "db" / "t.sqlite"), "categories": str(self.dir / "categories.md")},
                    "ocr": {}, "llm": {"min_confidence": 0.7, "on_unknown": "unsorted"},
                    "owner": {"names": ["Jo Owner"]},
                    # the stubs live in this process: one reader, but several classification threads
                    "ingest": {"ocr_workers": 1, "classify_workers": 3}}
        self.con = db.connect(self.cfg["paths"]["db"])
        self.cats = [Category("Home", "house"), Category("Vehicle", "cars")]
        self.plan = self.dir / "db" / "plan.json"
        self.read, self.classified = [], []
        for name in DOCS:
            (self.dir / "inbox" / name).write_bytes(name.encode())

        def read_text(path, cfg):
            self.read.append(path.name)
            blank = not DOCS[path.name][0]["text"]
            return {"action": "blank" if blank else "file", "is_image": False, "seconds": {"text": 0.1},
                    "pages": DOCS[path.name], "classification": None, "flags": [], "decision": {"skip": False}}

        def classify(text, name, categories, llm_cfg):
            self.classified.append(name)
            date, kind, title, parties = META[name]
            return {"doc_date": date, "doc_type": kind, "title": title, "parties": parties, "summary": "s",
                    "keywords": ["k"], "language": "en", "category": "Vehicle" if kind == "contract" else "Home",
                    "category_is_new": False, "new_category_description": "", "confidence": 0.9}

        patches = [mock.patch.object(ingest, "read_text", read_text),
                   mock.patch.object(ingest.llm, "classify", classify)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.con.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def files(self):
        return sorted((self.dir / "inbox").glob("*.pdf"))

    def dry_run(self, **kw):
        return quiet(ingest.mode_dry_run, self.files(), self.cfg, self.con, self.cats, self.plan, **kw)

    def apply(self):
        return quiet(ingest.mode_apply_plan, self.plan, self.cfg, self.con, list(self.cats))

    def items(self):
        return {Path(it["file"]).name: it for it in json.loads(self.plan.read_text(encoding="utf-8"))["items"]}

    def edit(self, name, **decision):
        plan = json.loads(self.plan.read_text(encoding="utf-8"))
        for it in plan["items"]:
            if Path(it["file"]).name == name:
                it["decision"].update(decision)
        self.plan.write_text(json.dumps(plan), encoding="utf-8")

    def rows(self):
        return {r["original_name"]: r for r in self.con.execute("SELECT * FROM documents")}

    # -- file names

    def test_owner_is_not_the_party_in_the_file_name(self):
        meta = {"doc_date": "2026-01-14", "doc_type": "statement", "title": "electricity statement",
                "parties": ["Jo Owner", "Northern Power"]}
        self.assertEqual(ingest.build_filename(meta, ["Jo Owner"]), "2026-01-14_statement_northern-power_electricity.pdf")
        self.assertEqual(ingest.build_filename(meta), "2026-01-14_statement_jo-owner_electricity.pdf")
        meta["parties"] = ["jo  owner"]
        self.assertEqual(ingest.build_filename(meta, ["Jo Owner"]), "2026-01-14_statement_electricity.pdf")

    # -- dry run

    def test_dry_run_defers_complete_rescans_and_blank_sheets(self):
        code, out = self.dry_run()
        self.assertEqual(code, 0, out)
        items = self.items()
        self.assertEqual(items["b_jan_again.pdf"]["decision"], {"skip": "duplicate", "duplicate_of": "a_jan.pdf"})
        self.assertEqual(items["d_contract_page1.pdf"]["decision"]["duplicate_of"], "e_contract.pdf")
        self.assertEqual(items["f_blank.pdf"]["action"], "blank")
        # the longer contract overlaps the single page but is not contained in it: flagged, still classified
        self.assertIn(dupes.FLAG, items["e_contract.pdf"]["flags"])
        self.assertEqual(sorted(self.classified), ["a_jan.pdf", "c_feb.pdf", "e_contract.pdf", "g_letter.pdf"])
        self.assertEqual(items["a_jan.pdf"]["decision"]["filename"], "2026-01-14_statement_northern-power_electricity.pdf")
        self.assertEqual(sorted(p.name for p in self.files()), sorted(DOCS))     # nothing moved

    def test_second_dry_run_reuses_the_plan_and_keeps_decisions(self):
        self.dry_run()
        self.edit("g_letter.pdf", category="Vehicle", title="annual boiler check")
        self.edit("b_jan_again.pdf", skip=False)          # the reviewer wants this one kept after all
        self.read.clear(), self.classified.clear()
        code, out = self.dry_run()
        self.assertEqual(code, 0, out)
        self.assertEqual(self.read, [])                    # nothing OCR'd twice
        self.assertEqual(self.classified, ["b_jan_again.pdf"])
        items = self.items()
        self.assertEqual(items["g_letter.pdf"]["decision"]["title"], "annual boiler check")
        self.assertEqual(items["g_letter.pdf"]["decision"]["category"], "Vehicle")
        self.assertFalse(items["b_jan_again.pdf"]["decision"]["skip"])
        self.assertEqual(items["d_contract_page1.pdf"]["decision"]["skip"], "duplicate")
        # same date, type, party and title as the first scan: the reviewer is told
        self.assertIn(ingest.FLAG_SAME_NAME, items["a_jan.pdf"]["flags"])
        self.assertIn(ingest.FLAG_SAME_NAME, items["b_jan_again.pdf"]["flags"])

    def test_fresh_and_classify_all(self):
        self.dry_run()
        self.read.clear(), self.classified.clear()
        self.dry_run(fresh=True, classify_all=True)
        self.assertEqual(len(self.read), len(DOCS))
        self.assertEqual(len(self.classified), len(DOCS) - 1)      # all but the blank sheet
        self.assertFalse(self.items()["b_jan_again.pdf"]["decision"]["skip"])

    # -- apply

    def test_apply_files_quarantines_rescans_and_stores_edited_metadata(self):
        self.dry_run()
        self.edit("g_letter.pdf", doc_date="2026-03-02", title="annual boiler check", parties=["Harbour Lettings"])
        self.edit("c_feb.pdf", filename="my-own-name.pdf", doc_date="2026-02-15")
        code, out = self.apply()
        self.assertEqual(code, 0, out)
        rows = self.rows()
        self.assertEqual(sorted(rows), ["a_jan.pdf", "c_feb.pdf", "e_contract.pdf", "g_letter.pdf"])
        letter = rows["g_letter.pdf"]
        self.assertEqual((letter["doc_date"], letter["title"], json.loads(letter["parties"])),
                         ("2026-03-02", "annual boiler check", ["Harbour Lettings"]))
        self.assertEqual(letter["filename"], "2026-03-02_letter_harbour-lettings_annual-boiler-check.pdf")
        self.assertEqual((rows["c_feb.pdf"]["filename"], rows["c_feb.pdf"]["doc_date"]), ("my-own-name.pdf", "2026-02-15"))
        for r in rows.values():
            self.assertEqual(r["status"], "filed")
            self.assertTrue(Path(r["current_path"]).is_file())
            self.assertTrue(Path(r["original_path"]).is_file())
        self.assertEqual(sorted(p.name for p in (self.dir / "inbox" / "_duplicates").iterdir()),
                         ["b_jan_again.pdf", "d_contract_page1.pdf"])
        self.assertEqual([p.name for p in self.files()], ["f_blank.pdf"])       # the blank sheet is left alone
        self.assertFalse(self.plan.exists())

    def test_rescan_stays_in_the_inbox_when_its_kept_copy_is_not_filed(self):
        self.dry_run()
        self.edit("a_jan.pdf", skip=True)
        code, out = self.apply()
        self.assertEqual(code, 1, out)
        self.assertIn("b_jan_again.pdf", [p.name for p in self.files()])
        self.assertIn("not in the archive", out)

    def test_changed_file_is_not_moved_on_an_old_plan(self):
        self.dry_run()
        self.apply()
        (self.dir / "inbox" / "a_jan.pdf").write_bytes(b"a_jan.pdf")        # the same bytes as the filed scan
        self.dry_run()
        self.assertEqual(self.items()["a_jan.pdf"]["action"], "duplicate")
        (self.dir / "inbox" / "a_jan.pdf").write_bytes(b"something else now")
        code, out = self.apply()
        self.assertEqual(code, 1, out)
        self.assertTrue((self.dir / "inbox" / "a_jan.pdf").exists())

    def test_interrupted_filing_is_completed_on_retry(self):
        self.dry_run()
        real_move, calls = shutil.move, []

        def failing_move(src, dst):
            calls.append(src)
            if Path(src).name == "a_jan.pdf" and len([c for c in calls if Path(c).name == "a_jan.pdf"]) == 1:
                raise OSError("file is locked")
            return real_move(src, dst)

        with mock.patch.object(ingest.shutil, "move", failing_move):
            code, out = self.apply()
        self.assertEqual(code, 1, out)
        self.assertEqual(self.rows()["a_jan.pdf"]["status"], "ingested")
        self.assertTrue((self.dir / "inbox" / "a_jan.pdf").exists())            # not quarantined
        self.assertTrue(self.plan.exists())

        code, out = self.dry_run()                                              # it is not a duplicate of itself
        self.assertEqual(self.items()["a_jan.pdf"]["action"], "file")
        code, out = self.apply()
        self.assertEqual(code, 0, out)
        self.assertIn("[resume]", out)
        row = self.rows()["a_jan.pdf"]
        self.assertEqual(row["status"], "filed")
        self.assertTrue(Path(row["current_path"]).is_file())
        self.assertEqual(self.con.execute("SELECT count(*) FROM documents WHERE original_name='a_jan.pdf'").fetchone()[0], 1)
        self.assertEqual(len(list((self.dir / "originals").glob("a_jan*"))), 1)
        self.assertEqual(self.con.execute("SELECT count(*) FROM pages WHERE document_id=?", (row["id"],)).fetchone()[0], 1)
        self.assertIn("b_jan_again.pdf", [p.name for p in (self.dir / "inbox" / "_duplicates").iterdir()])

    # -- fix.py

    def test_fix_meta_follows_generated_names_and_keeps_chosen_ones(self):
        self.dry_run()
        self.edit("c_feb.pdf", filename="my-own-name.pdf")
        self.apply()
        rows = self.rows()

        def meta(doc_id, **kw):
            args = {"id": doc_id, "date": None, "title": None, "type": None, "parties": None, "filename": None}
            args.update(kw)
            return quiet(fix.cmd_meta, self.con, self.cfg, mock.Mock(**args))

        meta(rows["a_jan.pdf"]["id"], date="2026-01-15")
        meta(rows["c_feb.pdf"]["id"], date="2026-02-20", parties="Jo Owner; Northern Power Ltd")
        rows = self.rows()
        self.assertEqual(rows["a_jan.pdf"]["filename"], "2026-01-15_statement_northern-power_electricity.pdf")
        self.assertEqual(rows["c_feb.pdf"]["filename"], "my-own-name.pdf")
        self.assertEqual(json.loads(rows["c_feb.pdf"]["parties"]), ["Jo Owner", "Northern Power Ltd"])
        for r in rows.values():
            self.assertTrue(Path(r["current_path"]).is_file())
            self.assertEqual(Path(r["current_path"]).name, r["filename"])


# ---------------------------------------------------------------- ocr

class Ocr(unittest.TestCase):
    def test_readability_prefers_the_right_way_up(self):
        upright = "Multi-Point Inspection Tire And Brake Inspection Lights Operate Battery Test Fluid Level"
        flipped = "UOIjeN0}ny ‘abieud jeuoiippe ue JO} ajqeyieae Si UONOSdSUI/OHSOUbeIp ajDIYSA B}JB|GWOd"
        self.assertGreater(ocr.readability(upright)[0], 0.9)
        self.assertLess(ocr.readability(flipped)[0], ocr.TURN_MIN_CLEAN)
        self.assertGreater(ocr.readability(upright)[1], ocr.readability(flipped)[1] * ocr.UPRIGHT_BIAS)
        self.assertEqual(ocr.readability(""), (0.0, 0.0))

    def test_blank_sheet(self):
        import fitz
        doc = fitz.open()
        doc.new_page()
        self.assertTrue(ocr.is_blank(doc))
        doc[0].insert_text((72, 100), "A short handwritten-size note", fontsize=14)
        self.assertFalse(ocr.is_blank(doc))


if __name__ == "__main__":
    unittest.main()
