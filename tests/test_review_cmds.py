"""Tests for aw review-gate, review-record and the gated aw review. Temp git repo, fake orca
and a fake HOME only."""
from __future__ import annotations

import json
import os
import shlex
import shutil
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402

wf = tw.wf
FINDING = {"severity": "P1", "file": "a.py", "description": "bug", "evidence": "test fails"}


class ReviewCmdBase(tw.Base):
    def setUp(self):
        super().setUp()
        self.log = self.tmp / "orca.log"
        orca = self.bin / "orca"
        orca.write_text('#!/bin/sh\n' + tw.SHOW_OK + '\nfor a in "$@"; do printf \'%s\\n--\\n\' "$a"; done '
                        '> "$ORCA_LOG"\nexit 0\n')
        orca.chmod(0o755)
        for name, code in (("ok", 0), ("bad", 1)):
            exe = self.bin / f"check-{name}"
            exe.write_text(f"#!/bin/sh\necho ran-{name}\nexit {code}\n")
            exe.chmod(0o755)
        self.env["ORCA_LOG"] = str(self.log)
        self.root = self.tmp / "repo"
        self.root.mkdir()
        tw.git(self.root, "init", "-q", "-b", "main")
        self.commit("init")
        self.base = wf.git(self.root, "rev-parse", "HEAD")
        self.commit("work")
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)
        self.findings = self.tmp / "findings.json"

    def commit(self, msg):
        tw.git(self.root, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
               "commit", "-q", "--allow-empty", "-m", msg)

    def prompt(self):
        a = self.log.read_text().split("\n--\n")[:-1]
        return a[a.index("--prompt") + 1]

    def state_file(self):
        return Path(self.env["AGENT_WORKFLOW_STATE_DIR"]) / "reviews" / "issue-42.json"

    def record(self, *extra, findings=None):
        if findings is not None:
            self.findings.write_text(json.dumps(findings))
            extra = ("--findings", str(self.findings), *extra)
        return self.cli("review-record", "42", "--base", self.base, "--complexity", "complex",
                        *extra)


class GateTests(ReviewCmdBase):
    def test_first_gate_asks_for_a_full_review_and_writes_nothing(self):
        code, out = self.cli("review-gate", "42", "--base", self.base, "--scope", "criteria X",
                             "--check", "check-ok")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("Review decision: review", out)
        self.assertIn("full task diff", out)
        self.assertIn("criteria X", out)
        self.assertFalse(self.state_file().exists())

    def test_failing_check_means_no_reviewer(self):
        code, out = self.cli("review-gate", "42", "--base", self.base, "--check", "check-bad")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("check FAILED: check-bad", out)
        self.assertIn("gates_failed", out)
        self.assertNotIn("Launch note", out)

    def test_base_is_required_the_first_time(self):
        code, out = self.cli("review-gate", "42")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("--base", out)


class RecordTests(ReviewCmdBase):
    def test_dry_run_writes_nothing_and_apply_saves(self):
        code, out = self.record(findings=[FINDING])
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("Dry run", out)
        self.assertFalse(self.state_file().exists())
        code, out = self.record("--apply", findings=[FINDING])
        self.assertEqual(code, wf.CHANGES, out)
        self.assertTrue(self.state_file().is_file())
        self.assertIn("fix", out)

    def test_bad_input_is_refused(self):
        self.findings.write_text("{nope")
        code, out = self.cli("review-record", "42", "--base", self.base,
                             "--findings", str(self.findings))
        self.assertEqual(code, wf.REFUSED)
        code, out = self.record("--resolve", "F-009=abc")
        self.assertEqual(code, wf.REFUSED)
        self.assertEqual(self.record()[0], wf.REFUSED)  # nothing to record

    def test_follow_up_gets_only_the_delta_and_open_findings(self):
        self.assertEqual(self.record("--apply", findings=[FINDING])[0], wf.CHANGES)
        reviewed = wf.git(self.root, "rev-parse", "HEAD")
        self.commit("fix")
        self.assertEqual(self.record("--apply", "--resolve", "F-001=abc")[0], wf.OK)
        code, out = self.cli("review-gate", "42")
        self.assertEqual(code, wf.OK, out)
        self.assertIn(f"git diff {reviewed}..", out)
        self.assertNotIn("full task diff", out)

    def test_round_limit_blocks_and_a_clean_round_approves(self):
        for _ in range(3):  # complex = 1 + 2 rounds
            self.record("--apply", findings=[{**FINDING, "description": "bug"}])
            self.record("--apply", "--resolve", "F-001=abc")
            self.commit("fix")
            self.record("--apply", findings=[{**FINDING, "description": "bug"}])
        code, out = self.cli("review-gate", "42")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("blocked", out)

    def test_clean_round_approves(self):
        self.record("--apply", findings=[])
        code, out = self.cli("review-gate", "42")
        self.assertIn("approved", out)
        self.assertEqual(code, wf.OK)

    def test_same_request_is_not_sent_to_a_reviewer_twice(self):
        self.record("--apply", findings=[FINDING])
        self.record("--apply", "--resolve", "F-001=abc")  # but no new commit
        code, out = self.cli("review-gate", "42")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("already ran on this exact request", out)
        self.assertEqual(self.cli("review", "42", "codex")[0], wf.CHANGES)
        self.assertFalse(self.log.exists())


