"""The weekly NAV heal stops early when mfapi.in is down, and commits nothing.

On 26 Dec 2026 mfapi.in stopped answering and the heal spent its whole 45-minute
job limit retrying fund after fund (run 51989642004). These tests pin the fix:
  * a short probe runs first; when it fails the script warns, writes
    skipped=true to $GITHUB_OUTPUT and exits 0 without touching a file;
  * if mfapi goes down mid-scan, five failed funds in a row stop the run the
    same way;
  * isolated failures do not stop the run;
  * the workflow skips every step after the heal, the commit included, when it
    reports skipped=true.
No network: urlopen and sleep are replaced.
"""
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

spec = importlib.util.spec_from_file_location("backfill_nav_gaps_outage", ROOT / "scripts" / "backfill_nav_gaps.py")
bf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bf)

TODAY = "2026-12-24"
HOLE = {"data": [{"date": "24-12-2026", "nav": "13.0"}, {"date": "23-12-2026", "nav": "12.0"},
                 {"date": "22-12-2026", "nav": "11.0"}]}


class _Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class HealOutageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="ff-heal-")
        self.addCleanup(self.tmp.cleanup)
        self.nav = Path(self.tmp.name, "nav")
        self.nav.mkdir()
        self.out = Path(self.tmp.name, "github_output")
        self.out.write_text("", encoding="utf-8")
        self.codes = [str(100000 + i) for i in range(12)]
        for code in self.codes:
            # Missing 2026-12-23: every fund has a one-day hole to heal.
            self.write(code, ["2026-12-22", "2026-12-24"], [11.0, 13.0])
        self.calls = []

    def write(self, code, d, v):
        (self.nav / f"{code}.json").write_text(json.dumps({"d": d, "v": v, "u": d[-1]}), encoding="utf-8")

    def read(self, code):
        return json.loads((self.nav / f"{code}.json").read_text(encoding="utf-8"))

    def run_main(self, urlopen):
        def recorder(req, timeout=None):
            self.calls.append((req.full_url.rsplit("/", 1)[-1], timeout))
            return urlopen(req, timeout)
        with mock.patch.object(bf, "NAV_DIR", str(self.nav)), \
                mock.patch.object(bf, "CHECK_ONLY", False), \
                mock.patch.object(bf, "ONE_CODE", None), \
                mock.patch.object(bf, "ist_today", return_value=TODAY), \
                mock.patch.object(bf.time, "sleep") as sleep, \
                mock.patch.object(bf.urllib.request, "urlopen", side_effect=recorder), \
                mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(self.out)}):
            try:
                bf.main()
                code = None
            except SystemExit as exc:
                code = exc.code
        self.slept = sum(c.args[0] for c in sleep.call_args_list)
        return code

    @staticmethod
    def down(req, timeout):
        raise TimeoutError("timed out")

    @staticmethod
    def up(req, timeout):
        return _Resp(json.dumps(HOLE).encode())

    def untouched(self):
        return all(self.read(c)["d"] == ["2026-12-22", "2026-12-24"] for c in self.codes)

    def test_probe_failure_skips_the_whole_run_quickly(self):
        self.assertEqual(self.run_main(self.down), 0)
        self.assertIn("skipped=true", self.out.read_text(encoding="utf-8"))
        self.assertTrue(self.untouched())
        # Only the probe ran: two funds, two short attempts each.
        self.assertEqual(len(self.calls), bf.PROBE_FUNDS * bf.PROBE_ATTEMPTS)
        self.assertTrue(all(t == bf.PROBE_TIMEOUT_S for _, t in self.calls))
        self.assertLessEqual(len(self.calls) * bf.PROBE_TIMEOUT_S + self.slept, 90)

    def test_probe_passes_when_any_probe_fund_answers(self):
        first = self.codes[0]

        def first_down(req, timeout):
            if req.full_url.endswith(first):
                raise TimeoutError
            return self.up(req, timeout)
        self.assertIsNone(self.run_main(first_down))
        self.assertNotIn("skipped=true", self.out.read_text(encoding="utf-8"))
        self.assertEqual(self.read(self.codes[1])["d"], ["2026-12-22", "2026-12-23", "2026-12-24"])

    def test_outage_mid_scan_stops_after_five_failures_in_a_row(self):
        state = {"n": 0}
        good = 1 + 3   # the probe stops at its first answer, then three funds heal

        def dies(req, timeout):
            state["n"] += 1
            if state["n"] > good:
                raise TimeoutError
            return self.up(req, timeout)
        self.assertEqual(self.run_main(dies), 0)
        self.assertIn("skipped=true", self.out.read_text(encoding="utf-8"))
        scanned = {c for c, t in self.calls if t == bf.TIMEOUT_S}
        self.assertEqual(len(scanned), 3 + bf.MAX_CONSECUTIVE_FAILURES)
        self.assertLess(len(scanned), len(self.codes))

    def test_isolated_failures_do_not_stop_the_run(self):
        flaky = {self.codes[i] for i in (3, 6, 9)}

        def some_fail(req, timeout):
            if req.full_url.rsplit("/", 1)[-1] in flaky:
                raise TimeoutError
            return self.up(req, timeout)
        self.assertIsNone(self.run_main(some_fail))
        self.assertNotIn("skipped=true", self.out.read_text(encoding="utf-8"))
        healed = [c for c in self.codes if "2026-12-23" in self.read(c)["d"]]
        self.assertEqual(sorted(healed), sorted(set(self.codes) - flaky))

    def test_healthy_run_writes_no_skip_flag(self):
        self.assertIsNone(self.run_main(self.up))
        self.assertEqual(self.out.read_text(encoding="utf-8"), "")
        self.assertTrue(all("2026-12-23" in self.read(c)["d"] for c in self.codes))


WORKFLOW = ROOT / ".github" / "workflows" / "heal-nav-gaps.yml"


def workflow_steps():
    """(name, block) for each step of the heal job. Plain text parsing: the CI
    runner has no PyYAML, and these steps are flat enough to split on '- name:'."""
    text = WORKFLOW.read_text(encoding="utf-8").split("\n    steps:\n", 1)[1]
    blocks = re.split(r"\n      - ", "\n" + text)
    out = []
    for block in blocks[1:]:
        m = re.search(r"^(?:uses: \S+\n\s+)?name: (.+)$", block, re.M)
        out.append((m.group(1).strip() if m else block.split("\n", 1)[0], block))
    return out


class HealWorkflowGateTests(unittest.TestCase):
    def test_every_step_after_the_heal_is_skipped_when_it_reports_skipped(self):
        steps = workflow_steps()
        names = [n for n, _ in steps]
        at = names.index("Backfill NAV gaps from mfapi")
        self.assertRegex(steps[at][1], r"\n\s+id: backfill\n")
        after = steps[at + 1:]
        self.assertGreaterEqual(len(after), 12)
        for name, block in after:
            cond = re.search(r"^\s+if: (.+)$", block, re.M)
            self.assertIsNotNone(cond, name)
            if name == "Deploy site (dispatch deploy.yml)":
                # Runs only after a push, which a skipped run never makes.
                self.assertIn("steps.commit.outputs.pushed == 'true'", cond.group(1))
                continue
            self.assertIn("steps.backfill.outputs.skipped != 'true'", cond.group(1), name)

    def test_job_limit_still_bounds_a_slow_but_live_mfapi(self):
        m = re.search(r"timeout-minutes: (\d+)", WORKFLOW.read_text(encoding="utf-8"))
        self.assertLessEqual(int(m.group(1)), 45)


if __name__ == "__main__":
    unittest.main()
