"""Tests for aw watchdog. Temp git repo, fake HOME and state dir only; no AI call is made."""
from __future__ import annotations

import json
import os
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402
from test_review_cmds import ReviewCmdBase  # noqa: E402

wf = tw.wf
ROOT = Path(__file__).resolve().parent.parent


class WatchBase(ReviewCmdBase):
    def put(self, rel, text="x = 1\n", stage=False):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        if stage:
            tw.git(self.root, "add", rel)
            self.commit(f"add {rel}")

    def dog(self, *extra):
        code, out = self.cli("watchdog", "42", "--base", self.base, "--json", *extra)
        try:
            return code, json.loads(out)
        except ValueError:
            return code, out

    def kinds(self, rep):
        return [t["kind"] for t in rep["triggers"]]

    def state_tree(self):
        sd = Path(self.env["AGENT_WORKFLOW_STATE_DIR"])
        return sorted(str(p.relative_to(sd)) for p in sd.rglob("*")) if sd.exists() else []

    def history(self):
        return Path(self.env["AGENT_WORKFLOW_STATE_DIR"]) / "watchdog" / "issue-42.json"


class WatchdogTests(WatchBase):
    def test_clean_owned_change_has_no_triggers(self):
        self.put("src/a.py", stage=True)
        code, rep = self.dog("--owns", "src/", "--check", "check-ok")
        self.assertEqual(code, wf.OK, rep)
        self.assertEqual(rep["triggers"], [])
        self.assertEqual(rep["version"], 1)
        self.assertEqual(rep["task"], "issue-42")

    def test_no_owns_is_reported_as_skipped(self):
        code, rep = self.dog()
        self.assertEqual(code, wf.OK)
        self.assertTrue(any("no --owns" in s for s in rep["skipped"]), rep)

    def test_out_of_scope_including_untracked(self):
        self.put("src/a.py", stage=True)
        self.put("stray.txt")  # untracked
        code, rep = self.dog("--owns", "src/")
        self.assertEqual(code, wf.CHANGES)
        self.assertEqual(self.kinds(rep), ["out-of-scope"])
        self.assertIn("stray.txt", "\n".join(rep["triggers"][0]["evidence"]))
        self.assertEqual(rep["skipped"], [])

    def test_sensitive_path_and_extra_glob(self):
        self.put("src/auth/login.py", stage=True)
        self.put("tokenizer.py", stage=True)
        self.put("docs/legal.md", stage=True)
        code, rep = self.dog("--sensitive", "docs/*.md")
        self.assertEqual(code, wf.CHANGES)
        ev = "\n".join(rep["triggers"][0]["evidence"])
        self.assertEqual(self.kinds(rep), ["sensitive-path"])
        self.assertIn("src/auth/login.py", ev)
        self.assertIn("docs/legal.md", ev)
        self.assertNotIn("tokenizer.py", ev)

    def test_interface_change_on_removed_public_def(self):
        self.put("m.py", "def run():\n    pass\n\ndef _x():\n    pass\n", stage=True)
        base = wf.git(self.root, "rev-parse", "HEAD")
        self.put("m.py", "def _x():\n    pass\n")
        code, out = self.cli("watchdog", "42", "--base", base, "--json")
        # the working tree edit is not committed: the diff is merge-base..worktree
        rep = json.loads(out)
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("interface-change", self.kinds(rep))
        self.assertIn("m.py", "\n".join(rep["triggers"][0]["evidence"]))

    def test_added_def_alone_does_not_fire(self):
        self.put("m.py", "def run():\n    pass\n", stage=True)
        code, rep = self.dog()
        self.assertNotIn("interface-change", self.kinds(rep))

    def test_failing_check_then_repeat_across_applied_runs(self):
        code, rep = self.dog("--check", "check-bad", "--apply")
        self.assertEqual(code, wf.CHANGES)
        self.assertEqual(self.kinds(rep), ["failing-check"])
        self.assertTrue(self.history().exists())
        code, rep = self.dog("--check", "check-bad", "--apply")
        self.assertEqual(self.kinds(rep), ["failing-check", "repeated-failure"])

    def test_dry_run_records_nothing_so_no_repeat(self):
        self.dog("--check", "check-bad")
        code, rep = self.dog("--check", "check-bad")
        self.assertEqual(self.kinds(rep), ["failing-check"])

    def test_history_holds_hashes_only(self):
        self.dog("--check", "check-bad", "--apply")
        raw = self.history().read_text()
        self.assertNotIn("check-bad", raw)
        self.assertNotIn("ran-bad", raw)
        self.assertEqual(self.history().stat().st_mode & 0o777, 0o600)

    def test_dry_writes_nothing(self):
        self.put("src/auth/x.py", stage=True)
        before = self.state_tree()
        self.dog("--check", "check-bad", "--owns", "docs/")
        self.cli("watchdog", "42", "--base", self.base, "--check", "check-ok")
        self.assertEqual(self.state_tree(), before)

    def test_apply_writes_only_the_history_file(self):
        before = set(self.state_tree())
        self.dog("--check", "check-ok", "--apply")
        new = set(self.state_tree()) - before
        self.assertEqual(new, {"watchdog", "watchdog/issue-42.json"})

    def test_text_render_and_exit_code(self):
        code, out = self.cli("watchdog", "42", "--base", self.base, "--check", "check-bad")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("TRIGGER failing-check", out)
        self.assertIn("dry run", out)

    def test_base_required(self):
        code, out = self.cli("watchdog", "42")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("--base", out)

    def test_base_from_stored_review_state(self):
        self.record("--apply", findings=[])  # stores a review state with the base
        code, out = self.cli("watchdog", "42", "--json")
        self.assertIn(code, (wf.OK, wf.CHANGES), out)
        self.assertEqual(json.loads(out)["base"], self.base)

    def test_damaged_history_is_refused_not_reset(self):
        self.history().parent.mkdir(parents=True)
        self.history().write_text("{not json")
        code, out = self.cli("watchdog", "42", "--base", self.base, "--check", "check-ok",
                             "--apply")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertEqual(self.history().read_text(), "{not json")

    def test_symlinked_history_is_refused(self):
        self.history().parent.mkdir(parents=True)
        target = self.tmp / "elsewhere.json"
        target.write_text("{}")
        os.symlink(target, self.history())
        code, out = self.cli("watchdog", "42", "--base", self.base)
        self.assertEqual(code, wf.REFUSED, out)

    def test_bad_task_id_and_base_refused(self):
        code, _ = self.cli("watchdog", "../x", "--base", self.base)
        self.assertEqual(code, wf.REFUSED)
        code, _ = self.cli("watchdog", "42", "--base=-evil")
        self.assertEqual(code, wf.REFUSED)

    def test_local_filter_refused(self):
        tw.git(self.root, "config", "filter.x.clean", "cat")
        code, out = self.cli("watchdog", "42", "--base", self.base)
        self.assertEqual(code, wf.REFUSED, out)


class WatchdogIsolationTests(unittest.TestCase):
    def test_launch_paths_do_not_reference_the_watchdog(self):
        src = (ROOT / "scripts" / "workflow.py").read_text()
        for name in ("cmd_start", "cmd_review", "cmd_switch", "_gate"):
            m = re.search(rf"^def {name}\(.*?(?=^def )", src, re.S | re.M)
            self.assertIsNotNone(m, name)
            self.assertNotIn("wfwatch", m.group(0), name)
            self.assertNotIn("_watchdog", m.group(0), name)
            self.assertNotIn("cmd_advisor", m.group(0), name)


if __name__ == "__main__":
    unittest.main()
