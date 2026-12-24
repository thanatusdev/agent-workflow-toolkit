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
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("human decision", out)

    def test_a_fourth_clean_recording_is_refused_and_stores_nothing(self):
        for i in range(3):
            self.commit(f"c{i}")
            self.assertEqual(self.adv("--apply", findings=[])[0], wf.OK)
        before = self.astate().read_text()
        self.commit("fourth")
        code, out = self.adv("--apply", findings=[])
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("3 rounds", out)
        self.assertEqual(self.astate().read_text(), before)

    def test_review_record_without_advisor_is_unchanged(self):
        code, out = self.record("--apply", findings=[{"file": "x", "severity": "P1",
                                                      "description": "needs a fix here soon",
                                                      "evidence": "e"}])
        self.assertNotIn("advisor", out)
        self.assertTrue(self.state_file().exists())
        self.assertFalse(self.astate().exists())


class AdvisorCmdTests(AdvisorBase):
    def run_adv(self, *extra, boundary="post-check"):
        return self.cli("advisor", "42", "claude", "--base", self.base, "--boundary", boundary,
                        *extra)

    def launches(self):
        return self.log.exists() and self.log.read_text() != ""

    def test_no_trigger_launches_nothing(self):
        code, out = self.run_adv("--owns", "src/", "--check", "check-ok")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("no risk signals; no advisor launched", out)
        self.assertFalse(self.launches())
        self.assertFalse(self.astate().exists())
        self.assertFalse((self.sd / "budget").exists())

    def test_triggered_launches_one_advisor_with_evidence_and_record_command(self):
        code, out = self.run_adv("--owns", "src/", "--check", "check-bad")
        self.assertEqual(code, wf.OK, out)
        prompt = self.prompt()
        self.assertIn("TRIGGER failing-check", out)
        self.assertIn("Risk signal failing-check", prompt)
        self.assertIn("check 1 (id ", prompt)
        self.assertNotIn("check-bad", prompt)
        self.assertIn(f"aw review-record 42 --advisor --base {self.base} --sha "
                      f"{wf.git(self.root, 'rev-parse', 'HEAD')} --findings FILE --apply", prompt)
        self.assertNotIn("## Handoff", prompt)
        self.assertNotIn("Report in a", prompt)
        self.assertIn("post nothing", prompt)
        self.assertNotIn("#42 --advisor", prompt)
        self.assertIn("edit nothing", prompt)
        self.assertNotIn("security reviewer", prompt.lower())
        self.assertFalse(self.astate().exists())  # launching writes no advisor state

    def test_sensitive_path_uses_the_security_reviewer_brief(self):
        (self.root / "src" / "auth").mkdir()
        (self.root / "src" / "auth" / "x.py").write_text("y = 1\n")
        plain = self.run_adv("--owns", "src/")
        self.assertEqual(plain[0], wf.OK, plain[1])
        self.assertIn("sensitive-path", plain[1])
        self.assertIn("security", self.prompt().lower())

    def test_opt_in_launches_without_triggers(self):
        code, out = self.run_adv("--owns", "src/", "--opt-in")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("Opted in", self.prompt())

    def test_same_commit_after_recording_does_not_launch(self):
        self.adv("--apply", findings=[])
        code, out = self.run_adv("--check", "check-bad")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("escalate to a human", out)
        self.assertFalse(self.launches())

    def test_unmatched_quote_and_env_prefix_never_echo_check_text(self):
        for cmd in ("check-bad 'SECRET_ARG", "DEMO_VAR=FAKE_VALUE check-bad", '""'):
            for argv in (("advisor", "42", "claude"), ("watchdog", "42")):
                code, out = self.cli(*argv, "--base", self.base, "--boundary", "manual",
                                     "--check", cmd)
                self.assertNotIn("SECRET_ARG", out)
                self.assertNotIn("FAKE_VALUE", out)
                self.assertNotIn("DEMO_VAR", out)
                self.assertNotIn("check-bad", out)
                if self.launches():
                    for needle in ("SECRET_ARG", "FAKE_VALUE", "DEMO_VAR", "check-bad"):
                        self.assertNotIn(needle, self.prompt())
        code, out = self.run_adv("--check", "check-bad 'SECRET_ARG")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("check 1", out)

    def test_prompt_carries_one_schema_for_both_specialists(self):
        for sensitive in (False, True):
            if self.log.exists():
                self.log.unlink()
            if sensitive:
                (self.root / "src" / "auth").mkdir()
                (self.root / "src" / "auth" / "x.py").write_text("y = 1\n")
            code, out = self.run_adv("--owns", "src/", "--opt-in")
            self.assertEqual(code, wf.OK, out)
            prompt = self.prompt()
            self.assertEqual("security" in prompt.lower(), sensitive)
            for stale in ('"verdict"', "verdict", "scenario:", "threat:", "Done when",
                          "fenced json block"):
                self.assertNotIn(stale, prompt)
            self.assertEqual(prompt.count("`failure_scenario`"), 1)
            self.assertIn('{"findings": [...]}', prompt)
        # the shape the prompt asks for is accepted by review-record
        code, out = self.adv(findings=[])
        self.assertEqual(code, wf.OK, out)

    def test_open_blocker_is_fix_and_does_not_launch(self):
        self.adv("--apply", findings=[GOOD])
        self.commit("more")
        code, out = self.run_adv("--check", "check-bad")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("resolve or reject F-001 first", out)
        self.assertFalse(self.launches())

    def test_rejected_blocker_is_disputed_and_escalates(self):
        self.adv("--apply", findings=[GOOD])
        self.adv("--apply", "--reject", "F-001=not a bug")
        self.commit("more")
        code, out = self.run_adv("--check", "check-bad")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("escalate to a human", out)
        self.assertFalse(self.launches())

    def test_round_limit_escalates(self):
        for i in range(3):
            self.commit(f"c{i}")
            self.adv("--apply", findings=[{**GOOD, "description": f"distinct problem number {i} here",
                                           "severity": "P3"}])
        self.commit("later")
        code, out = self.run_adv("--check", "check-bad")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("escalate to a human", out)
        self.assertFalse(self.launches())

    def test_pre_merge_exits_1_on_open_blockers_even_without_triggers(self):
        self.adv("--apply", findings=[GOOD])
        code, out = self.run_adv("--owns", "src/", boundary="pre-merge")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("open or disputed advisor findings F-001", out)
        self.assertFalse(self.launches())

    def test_no_argument_or_output_reaches_stdout_or_the_prompt(self):
        exe = self.bin / "check-leaky"
        exe.write_text("#!/bin/sh\necho ran-bad-output\nexit 1\n")
        exe.chmod(0o755)
        code, out = self.run_adv("--check", "check-leaky DEMO_ARG")
        self.assertEqual(code, wf.OK, out)
        for text in (out, self.prompt()):
            self.assertNotIn("DEMO_ARG", text)
            self.assertNotIn("ran-bad-output", text)

    def test_pre_merge_stops_on_a_rejected_unsettled_blocker(self):
        self.adv("--apply", findings=[GOOD])
        self.adv("--apply", "--reject", "F-001=not a bug")
        code, out = self.run_adv("--owns", "src/", boundary="pre-merge")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("F-001", out)
        self.assertFalse(self.launches())

    def test_edited_limits_are_refused(self):
        self.adv("--apply", findings=[GOOD])
        doc = json.loads(self.astate().read_text())
        doc["review"]["policy"].update(followups=3, max_rounds=4)
        self.astate().write_text(json.dumps(doc))
        self.commit("more")
        code, out = self.adv(findings=[])
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("limits other than the fixed", out)
        code, out = self.run_adv("--check", "check-bad")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertFalse(self.launches())

    def test_file_added_since_base_and_staged_for_deletion_is_known(self):
        tw.git(self.root, "rm", "-q", "src/a.py")  # tracked at HEAD, gone from the index
        code, out = self.adv(findings=[GOOD])
        self.assertNotIn("is not tracked", out)

    def test_dry_run_prints_the_command_and_records_nothing(self):
        code, out = self.run_adv("--check", "check-bad", "--dry-run")
        self.assertEqual(code, wf.OK, out)
        self.assertFalse((self.sd / "watchdog").exists())
        self.assertFalse(self.launches())

    def test_routine_commands_do_not_reference_the_advisor(self):
        src = (Path(wf.__file__)).read_text()
        for name in ("cmd_start", "cmd_review", "cmd_switch"):
            start = src.index(f"def {name}(")
            body = src[start:src.index("\ndef ", start + 1)]
            self.assertNotIn("cmd_advisor", body)
            self.assertNotIn("wfwatch", body)


class InterfaceHeaderConfigTests(AdvisorBase):
    def test_removed_def_is_seen_with_noprefix_and_odd_names(self):
        tw.git(self.root, "config", "diff.noprefix", "true")
        for name in ("two words.py", "caf\u00e9.py"):
            (self.root / name).write_text("def run(x):\n    return x\n")
            tw.git(self.root, "add", name)
        self.commit("add odd names")
        base = wf.git(self.root, "rev-parse", "HEAD")
        for name in ("two words.py", "caf\u00e9.py"):
            (self.root / name).write_text("y = 1\n")
        code, out = self.cli("watchdog", "42", "--base", base)
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("interface-change", out)
        self.assertIn("two words.py", out)
        self.assertIn("caf\u00e9.py", out)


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