class GatedReviewTests(ReviewCmdBase):
    def test_without_state_aw_review_is_unchanged(self):
        self.assertEqual(self.cli("review", "42", "codex")[0], wf.OK)
        self.assertNotIn("Review round", self.prompt())
        code, out = self.cli("review", "42", "codex", "--check", "check-ok")
        self.assertEqual(code, wf.REFUSED)

    def test_a_gated_review_from_a_linked_checkout_uses_its_prompt(self):
        linked = self.tmp / "linked"
        tw.git(self.root, "worktree", "add", "-q", "-b", "lk", str(linked))
        for d, word in ((self.root, "MAINPROMPT"), (linked, "LINKEDPROMPT")):
            (d / "docs" / "agent").mkdir(parents=True, exist_ok=True)
            (d / "docs" / "agent" / "MULTI_AGENT.md").write_text(
                "**Reviewer**\n```\n%s <ID>\n```\n" % word)
        cwd = os.getcwd()
        os.chdir(linked)
        self.addCleanup(os.chdir, cwd)
        code, out = self.cli("review", "42", "codex", "--base", self.base,
                             "--check", "check-ok")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("LINKEDPROMPT", self.prompt())
        self.assertNotIn("MAINPROMPT", self.prompt())

    def test_with_state_the_launch_note_is_added(self):
        self.assertEqual(self.record("--scope", "crit", "--apply", findings=[FINDING])[0],
                         wf.CHANGES)
        self.record("--apply", "--resolve", "F-001=abc")
        self.commit("fix")
        code, out = self.cli("review", "42", "codex", "--check", "check-ok")
        self.assertEqual(code, wf.OK, out)
        prompt = self.prompt()
        self.assertIn("Review round 2", prompt)
        self.assertIn("F-001", prompt)
        self.assertIn("check-ok", prompt)

    def test_failing_check_launches_nothing(self):
        self.record("--apply", findings=[FINDING])
        self.record("--apply", "--resolve", "F-001=abc")
        code, out = self.cli("review", "42", "codex", "--check", "check-bad")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertFalse(self.log.exists())

    def test_blocked_state_launches_nothing(self):
        self.record("--apply", findings=[FINDING])
        code, out = self.cli("review", "42", "codex")  # fix pending: not a review time
        self.assertEqual(code, wf.CHANGES, out)
        self.assertFalse(self.log.exists())


