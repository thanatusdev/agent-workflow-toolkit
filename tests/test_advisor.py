"""Tests for advisor recording (`aw review-record --advisor`). Temp git repo, fake HOME and state
dir only; no AI call is made."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402
from test_review_cmds import ReviewCmdBase  # noqa: E402

wf = tw.wf

GOOD = {"file": "src/a.py", "line": 3, "severity": "P1", "category": "logic",
        "description": "the loop never terminates when the list is empty",
        "failure_scenario": "run with an empty list and the process hangs",
        "evidence": "while True: with no break on empty input"}


class AdvisorBase(ReviewCmdBase):
    def setUp(self):
        super().setUp()
        p = self.root / "src" / "a.py"
        p.parent.mkdir(parents=True)
        p.write_text("x = 1\n")
        tw.git(self.root, "add", "src/a.py")
        self.commit("add a")
        self.sd = Path(self.env["AGENT_WORKFLOW_STATE_DIR"])

    def adv(self, *extra, findings=None):
        if findings is not None:
            self.findings.write_text(json.dumps(findings))
            extra = ("--findings", str(self.findings), *extra)
        return self.cli("review-record", "42", "--advisor", "--base", self.base, *extra)

    def astate(self):
        return self.sd / "advisor" / "issue-42.json"


class StoreDirTests(unittest.TestCase):
    def test_dirname_is_validated(self):
        with self.assertRaises(wf.wfreview.ReviewError):
            wf.wfreview.Store(Path("/tmp/x"), "42", dirname="other")
        self.assertEqual(wf.wfreview.Store(Path("/tmp/x"), "42").dir.name, "reviews")
        self.assertEqual(wf.wfreview.Store(Path("/tmp/x"), "42", dirname="advisor").dir.name,
                         "advisor")


class AdvisorRecordTests(AdvisorBase):
    def test_dry_run_writes_nothing_and_apply_uses_the_advisor_store(self):
        code, out = self.adv(findings=[GOOD])
        self.assertEqual(code, wf.CHANGES, out)
        self.assertFalse(self.astate().exists())
        code, out = self.adv("--apply", findings=[GOOD])
        self.assertEqual(code, wf.CHANGES, out)
        self.assertTrue(self.astate().exists())
        self.assertFalse(self.state_file().exists())  # the reviewer state is untouched
        stored = json.loads(self.astate().read_text())["review"]
        self.assertEqual(stored["complexity"], "complex")
        self.assertEqual(stored["stagnation"], 2)
        f = stored["findings"][0]
        self.assertIn("Failure scenario: run with an empty list", f["evidence"])

    def test_review_json_is_never_read(self):
        (self.root / ".agent-workflow").mkdir()
        (self.root / ".agent-workflow" / "review.json").write_text("{not json")
        code, out = self.adv("--apply", findings=[GOOD])
        self.assertEqual(code, wf.CHANGES, out)

    def test_missing_evidence_and_unknown_file_are_rejected(self):
        bad_ev = {k: v for k, v in GOOD.items() if k != "evidence"}
        ghost = {**GOOD, "file": "nope/ghost.py"}
        code, out = self.adv("--apply", findings=[bad_ev, ghost, GOOD])
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("rejected (missing evidence)", out)
        self.assertIn("rejected (file nope/ghost.py is not tracked", out)
        stored = json.loads(self.astate().read_text())["review"]
        self.assertEqual(len(stored["findings"]), 1)

    def test_all_rejected_is_refused_and_spends_no_round(self):
        code, out = self.adv("--apply", findings=[{**GOOD, "line": None}])
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("every advisor finding was rejected", out)
        self.assertFalse(self.astate().exists())

    def test_all_rejected_with_a_resolve_is_not_refused_by_the_screen(self):
        self.adv("--apply", findings=[GOOD])
        code, out = self.adv("--apply", "--resolve", "F-001=abc",
                             findings=[{**GOOD, "line": None}])
        self.assertNotIn("every advisor finding was rejected", out)

    def test_noise_is_dropped(self):
        noise = {"file": "src/a.py", "severity": "P3", "description": "looks good to me overall"}
        code, out = self.adv("--apply", findings=[noise, GOOD])
        self.assertIn("dropped (noise)", out)

    def test_duplicate_of_a_reviewer_finding_is_dropped(self):
        rev = {k: v for k, v in GOOD.items() if k != "failure_scenario"}
        self.assertEqual(self.record("--apply", findings=[rev])[0], wf.CHANGES)
        code, out = self.adv("--apply", findings=[GOOD])
        self.assertIn("dropped (duplicate of a reviewer finding)", out)

    def test_resolve_and_reject_act_on_advisor_findings(self):
        self.adv("--apply", findings=[GOOD])
        code, out = self.adv("--apply", "--reject", "F-001=not a bug")
        self.assertIn("F-001 rejected", out)
        stored = json.loads(self.astate().read_text())["review"]["findings"][0]
        self.assertEqual(stored["status"], "rejected")
        self.assertIn("disagreement on blocking", out)

    def test_same_commit_is_not_recorded_twice(self):
        self.adv("--apply", findings=[GOOD])
        code, out = self.adv("--apply", findings=[GOOD])
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("already recorded", out)

    def test_three_rounds_then_blocked(self):
        for i in range(3):
            self.commit(f"c{i}")
            self.adv("--apply", findings=[{**GOOD, "description": f"distinct problem number {i} here"}])
        self.commit("later")
        code, out = self.adv(findings=[])
        self.assertIn("blocked", out)

    def test_review_record_without_advisor_is_unchanged(self):
        code, out = self.record("--apply", findings=[{"file": "x", "severity": "P1",
                                                      "description": "needs a fix here soon",
                                                      "evidence": "e"}])
        self.assertNotIn("advisor", out)
        self.assertTrue(self.state_file().exists())
        self.assertFalse(self.astate().exists())


class WatchBaseFallbackTests(AdvisorBase):
    def dog(self, *extra):
        return self.cli("watchdog", "42", "--json", *extra)

    def test_base_from_advisor_state_then_reviewer_state(self):
        code, out = self.dog()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertEqual(self.record("--apply", findings=[])[0], wf.OK)  # reviewer base
        code, out = self.dog()
        self.assertEqual(code, wf.OK, out)
        # the advisor's stored base wins when both exist
        self.adv("--apply", findings=[GOOD])
        doc = json.loads(self.astate().read_text())
        doc["base"] = wf.git(self.root, "rev-parse", "HEAD")
        self.astate().write_text(json.dumps(doc))
        code, out = self.dog()
        self.assertEqual(json.loads(out)["base"], doc["base"])


if __name__ == "__main__":
    unittest.main()
