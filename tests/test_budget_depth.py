"""Hard max_depth: the session index, the depth of a launch and its refusal (issue #60, T2).
Temp dirs and a fake HOME only."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402

wf = tw.wf
B = wf.wfbudget


def workflow_scope(path: str) -> str:  # the scope name `workflow run` gives a file
    return "wf-" + re.sub(r"\W", "_", Path(path).stem)[:30] + "-" + hashlib.sha256(
        str(Path(path).expanduser().resolve()).encode()).hexdigest()[:8]


class PureTests(unittest.TestCase):
    def test_defaults_per_profile(self):
        self.assertEqual([B.PROFILES[p]["max_depth"] for p in ("eco", "balanced", "deep")],
                         [3, 4, 5])
        self.assertIn("max_depth", B.LIMIT_KEYS)
        self.assertEqual(B.merge_limits({"eco": {"max_depth": 2}})["eco"]["max_depth"], 2)
        for bad in (0, True, 1.5):
            with self.assertRaises(B.BudgetError):
                B.merge_limits({"eco": {"max_depth": bad}})

    def test_check_launch_depth(self):
        eff = B.effective(B.PROFILES["eco"], "normal")
        B.check_launch(eff, "normal", {}, "implementer", 0.0, depth=3)
        B.check_launch(eff, "normal", {}, "implementer", 0.0)  # None skips the check
        with self.assertRaises(B.BudgetError) as cm:
            B.check_launch(eff, "normal", {}, "implementer", 0.0, depth=4)
        self.assertEqual(str(cm.exception), "max_depth 3 reached (this launch would be depth 4)")
        with self.assertRaises(B.BudgetError) as cm:  # a lower bound refuses too
            B.check_launch(eff, "normal", {}, "implementer", 0.0, depth=4, depth_estimated=True)
        self.assertIn("(this launch would be depth 4 (estimated))", str(cm.exception))
        old = {k: v for k, v in eff.items() if k != "max_depth"}  # limits recorded before it
        B.check_launch(old, "normal", {}, "implementer", 0.0, depth=99)

    def test_record_stores_depth(self):
        led = B.record({}, "eco", "implementer", "codex", 1.0, "t", depth=2)
        self.assertEqual(led["launches"][0]["depth"], 2)
        self.assertNotIn("depth", B.record({}, "eco", "implementer", "codex", 1.0, "t")["launches"][0])

    def test_launcher_depth(self):
        now = 1_000_000.0
        doc = {"version": 1, "sessions": {"s-1": {"depth": 3, "at": now - 10},
                                          "old": {"depth": 3, "at": now - B.SESSION_TTL - 1}}}
        self.assertEqual(B.launcher_depth([None, None], False, doc, now), (0, "enforced"))
        self.assertEqual(B.launcher_depth(["s-1", None], True, doc, now), (3, "enforced"))
        self.assertEqual(B.launcher_depth([None, "s-1"], True, doc, now), (3, "enforced"))
        self.assertEqual(B.launcher_depth(["unknown", None], True, doc, now), (1, "estimated"))
        self.assertEqual(B.launcher_depth(["old", None], True, doc, now), (1, "estimated"))
        self.assertEqual(B.launcher_depth(["x" * 257], True, {"sessions": {"x" * 257: {
            "depth": 3, "at": now}}}, now), (1, "estimated"))

    def test_add_session_prunes(self):
        now = 1_000_000.0
        doc = {"sessions": {"old": {"depth": 1, "at": now - B.SESSION_TTL - 1}}}
        new = B.add_session(doc, "s-2", 2, now)
        self.assertEqual(new, {"version": 1, "sessions": {"s-2": {"depth": 2, "at": now}}})
        self.assertEqual(B.add_session(new, "bad\nid", 2, now), new)  # not printable: ignored
        big = {"sessions": {f"s{i}": {"depth": 1, "at": now - 1000 + i}
                            for i in range(B.SESSION_MAX)}}
        out = B.add_session(big, "new", 1, now)["sessions"]
        self.assertEqual(len(out), B.SESSION_MAX)
        self.assertIn("new", out)
        self.assertNotIn("s0", out)  # the oldest goes

    def test_check_sessions(self):
        B.check_sessions({})
        B.check_sessions({"version": 1, "sessions": {"a": {"depth": 1, "at": 1.0}}})
        for bad in ({"sessions": []}, {"sessions": {"a": 1}},
                    {"sessions": {"a": {"depth": True, "at": 1}}},
                    {"sessions": {"a": {"depth": -1, "at": 1}}},
                    {"sessions": {"a": {"depth": 1}}},
                    {"sessions": {"": {"depth": 1, "at": 1}}}):
            with self.assertRaises(B.BudgetError, msg=bad):
                B.check_sessions(bad)

    def test_describe_depth_line(self):
        eff = B.effective(B.PROFILES["eco"], "normal")
        out = B.describe("eco", eff, "normal", depth=(2, "enforced"))
        self.assertIn("  max_depth: 3 (enforced)", out)
        self.assertIn("  depth: this launch 2 (enforced)", out)
        est = B.describe("eco", eff, "normal", depth=(2, "estimated"))
        self.assertTrue(any(l.startswith("  depth: this launch 2 (estimated: ") for l in est))
        self.assertFalse(any(l.startswith("  depth:") for l in B.describe("eco", eff, "normal")))


class DepthCliTests(tw.Base):
    def setUp(self):
        super().setUp()
        self.log = self.tmp / "orca.log"
        exe = self.bin / "orca"  # logs each launch; a launch reply with a session id for --json
        exe.write_text(f'#!/bin/sh\n[ "$2" = installed ] && exit 1\n{tw.SHOW_OK}\n'
                       f'echo LAUNCH >> "{self.log}"; case "$*" in *--json*) echo JSON >> "{self.log}.json";; esac\n'
                       'case "$*" in *--json*) echo \'{"ok": true, "result": {"outcome": '
                       '{"kind": "structured", "sessionId": "s-child"}}}\';; esac\n')
        exe.chmod(0o755)
        self.env["AGENT_WORKFLOW_STATE_DIR"] = str(self.tmp / "state")
        for v in ("AW_PROFILE", "ORCA_TERMINAL_HANDLE", "ORCA_AGENT_SESSION_ID"):
            self.env.pop(v, None)
        self.repo = self.tmp / "proj"
        self.repo.mkdir()
        tw.git(self.repo, "init", "-q", "-b", "main")
        tw.git(self.repo, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
               "commit", "-q", "--allow-empty", "-m", "init")
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)
        self.state = Path(self.env["AGENT_WORKFLOW_STATE_DIR"]) / "budget"

    launches = tw.BudgetCommandTests.launches

    def switch(self, task="22", *extra):
        self.handed_off(task)
        return self.cli("switch", task, "codex", *extra)

    def index(self, **sessions):
        self.state.mkdir(parents=True, exist_ok=True)
        (self.state / "sessions.json").write_text(json.dumps({"version": 1, "sessions": {
            k: {"depth": d, "at": time.time()} for k, d in sessions.items()}}))

    def recorded(self):
        return json.loads((self.state / "sessions.json").read_text())["sessions"]

    def test_no_orca_environment_is_depth_one_and_enforced(self):
        code, out = self.switch()
        self.assertEqual(code, 0, out)
        self.assertIn("  max_depth: 3 (enforced)\n  depth: this launch 1 (enforced)", out)
        self.assertEqual(self.launches(), 1)

    def test_a_recorded_session_at_the_cap_is_refused(self):
        self.index(**{"s-1": 3})
        self.env["ORCA_AGENT_SESSION_ID"] = "s-1"
        code, out = self.switch()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_depth 3 reached (this launch would be depth 4)", out)
        self.assertEqual(self.launches(), 0)
        led = self.state / "ledgers"
        self.assertFalse(list(led.glob("*.json")) if led.exists() else [])  # nothing counted

    def test_a_recorded_session_below_the_cap_launches_and_the_child_is_recorded(self):
        self.index(**{"s-1": 1})
        self.env["ORCA_AGENT_SESSION_ID"] = "s-1"
        code, out = self.switch()
        self.assertEqual(code, 0, out)
        self.assertIn("  depth: this launch 2 (enforced)", out)
        self.assertEqual(self.recorded()["s-child"]["depth"], 2)  # from the launch reply
        self.assertTrue((Path(str(self.log) + ".json")).exists())  # run with --json
        ledger = next((self.state / "ledgers").glob("*.json"))
        self.assertEqual(json.loads(ledger.read_text())["launches"][0]["depth"], 2)

    def test_a_chain_of_switches_reaches_the_cap(self):
        # the stub always names s-child, so each launch re-records it one level deeper
        seen = []
        for _ in range(4):
            code, out = self.switch()
            seen.append(code)
            self.env["ORCA_AGENT_SESSION_ID"] = "s-child"
        self.assertEqual(seen, [0, 0, 0, wf.REFUSED], seen)
        self.assertIn("max_depth 3 reached (this launch would be depth 4)", out)
        self.assertEqual(self.launches(), 3)

    def test_an_unrecorded_agent_is_estimated_one_and_a_launch_is_depth_two(self):
        self.env["ORCA_TERMINAL_HANDLE"] = "term_1"
        code, out = self.switch()
        self.assertEqual(code, 0, out)
        self.assertIn("  depth: this launch 2 (estimated: ", out)

    def test_an_estimated_depth_refuses_when_the_cap_is_below_it(self):
        cfg = self.tmp / "budget.json"
        cfg.write_text(json.dumps({"profiles": {"eco": {"max_depth": 1}}}))
        self.env["AW_BUDGET_CONFIG"] = str(cfg)
        self.env["ORCA_TERMINAL_HANDLE"] = "term_1"
        code, out = self.switch()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_depth 1 reached (this launch would be depth 2 (estimated))", out)

    def test_an_expired_entry_is_ignored(self):
        self.state.mkdir(parents=True)
        (self.state / "sessions.json").write_text(json.dumps({"version": 1, "sessions": {
            "s-1": {"depth": 3, "at": time.time() - B.SESSION_TTL - 60}}}))
        self.env["ORCA_AGENT_SESSION_ID"] = "s-1"
        code, out = self.switch()
        self.assertEqual(code, 0, out)  # counted as an unrecorded agent, not depth 3
        self.assertIn("depth: this launch 2 (estimated", out)

    def test_a_malformed_index_refuses_only_inside_an_agent_session(self):
        self.state.mkdir(parents=True)
        (self.state / "sessions.json").write_text('{"sessions": {"a": 1}}')
        code, out = self.switch()  # a person's shell never reads it
        self.assertEqual(code, 0, out)
        self.env["ORCA_AGENT_SESSION_ID"] = "s-1"
        code, out = self.switch()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("fix or remove it", out)
        code, out = self.cli("usage")  # not a launch
        self.assertEqual(code, 0, out)

    def test_deep_profile_allows_five(self):
        self.index(**{"s-1": 4})
        self.env["ORCA_AGENT_SESSION_ID"] = "s-1"
        code, out = self.switch("22", "--profile", "deep", "--approve-escalation")
        self.assertEqual(code, 0, out)  # launcher 4, this launch 5
        self.assertIn("  max_depth: 5 (enforced)\n  depth: this launch 5", out)
        self.index(**{"s-1": 5})
        code, out = self.switch("22", "--profile", "deep", "--approve-escalation")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_depth 5 reached", out)

    def test_a_launch_that_names_no_identity_says_so(self):
        (self.bin / "orca").write_text(f'#!/bin/sh\n[ "$2" = installed ] && exit 1\n{tw.SHOW_OK}\n'
                                       f'echo "LAUNCH $*" >> "{self.log}"\necho started\n')
        code, out = self.switch()
        self.assertEqual(code, 0, out)
        self.assertIn("orca named no session identity", out)
        self.assertIn("max_depth is not enforced down this chain", out)
        self.assertFalse((self.state / "sessions.json").exists())

    def test_dry_run_records_nothing_and_adds_no_json(self):
        code, out = self.switch("22", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertNotIn("--json", out)
        self.assertFalse((self.state / "sessions.json").exists())

    def test_start_records_the_child(self):
        code, out = self.cli("start", "22", "codex", "--repo", str(self.repo))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.recorded()["s-child"]["depth"], 1)


class WorkflowDepthTests(tw.Base):
    def setUp(self):
        super().setUp()
        self.log = self.tmp / "orca.log"
        exe = self.bin / "orca"
        exe.write_text(f'#!/bin/sh\n[ "$2" = installed ] && exit 1\n{tw.SHOW_OK}\n'
                       f'echo LAUNCH >> "{self.log}"\n'
                       'case "$*" in *--json*) echo \'{"ok": true, "result": {"outcome": '
                       '{"kind": "structured", "sessionId": "s-wf"}}}\';; esac\n')
        exe.chmod(0o755)
        self.env["AGENT_WORKFLOW_STATE_DIR"] = str(self.tmp / "state")
        for v in ("AW_PROFILE", "ORCA_TERMINAL_HANDLE", "ORCA_AGENT_SESSION_ID"):
            self.env.pop(v, None)
        self.repo = self.tmp / "proj"
        self.repo.mkdir()
        tw.git(self.repo, "init", "-q", "-b", "main")
        tw.git(self.repo, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
               "commit", "-q", "--allow-empty", "-m", "init")
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)

    def run_wf(self, path, answers="done\n"):
        with mock.patch.object(sys, "stdin", io.StringIO(answers)):
            return self.cli("workflow", "run", path, "--apply")

    def test_workflow_tasks_are_recorded_one_deeper_than_the_launcher(self):
        p = self.tmp / "wf.json"
        p.write_text(json.dumps(tw.wf_data(tw.wf_task("a", provider="codex"))))
        self.run_wf(str(p))
        idx = json.loads((Path(self.env["AGENT_WORKFLOW_STATE_DIR"]) / "budget"
                          / "sessions.json").read_text())["sessions"]
        self.assertEqual(idx["s-wf"]["depth"], 1)

    def test_a_workflow_at_the_cap_launches_nothing(self):
        state = Path(self.env["AGENT_WORKFLOW_STATE_DIR"]) / "budget"
        state.mkdir(parents=True)
        (state / "sessions.json").write_text(json.dumps({"version": 1, "sessions": {
            "s-1": {"depth": 3, "at": time.time()}}}))
        self.env["ORCA_AGENT_SESSION_ID"] = "s-1"
        p = self.tmp / "wf.json"
        p.write_text(json.dumps(tw.wf_data(tw.wf_task("a", provider="codex"))))
        code, out = self.run_wf(str(p))
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_depth 3 reached", out)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