class ReviewFixTests(ReviewCmdBase):
    def test_approval_does_not_cover_later_commits(self):
        self.record("--apply", findings=[])
        self.commit("later")
        code, out = self.cli("review-gate", "42")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("Review decision: review", out)
        self.assertIn("delta", out)

    def test_late_commit_after_the_last_round_is_blocked(self):
        for _ in range(3):
            self.record("--apply", findings=[])
            self.commit("c")
        code, out = self.cli("review-gate", "42")
        self.assertIn("Review decision: blocked", out)
        self.assertEqual(code, wf.CHANGES)

    def test_gated_launch_uses_this_checkout_and_refuses_another_worktree(self):
        self.record("--apply", findings=[FINDING])
        self.record("--apply", "--resolve", "F-001=abc")
        self.commit("fix")
        self.assertEqual(self.cli("review", "42", "codex")[0], wf.OK)
        args = self.log.read_text().split("\n--\n")[:-1]
        self.assertEqual(args[args.index("--worktree") + 1], f"path:{self.root}")
        code, out = self.cli("review", "42", "codex", "--worktree", "name:other")
        self.assertEqual(code, wf.REFUSED)

    def test_damaged_state_never_launches(self):
        self.record("--apply", findings=[FINDING])
        self.state_file().write_text("{broken")
        self.log.unlink(missing_ok=True)
        code, out = self.cli("review", "42", "codex")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertFalse(self.log.exists())

    def test_first_review_can_be_gated_before_any_state_exists(self):
        code, out = self.cli("review", "42", "codex", "--base", self.base, "--check", "check-ok")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("First review", self.prompt())
        self.assertFalse(self.state_file().exists())
        code, out = self.cli("review", "43", "codex", "--base", self.base, "--check", "check-bad")
        self.assertEqual(code, wf.REFUSED)

    def test_misspelled_findings_document_refused(self):
        for doc in ({"finding": [FINDING]}, {"findings": [], "extra": 1}, {"findings": "x"}):
            self.findings.write_text(json.dumps(doc))
            code, out = self.cli("review-record", "42", "--base", self.base,
                                 "--findings", str(self.findings), "--apply")
            self.assertEqual(code, wf.REFUSED, doc)
        self.assertFalse(self.state_file().exists())

    def test_dry_run_runs_no_check(self):
        marker = self.tmp / "marker"
        exe = self.bin / "check-touch"
        exe.write_text(f"#!/bin/sh\ntouch {marker}\n")
        exe.chmod(0o755)
        code, out = self.cli("review", "42", "codex", "--base", self.base, "--check",
                             "check-touch", "--dry-run")
        self.assertEqual(code, wf.OK, out)
        self.assertFalse(marker.exists())
        self.assertIn("would run check", out)

    def test_abbreviated_sha_and_a_repeated_report_cost_nothing_extra(self):
        short = wf.git(self.root, "rev-parse", "--short", "HEAD")
        self.assertEqual(self.record("--apply", "--sha", short, findings=[FINDING])[0], wf.CHANGES)
        code, out = self.record("--apply", findings=[FINDING])  # the same commit again
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("already recorded", out)
        self.assertEqual(json.loads(self.state_file().read_text())["review"]["round"], 1)

    def test_updating_state_makes_a_backup(self):
        self.record("--apply", findings=[FINDING])
        code, out = self.record("--apply", "--resolve", "F-001=abc")
        self.assertIn("Backup id:", out)
        backups = list((Path(self.env["AGENT_WORKFLOW_STATE_DIR"]) / "backups").iterdir())
        self.assertTrue(backups)
        self.assertEqual(oct(self.state_file().stat().st_mode & 0o777), "0o600")


class ReviewFixTests2(ReviewCmdBase):
    def test_a_check_that_moves_head_is_refused(self):
        exe = self.bin / "check-commit"
        exe.write_text(f"#!/bin/sh\n{shlex.quote(shutil.which('git'))} -C {shlex.quote(str(self.root))} -c user.name=t -c user.email=t@e.invalid "
                       "commit -q --allow-empty -m moved\n")
        exe.chmod(0o755)
        code, out = self.cli("review", "42", "codex", "--base", self.base, "--check",
                             "check-commit")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("HEAD moved", out)
        self.assertFalse(self.log.exists())

    def test_recording_an_old_commit_is_not_an_approval(self):
        old = wf.git(self.root, "rev-parse", "HEAD")
        self.commit("newer")
        code, out = self.record("--sha", old, findings=[])
        self.assertIn("Review decision: review", out)
        self.assertEqual(code, wf.OK)

    def test_approved_with_after_ci_says_the_pr_was_not_consulted(self):
        self.record("--apply", findings=[])
        code, out = self.cli("review", "42", "codex", "--after-ci", "--pr", "7")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("pull request was not consulted", out)

    def test_malformed_verdicts_refused(self):
        for doc in ({"findings": [], "verdicts": 42}, {"findings": [], "verdicts": False}):
            self.findings.write_text(json.dumps(doc))
            code, out = self.cli("review-record", "42", "--base", self.base,
                                 "--findings", str(self.findings))
            self.assertEqual(code, wf.REFUSED, doc)

    def test_unwritable_backup_dir_is_a_refusal(self):
        state = Path(self.env["AGENT_WORKFLOW_STATE_DIR"])
        state.mkdir(parents=True, exist_ok=True)
        (state / "backups").write_text("a file, not a directory")
        code, out = self.record("--apply", findings=[FINDING])
        self.assertEqual(code, wf.REFUSED, out)



