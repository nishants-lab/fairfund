"""A no_disclosure stub only calls a fund new while it is new.

Until 2026-12-26 every young fund (under three years of history) without holdings
got "This fund is new", and the note was written once and never revisited. So
Mahindra Manulife Banking & Financial Services, launched July 2025, still said
it was new seventeen months later, and eleven liquid and money market funds kept
the new-fund note after they were flagged as debt funds.
No network, no production files: every write goes to a scratch directory.
"""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("prune_pending_note", ROOT / "scripts" / "prune_pending.py")
prune = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prune)

TODAY = "2026-12-26"
MAHINDRA = {"code": 153674, "isYoung": True, "isDebt": False, "inceptionDate": "2025-07-21",
            "category": "Sectoral/Thematic", "categoryDisplay": "Sectoral/Thematic", "categorySize": 40}


class StubNoteTextTests(unittest.TestCase):
    def note(self, **f):
        return prune.stub_note(f, TODAY)

    def test_a_fund_launched_this_month_is_new(self):
        self.assertEqual(self.note(isYoung=True, inceptionDate="2026-12-15"), prune.NEW_FUND_NOTE)

    def test_a_fund_launched_last_year_is_not_called_new(self):
        note = self.note(**MAHINDRA)
        self.assertEqual(note, prune.NO_HOLDINGS_NOTE)
        self.assertNotIn("new", note.lower())

    def test_six_month_boundary(self):
        self.assertEqual(self.note(isYoung=True, inceptionDate="2026-06-27"), prune.NEW_FUND_NOTE)    # 182 days
        self.assertEqual(self.note(isYoung=True, inceptionDate="2026-06-26"), prune.NO_HOLDINGS_NOTE)  # 183 days

    def test_debt_fund_gets_the_debt_note_at_any_age(self):
        self.assertEqual(self.note(isYoung=True, isDebt=True, inceptionDate="2026-12-20"), prune.DEBT_NOTE)
        self.assertEqual(self.note(isDebt=True, inceptionDate="2015-01-01"), prune.DEBT_NOTE)

    def test_unknown_launch_date_keeps_the_new_fund_note(self):
        self.assertEqual(self.note(isYoung=True), prune.NEW_FUND_NOTE)
        self.assertEqual(self.note(isYoung=True, inceptionDate="not a date"), prune.NEW_FUND_NOTE)

    def test_notes_follow_the_copy_rules(self):
        for note in prune.STUB_NOTES:
            self.assertNotIn("\u2014", note)


class StubFileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ff-note-")
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        for p in (patch.object(prune, "FUND_DATA_DIR", str(self.dir)),
                  patch.object(prune, "ist_today", return_value=TODAY)):
            p.start()
            self.addCleanup(p.stop)

    def write(self, code, data):
        (self.dir / f"{code}.json").write_text(json.dumps(data), encoding="utf-8")

    def read(self, code):
        return json.loads((self.dir / f"{code}.json").read_text(encoding="utf-8"))

    def stub(self, note, coverage="no_disclosure"):
        return {"holdingsMeta": {"coverage": coverage, "portfolioDate": None, "note": note,
                                 "underlying": None, "count": 0},
                "analytics": {"alpha": {"n": 12}}, "management": {"managers": ["M"]}}

    def test_new_stub_for_an_older_fund_is_not_called_new(self):
        prune.write_young_stub(MAHINDRA)
        self.assertEqual(self.read(153674)["holdingsMeta"]["note"], prune.NO_HOLDINGS_NOTE)

    def test_stale_new_fund_note_is_rewritten_and_nothing_else_changes(self):
        before = self.stub(prune.NEW_FUND_NOTE)
        self.write(153674, before)
        self.assertTrue(prune.refresh_stub_note(MAHINDRA))
        after = self.read(153674)
        self.assertEqual(after["holdingsMeta"]["note"], prune.NO_HOLDINGS_NOTE)
        after["holdingsMeta"]["note"] = prune.NEW_FUND_NOTE
        self.assertEqual(after, before)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["153674.json"])

    def test_debt_fund_with_the_new_fund_note_gets_the_debt_note(self):
        self.write(153035, self.stub(prune.NEW_FUND_NOTE))
        self.assertTrue(prune.refresh_stub_note({"code": 153035, "isYoung": True, "isDebt": True,
                                                 "inceptionDate": "2024-11-20"}))
        self.assertEqual(self.read(153035)["holdingsMeta"]["note"], prune.DEBT_NOTE)

    def test_current_note_is_left_alone(self):
        self.write(154911, self.stub(prune.NEW_FUND_NOTE))
        raw = (self.dir / "154911.json").read_bytes()
        self.assertFalse(prune.refresh_stub_note({"code": 154911, "isYoung": True,
                                                  "inceptionDate": "2026-12-23"}))
        self.assertEqual((self.dir / "154911.json").read_bytes(), raw)

    def test_notes_from_other_writers_and_real_holdings_are_untouched(self):
        self.write(1, self.stub("No holdings disclosed"))
        self.write(2, self.stub(prune.NEW_FUND_NOTE, coverage="stock_level"))
        for code in (1, 2):
            raw = (self.dir / f"{code}.json").read_bytes()
            self.assertFalse(prune.refresh_stub_note(dict(MAHINDRA, code=code)))
            self.assertEqual((self.dir / f"{code}.json").read_bytes(), raw)

    def test_missing_detail_file_is_not_created(self):
        self.assertFalse(prune.refresh_stub_note(MAHINDRA))
        self.assertEqual(list(self.dir.iterdir()), [])

    def test_finalize_refreshes_no_disclosure_stubs(self):
        src = (ROOT / "scripts" / "prune_pending.py").read_text(encoding="utf-8")
        self.assertRegex(src, r'cov == "no_disclosure" and refresh_stub_note\(f\)')


if __name__ == "__main__":
    unittest.main()
