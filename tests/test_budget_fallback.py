"""Handoff-gated, availability-aware fallback (issue #60, T3). Temp dirs and a fake HOME only."""
from __future__ import annotations

import os
import sys
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402

wf = tw.wf
B = wf.wfbudget
wfowner = wf.wfowner

HANDOFF = {"kind": "github", "ref": "https://github.com/o/r/issues/22#issuecomment-5",
           "sha256": None, "checked": False, "at": 1}
STAMP = {"branch": "issue/22", "head": "a" * 40, "dirty": False, "fingerprint": None}


class PureTests(unittest.TestCase):
    Q = {"authorized": ["claude", "codex"], "providers": {"claude": {"limit": 10, "used": 9}}}
    P = ["claude", "codex"]

    def test_unavailable_moves_away_and_is_never_an_alternative(self):
        self.assertEqual(B.prefer_provider("claude", {}, 0, self.P), "claude")
        self.assertEqual(B.prefer_provider("claude", {"providers": {}}, 0, self.P,
                                           frozenset({"claude"})), "claude")  # not authorized: no alt
        q = {"authorized": ["claude", "codex"]}
        self.assertEqual(B.prefer_provider("claude", q, 0, self.P, frozenset({"claude"})), "codex")
        self.assertEqual(B.prefer_provider("claude", q, 0, self.P, frozenset({"claude", "codex"})),
                         "claude")

    def test_each_provider_is_judged_by_its_own_entry(self):
        q = {"authorized": ["claude", "codex"], "providers": {"codex": {"limit": 10, "used": 10}}}
        self.assertEqual(B.prefer_provider("claude", q, 0, self.P), "claude")  # codex's entry only
        self.assertEqual(B.prefer_provider("claude", self.Q, 0, self.P), "codex")


class FallbackCliTests(tw.Base):
    def setUp(self):
        super().setUp()
        self.log = self.tmp / "orca.log"
        exe = self.bin / "orca"
        exe.write_text(f'#!/bin/sh\n[ "$2" = installed ] && exit 1\n{tw.SHOW_OK}\n'
                       f'echo LAUNCH >> "{self.log}"\n')
        exe.chmod(0o755)
        self.env["AGENT_WORKFLOW_STATE_DIR"] = str(self.tmp / "state")
        self.env.pop("AW_PROFILE", None)
        self.repo = self.tmp / "proj"
        self.repo.mkdir()
        tw.git(self.repo, "init", "-q", "-b", "main")
        tw.git(self.repo, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
               "commit", "-q", "--allow-empty", "-m", "init")
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)
        self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "9", "--authorize",
                 "codex", "--authorize", "claude", "--apply")

    def owner(self, status="active", handoff=None, forced=False, task="22"):
        common = wf._checkout(self.repo).common
        cur = wfowner.lease("0123456789abcdef", "start", "implementer", "claude", None, None,
                            "name:x", None, None, None, None, int(time.time()) - 10)
        doc = wfowner.acquire(None, cur, task, wf._owner_scope(task, common), str(common))
        if status == "released":
            doc = dict(doc, current=dict(cur, status="released", stamp=STAMP, handoff=handoff,
                                         forced=forced, released_at=int(time.time()),
                                         branch="issue/22", worktree="/w" if handoff else None,
                                         key="1:2" if handoff else None))
        wf._write_owner(wf._owner_file(Path(self.home), self.env, wf._owner_scope(task, common)), doc)

    def route(self, *extra):
        code, out = self.cli("start", "22", "--kind", "feature", "--dry-run", *extra)
        return out

    def test_fresh_task_falls_back(self):
        self.assertIn("--agent claude", self.route())

    def test_active_lease_stays_and_says_why(self):
        self.owner("active")
        out = self.route()  # the fence refuses the launch itself; the routing note stands
        self.assertIn("it stays on codex", out)
        self.assertNotIn("prefers claude", out)
        self.assertIn("active writer", out)
        self.assertIn("aw release", out)

    def test_released_with_handoff_falls_back(self):
        self.owner("released", HANDOFF)
        self.assertIn("--agent claude", self.route())

    def test_released_without_handoff_or_forced_stays(self):
        self.owner("released", None)
        out = self.route()
        self.assertIn("--agent codex", out)
        self.assertIn("no verified handoff", out)
        self.owner("released", HANDOFF, forced=True)
        self.assertIn("--agent codex", self.route())

    def test_unreadable_record_is_refused(self):
        self.owner("active")
        common = wf._checkout(self.repo).common
        wf._owner_file(Path(self.home), self.env, wf._owner_scope("22", common)).write_text("{")
        code, out = self.cli("start", "22", "--kind", "feature", "--dry-run")
        self.assertEqual(code, wf.REFUSED, out)

    def test_pinned_model_still_stays(self):
        out = self.route("--model", "gpt-6.2-sol")
        self.assertIn("--agent codex", out)

    def test_other_providers_exhausted_entry_does_not_move_claude(self):
        self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "1", "--apply")
        self.cli("usage", "--quota", "claude", "--limit", "10", "--used", "10", "--apply")
        self.assertIn("--agent codex", self.route())

    def test_exhausted_quota_falls_back(self):
        self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "10", "--apply")
        self.assertIn("--agent claude", self.route())

    def installed(self, *ids):
        exe = self.bin / "orca"
        agents = ",".join('{"id": "%s"}' % i for i in ids)
        exe.write_text(f'#!/bin/sh\n[ "$2" = installed ] && '
                       f'{{ echo \'{{"ok": true, "result": {{"agents": [{agents}]}}}}\'; exit 0; }}\n'
                       f'{tw.SHOW_OK}\necho LAUNCH >> "{self.log}"\n')

    def test_routed_provider_not_installed_falls_back_when_the_gate_allows(self):
        self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "1", "--apply")
        self.installed("claude")
        self.assertIn("--agent claude", self.route())
        self.assertIn("is not installed", self.route())
        self.owner("active")
        out = self.route()
        self.assertIn("it stays on codex", out)
        self.assertIn("is not installed", out)

    def test_nothing_installed_elsewhere_changes_nothing(self):
        self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "1", "--apply")
        self.installed("codex")  # claude is authorized but not installed
        self.assertIn("--agent codex", self.route())


class WorkflowRetryTests(tw.BudgetCommandTests):
    # reuse its orca stub and helpers, but not its inherited tests
    locals().update({n: None for n in dir(tw.BudgetCommandTests) if n.startswith("test_")})

    def test_a_retry_stays_on_its_provider_but_a_later_task_moves(self):
        path = self.wf_file(tw.wf_task("a", retry={"max_attempts": 2}), tw.wf_task("b", ["a"]))
        calls = []

        def ask(tid, *a, **k):
            calls.append(tid)
            if len(calls) == 1:  # a's first attempt fails; the quota then changes
                self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "9", "--apply")
                self.cli("usage", "--authorize", "claude", "--apply")
                return False
            return True

        with mock.patch.object(wf, "_ask_completion", side_effect=ask):
            code, out = self.run_wf(path)
        self.assertNotIn("note: a now goes to", out)  # the retry of a keeps codex
        self.assertIn("note: b now goes to claude", out)


if __name__ == "__main__":
    unittest.main()