class ConfigTests(ReviewCmdBase):
    def write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data if isinstance(data, str) else json.dumps(data))

    def gc(self):
        return self.home / ".config" / "agent-workflow" / "review.json"

    def pc(self):
        return self.root / ".agent-workflow" / "review.json"

    def policy(self):
        code, out = self.record("--apply", findings=[FINDING])
        self.assertIn(code, (wf.OK, wf.CHANGES), out)
        return json.loads(self.state_file().read_text())

    def rounds(self):
        d = self.policy()
        rev = d.get("review", d)
        return rev["policy"], rev["stagnation"]

    def test_no_config_is_unchanged(self):
        pol, stag = self.rounds()
        self.assertEqual((pol["initial"], pol["followups"], stag),
                         (wf.wfreview.DEFAULT_POLICY["complex"]["initial"],
                          wf.wfreview.DEFAULT_POLICY["complex"]["followups"],
                          wf.wfreview.DEFAULT_STAGNATION))

    def test_global_then_project_override_per_key(self):
        self.write(self.gc(), {"rounds": {"complex": {"initial": 1, "followups": 5}},
                               "stagnation": 4})
        self.write(self.pc(), {"rounds": {"complex": {"followups": 1}}})
        pol, stag = self.rounds()
        self.assertEqual((pol["initial"], pol["followups"], stag), (1, 1, 4))

    def test_xdg_config_home_is_honoured(self):
        xdg = self.tmp / "xdg"
        self.write(xdg / "agent-workflow" / "review.json", {"stagnation": 5})
        self.env["XDG_CONFIG_HOME"] = str(xdg)
        self.assertEqual(self.rounds()[1], 5)

    def test_invalid_config_is_refused(self):
        for bad in ("{not json", '{"stagnation": true}', '{"bogus": 1}',
                    '{"rounds": {"huge": {"initial": 1}}}',
                    '{"rounds": {"complex": {"initial": -1}}}', "[]",
                    '{"rounds": {"complex": {"budget": 1}}}'):
            self.write(self.pc(), bad)
            code, out = self.record(findings=[])
            self.assertEqual(code, wf.REFUSED, (bad, out))
            self.assertFalse(self.state_file().exists())

    def test_deeply_nested_config_is_refused(self):
        self.write(self.pc(), '{"rounds": ' + "[" * 5000 + "]" * 5000 + "}")
        self.assertEqual(self.record(findings=[])[0], wf.REFUSED)

    def test_inaccessible_project_config_is_refused_not_skipped(self):
        self.write(self.gc(), {"rounds": {"complex": {"initial": 0, "followups": 0}}})
        self.write(self.pc(), {"stagnation": 2})
        d = self.pc().parent
        d.chmod(0)
        self.addCleanup(d.chmod, 0o755)
        if os.access(self.pc(), os.R_OK):
            self.skipTest("permissions not enforced (root)")
        code, out = self.cli("review-gate", "42", "--base", self.base, "--complexity", "complex")
        self.assertEqual(code, wf.REFUSED, out)

    def test_non_regular_config_is_refused(self):
        self.pc().parent.mkdir(parents=True)
        os.mkfifo(self.pc())
        self.assertEqual(self.record(findings=[])[0], wf.REFUSED)

    def test_simple_followups_alone_need_an_initial_round(self):
        self.write(self.pc(), {"rounds": {"simple": {"followups": 1}}})
        code, out = self.cli("review-gate", "42", "--base", self.base, "--complexity", "simple")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("follow-ups need an initial review", out)

    def test_oversized_config_is_refused(self):
        self.write(self.pc(), '{"version": 1, "pad": "' + "x" * 70000 + '"}')
        self.assertEqual(self.record(findings=[])[0], wf.REFUSED)

    def test_existing_state_ignores_later_config_edits(self):
        before = self.rounds()
        self.write(self.pc(), {"rounds": {"complex": {"initial": 1, "followups": 0}},
                               "stagnation": 9})
        code, out = self.cli("review-gate", "42", "--base", self.base, "--complexity", "complex")
        self.assertNotIn("review limits from", out)
        d = json.loads(self.state_file().read_text())
        rev = d.get("review", d)
        self.assertEqual((rev["policy"], rev["stagnation"]), before)


if __name__ == "__main__":
    unittest.main()
