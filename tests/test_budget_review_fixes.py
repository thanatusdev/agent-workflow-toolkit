"""Regression tests for the review findings on issue #60 (T1-T3). Temp dirs and a fake HOME only."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402

wf = tw.wf
wfowner = wf.wfowner

HANDOFF = {"kind": "github", "ref": "https://github.com/o/r/issues/22#issuecomment-5",
           "sha256": None, "checked": False, "at": 1}
STAMP = {"branch": "issue/22", "head": "a" * 40, "dirty": False, "fingerprint": None}
GOOD = '{"ok": true, "result": {"outcome": {"kind": "structured", "sessionId": "s-child"}}}'


def scope_of(path: str) -> str:
    return "wf-" + re.sub(r"\W", "_", Path(path).stem)[:30] + "-" + hashlib.sha256(
        str(Path(path).resolve()).encode()).hexdigest()[:8]


class Repo(tw.Base):
    """A repository, a stub orca that logs each call, a state dir; the helpers the tests share."""
    ORCA = None  # a stub body after the `installed` and `show` lines, or None for the default

    def setUp(self):
        super().setUp()
        self.log = self.tmp / "orca.log"
        self.reply = self.tmp / "reply.json"
        self.reply.write_text(GOOD)
        self.installed = self.tmp / "installed.json"
        self.installed.write_text('{"ok": true, "result": {"agents": [{"id": "claude"}, '
                                  '{"id": "codex"}]}}')
        self.stub(f'printf "LAUNCH %s\\n" "$*" >> "{self.log}"\n/bin/cat "{self.reply}"')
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
        self.budget = Path(self.env["AGENT_WORKFLOW_STATE_DIR"]) / "budget"

    def stub(self, body: str, show: str = tw.SHOW_OK) -> None:
        exe = self.bin / "orca"
        exe.write_text(f'#!/bin/sh\nif [ "$2" = installed ]; then /bin/cat "{self.installed}"; '
                       f'exit 0; fi\n{show}\n{body}\n')
        exe.chmod(0o755)

    def launches(self):
        text = self.log.read_text() if self.log.exists() else ""
        return ["LAUNCH " + x for x in text.split("LAUNCH ")[1:]]

    def config(self, **doc):
        cfg = self.tmp / "budget.json"
        cfg.write_text(json.dumps(doc))
        self.env["AW_BUDGET_CONFIG"] = str(cfg)

    def usage(self, *a):
        code, out = self.cli("usage", *a, "--apply")
        self.assertEqual(code, 0, out)
        return out

    def write(self, data, name="wf.json"):
        p = self.tmp / name
        p.write_text(json.dumps(data), encoding="utf-8")
        return str(p)

    def run_apply(self, path, answers, *extra, stdin=None):
        shutil.rmtree(self.tmp / "state" / "runs", ignore_errors=True)  # each call is a fresh run
        with mock.patch.object(sys, "stdin", stdin or io.StringIO(answers)):
            return self.cli("workflow", "run", path, "--apply", *extra)

    def resume(self, path, answers, verb="run"):
        args = ("run", path, "--apply", "--resume") if verb == "run" else ("resume", path, "--apply")
        with mock.patch.object(sys, "stdin", io.StringIO(answers)):
            return self.cli("workflow", *args)

    def state(self):
        files = list((self.tmp / "state" / "runs").glob("*/state.json"))
        self.assertEqual(len(files), 1)
        return json.loads(files[0].read_text())

    def owner(self, status="active", handoff=None, task="22"):
        common = wf._checkout(self.repo).common
        cur = wfowner.lease("0123456789abcdef", "start", "implementer", "claude", None, None,
                            "name:x", None, None, None, None, int(time.time()) - 10)
        doc = wfowner.acquire(None, cur, task, wf._owner_scope(task, common), str(common))
        if status == "released":
            doc = dict(doc, current=dict(cur, status="released", stamp=STAMP, handoff=handoff,
                                         forced=False, released_at=int(time.time()),
                                         branch="issue/22", worktree="/w" if handoff else None,
                                         key="1:2" if handoff else None))
        wf._write_owner(wf._owner_file(Path(self.home), self.env, wf._owner_scope(task, common)),
                        doc)


class IdentityTests(unittest.TestCase):
    def test_1_a_terminal_launch_is_its_handle_never_an_unrelated_chat_id(self):
        doc = ('{"ok": true, "result": {"outcome": {"kind": "terminal", "handle": "term-4"}, '
               '"receipt": {"orca_session_id": "other-chat"}}}')
        self.assertEqual(wf._launch_identity(doc), "term-4")
        bare = '{"ok": true, "result": {"outcome": {"kind": "terminal"}, "orca_session_id": "c"}}'
        self.assertIsNone(wf._launch_identity(bare))  # parse_launch refuses it the same way
        chat = '{"ok": true, "result": {"outcome": {"kind": "structured", "sessionId": "s-9"}}}'
        self.assertEqual(wf._launch_identity(chat), "s-9")

    def test_1_the_same_choice_under_result_launch(self):
        """`worktree create` reports its launch under result.launch, with its own receipt."""
        def reply(outcome, **rest):
            return json.dumps({"ok": True, "result": {"worktree": {"id": "w"},
                                                      "launch": dict(outcome=outcome, **rest)}})
        term = {"kind": "terminal", "handle": "term-4"}
        self.assertEqual(wf._launch_identity(
            reply(term, receipt={"orca_session_id": "other-chat"})), "term-4")
        self.assertEqual(wf._launch_identity(reply(
            {"kind": "terminal"}, receipt={"orca_session_id": "other-chat"})), None)
        self.assertEqual(wf._launch_identity(reply(
            {"kind": "structured", "sessionId": "s-9", "handle": "h"},
            receipt={"orca_session_id": "other-chat"})), "s-9")
        self.assertEqual(wf._launch_identity(reply(
            {"kind": "structured"}, receipt={"orca_session_id": "r-1"})), "r-1")
        # a sibling chat id elsewhere in the reply never wins over the launch's own handle
        doc = json.loads(reply(term))
        doc["result"]["sessionId"] = "unrelated"
        self.assertEqual(wf._launch_identity(json.dumps(doc)), "term-4")


class WorkflowFallbackTests(Repo):
    def setUp(self):
        super().setUp()
        subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "t"], check=True)
        self.env["AW_TEST_LINKED"] = "1"
        self.env["AW_PROFILE"] = "balanced"
        self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "9", "--authorize",
                 "codex", "--authorize", "claude", "--apply")

    def agents(self):
        return [re.search(r"--agent (\w+)", x).group(1) for x in self.launches()]

    def test_2_a_retry_after_resume_stays_on_the_provider_it_ran_on(self):
        path = self.write(tw.wf_data(tw.wf_task("a", retry={"max_attempts": 2})))
        self.run_apply(path, "")  # routed to codex, quota near: runs on claude; input ends
        self.assertEqual(self.agents(), ["claude"])
        code, out = self.resume(path, "failed\ndone\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.agents(), ["claude", "claude"])  # no handoff moves it back

    def test_2_a_changed_objective_does_not_move_the_provider_on_resume(self):
        self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "1", "--apply")
        path = self.write(tw.wf_data(tw.wf_task("a")))
        code, out = self.run_apply(path, "done\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.agents(), ["codex"])
        self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "9", "--apply")
        self.write(tw.wf_data(tw.wf_task("a", objective="do a differently")))
        code, out = self.resume(path, "done\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.agents(), ["codex", "codex"])  # a restart is not a handoff

    def test_2_a_retry_paused_by_the_exhausted_provider_resumes_on_it(self):
        path = self.write(tw.wf_data(tw.wf_task("a", retry={"max_attempts": 2})))
        budget = self.budget

        class Stdin(io.StringIO):
            done = False

            def readline(self, *a):  # the first answer is `failed`; claude is then exhausted
                if not self.done:
                    self.done = True
                    doc = json.loads((budget / "usage.json").read_text())
                    doc["providers"]["claude"] = {"limit": 10, "used": 10}
                    (budget / "usage.json").write_text(json.dumps(doc))
                return super().readline(*a)
        code, out = self.run_apply(path, "", stdin=Stdin("failed\n"))
        self.assertIn("pausing the run", out)
        self.assertEqual(self.agents(), ["claude"])
        self.assertNotIn("launch", self.state()["tasks"]["a"])  # the journal is gone ...
        self.assertEqual(self.state()["tasks"]["a"]["agent"], "claude")  # ... the provider is not
        self.usage("--quota", "claude", "--limit", "10", "--used", "1")
        code, out = self.resume(path, "done\n", verb="resume")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.agents(), ["claude", "claude"])  # never codex without a handoff

    def test_a_fresh_task_still_falls_back_on_its_first_attempt(self):
        path = self.write(tw.wf_data(tw.wf_task("a")))
        self.run_apply(path, "done\n")
        self.assertEqual(self.agents(), ["claude"])


class MeteredWorkflowTests(Repo):
    def setUp(self):
        super().setUp()
        self.env["AW_TEST_LINKED"] = "1"
        self.path = self.write(tw.wf_data(tw.wf_task("a", provider="codex"),
                                          tw.wf_task("b", ["a"], provider="codex")))

    def enter_during_the_first_task(self, more=None):
        """stdin whose first read (the answer for `a`) enters 9 tokens, as a person would."""
        scope = scope_of(self.path)
        budget = self.budget

        class Stdin(io.StringIO):
            done = False

            def readline(self, *a):
                if not self.done:
                    self.done = True
                    budget.mkdir(parents=True, exist_ok=True)
                    (budget / "usage.json").write_text(json.dumps({"measured": {scope: {"codex": {
                        "tokens": 9, "source": "reported", "at": "2026-01-01T00:00:00Z",
                        **(more or {})}}}}))
                return super().readline(*a)
        return Stdin("done\ndone\n")

    def test_3_a_measurement_entered_between_tasks_warns_under_warn(self):
        self.config(policy="warn", profiles={"eco": {"max_tokens": 5}})
        code, out = self.run_apply(self.path, "", stdin=self.enter_during_the_first_task())
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.launches()), 2)
        self.assertEqual(out.count("budget warning: max_tokens 5 crossed for codex"), 1, out)

    def test_4_a_new_limit_crossed_between_tasks_still_warns(self):
        self.config(policy="warn", profiles={"eco": {"max_tokens": 5, "max_requests": 2}})
        scope = scope_of(self.path)
        self.usage("--measure", "codex", "--task", scope, "--requests", "4")
        code, out = self.run_apply(self.path, "", stdin=self.enter_during_the_first_task(
            {"requests": 4}))
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("budget warning: max_requests 2 crossed for codex"), 1, out)
        self.assertEqual(out.count("budget warning: max_tokens 5 crossed for codex"), 1, out)

    def test_6_a_depth_cap_lowered_during_the_run_refuses_with_exit_2(self):
        self.env["ORCA_AGENT_SESSION_ID"] = "not-launched-by-aw"  # depth 2, estimated
        self.config(profiles={"eco": {"max_depth": 3}})
        cfg = self.env["AW_BUDGET_CONFIG"]

        class Stdin(io.StringIO):
            done = False

            def readline(self, *a):
                if not self.done:
                    self.done = True
                    Path(cfg).write_text(json.dumps({"profiles": {"eco": {"max_depth": 1}}}))
                return super().readline(*a)
        code, out = self.run_apply(self.path, "", stdin=Stdin("done\ndone\n"))
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_depth 1 reached", out)
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(self.state()["tasks"]["b"]["status"], "pending")
        self.assertNotIn("b: failed", out)

    def test_3_under_gate_it_stops_with_exit_2_and_the_task_stays_pending(self):
        self.config(policy="gate", profiles={"eco": {"max_tokens": 5}})
        code, out = self.run_apply(self.path, "", stdin=self.enter_during_the_first_task())
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_tokens 5 crossed for codex (soft: 9 entered; policy gate)", out)
        self.assertEqual(len(self.launches()), 1)
        self.assertEqual(self.state()["tasks"]["b"]["status"], "pending")
        self.assertNotIn("b: failed", out)

    def test_11_a_refused_resume_keeps_the_saved_pause(self):
        self.usage("--quota", "codex", "--limit", "10", "--used", "10")
        code, out = self.run_apply(self.path, "")
        self.assertIn("pausing the run", out)
        self.assertEqual(self.state()["control"]["state"], "paused")
        self.usage("--quota", "codex", "--limit", "10", "--used", "1")
        self.config(policy="gate", profiles={"eco": {"max_tokens": 5}})
        self.usage("--measure", "codex", "--task", scope_of(self.path), "--tokens", "9")
        code, out = self.resume(self.path, "", verb="resume")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_tokens 5 crossed", out)
        self.assertEqual(self.state()["control"]["state"], "paused")  # still paused on disk
        self.config(policy="warn")
        self.assertEqual(self.resume(self.path, "done\ndone\n", verb="resume")[0], 0)


class LostReplyDepthTests(Repo):
    def test_6_a_replayed_launch_records_the_depth_it_was_made_at(self):
        self.env["AW_TEST_LINKED"] = "1"
        lost = '{"ok": false, "error": {"message": "reply lost", "operationId": "op-7"}}'
        self.stub(f'printf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                  f'case "$*" in *--retry-launch*) /bin/cat "{self.reply}";; '
                  f"*) printf '%s' '{lost}'; exit 3;; esac")
        self.budget.mkdir(parents=True)
        (self.budget / "sessions.json").write_text(json.dumps({"version": 1, "sessions": {
            "s-1": {"depth": 2, "at": time.time()}}}))
        path = self.write(tw.wf_data(tw.wf_task("a", provider="codex")))
        with mock.patch.dict(self.env, {"ORCA_AGENT_SESSION_ID": "s-1"}):
            code, out = self.run_apply(path, "")  # launched at depth 3, reply lost
        self.assertIn("launch result unknown", out)
        self.env.pop("ORCA_AGENT_SESSION_ID", None)  # the replay comes from a plain shell
        code, out = self.resume(path, "done\n")
        self.assertEqual(code, 0, out)
        got = json.loads((self.budget / "sessions.json").read_text())["sessions"]
        self.assertEqual(got["s-child"]["depth"], 3)  # not the shell's 1

    def test_6_a_launch_older_than_its_journal_depth_takes_it_from_the_ledger(self):
        # a journal without `depth` (written before this fix) falls back to the ledger entry
        self.env["AW_TEST_LINKED"] = "1"
        lost = '{"ok": false, "error": {"message": "reply lost", "operationId": "op-7"}}'
        self.stub(f'case "$*" in *--retry-launch*) /bin/cat "{self.reply}";; '
                  f"*) printf '%s' '{lost}'; exit 3;; esac")
        self.budget.mkdir(parents=True)
        (self.budget / "sessions.json").write_text(json.dumps({"version": 1, "sessions": {
            "s-1": {"depth": 2, "at": time.time()}}}))
        path = self.write(tw.wf_data(tw.wf_task("a", provider="codex")))
        with mock.patch.dict(self.env, {"ORCA_AGENT_SESSION_ID": "s-1"}):
            self.run_apply(path, "")
        files = list((self.tmp / "state" / "runs").glob("*/state.json"))
        doc = json.loads(files[0].read_text())
        del doc["tasks"]["a"]["launch"]["depth"]
        files[0].write_text(json.dumps(doc))
        self.env.pop("ORCA_AGENT_SESSION_ID", None)
        self.assertEqual(self.resume(path, "done\n")[0], 0)
        got = json.loads((self.budget / "sessions.json").read_text())["sessions"]
        self.assertEqual(got["s-child"]["depth"], 3)


class StartFixesTests(Repo):
    def setUp(self):
        super().setUp()
        self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "9", "--authorize",
                 "codex", "--authorize", "claude", "--apply")

    def test_4_a_task_named_wf_something_keeps_its_own_measurement_scope(self):
        self.config(policy="gate", profiles={"eco": {"max_tokens": 5}})
        self.usage("--measure", "codex", "--task", "wf-test", "--tokens", "9")
        code, out = self.cli("start", "wf-test", "codex", "do it", "--dry-run")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_tokens 5 crossed for codex", out)
        self.assertNotIn("unsupported", out)
        self.assertIn("measured wf-test codex: tokens 9", self.cli("usage", "--task", "wf-test")[1])

    def test_5_an_ordinary_task_named_like_a_workflow_scope_is_gated_on_its_measurement(self):
        self.config(policy="gate", profiles={"eco": {"max_tokens": 5}})
        self.usage("--measure", "codex", "--task", "wf-test-12345678", "--tokens", "9")
        shown = self.cli("usage", "--task", "wf-test-12345678")[1]
        self.assertIn("max_tokens: 5 (soft: codex 9 entered", shown)
        code, out = self.cli("start", "wf-test-12345678", "codex", "do it", "--dry-run")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_tokens 5 crossed for codex", out)
        self.assertNotIn("unsupported", out)

    def test_7_a_release_after_the_fallback_decision_stops_the_launch(self):
        self.owner("released", HANDOFF)
        real = wf._fallback_gate

        def then_an_unbound_release(*a, **kw):
            result = real(*a, **kw)
            self.owner("released", None)  # `aw release 22 --unbound`, between the read and the fence
            return result
        with mock.patch.object(wf, "_fallback_gate", then_an_unbound_release):
            code, out = self.cli("start", "22", "--kind", "feature")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("changed after the provider fallback was decided", out)
        self.assertEqual(self.launches(), [])

    def test_8_a_hash_issue_id_reads_the_record_the_fence_reads(self):
        self.owner("released", HANDOFF)
        code, out = self.cli("start", "#22", "--kind", "feature", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("--agent claude", out)

    def test_10_a_partial_update_keeps_each_metrics_value_and_label(self):
        self.config(policy="gate", profiles={"eco": {"max_tokens": 5, "max_requests": 9}})
        self.usage("--measure", "codex", "--task", "22", "--tokens", "9", "--estimated")
        self.assertEqual(self.cli("start", "22", "codex", "--dry-run")[0], wf.REFUSED)
        out = self.usage("--measure", "codex", "--task", "22", "--requests", "3")
        self.assertNotIn("dropped", out)
        (by_prov,) = json.loads((self.budget / "usage.json").read_text())["measured"].values()
        e = by_prov["codex"]
        self.assertEqual((e["tokens"], e["requests"]), (9, 3))
        self.assertEqual(e["sources"], {"tokens": "estimated", "requests": "reported"})
        code, out = self.cli("start", "22", "codex", "--dry-run")  # still gated on the tokens
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_tokens 5 crossed for codex (estimated: 9 entered", out)
        shown = self.cli("usage", "--task", "22")[1]
        self.assertIn("requests 3 (soft), tokens 9 (estimated)", shown)
        self.assertIn("max_requests: 9 (soft: codex 3 entered", shown)
        self.assertIn("max_tokens: 5 (estimated: codex 9 entered", shown)
        # a same-label update keeps its siblings, and replacing a value relabels only it
        self.usage("--measure", "codex", "--task", "22", "--cost", "1.5", "--estimated")
        self.usage("--measure", "codex", "--task", "22", "--tokens", "2")
        (by_prov,) = json.loads((self.budget / "usage.json").read_text())["measured"].values()
        e = by_prov["codex"]
        self.assertEqual((e["tokens"], e["requests"], e["cost"]), (2, 3, 1.5))
        self.assertEqual(e["sources"], {"tokens": "reported", "requests": "reported",
                                        "cost": "estimated"})

    def test_10_usage_for_a_task_reads_its_own_measurements(self):
        self.config(policy="gate", profiles={"eco": {"max_tokens": 5}})
        self.usage("--measure", "codex", "--task", "22", "--tokens", "9")
        out = self.cli("usage", "--task", "22")[1]
        self.assertIn("max_tokens: 5 (soft: codex 9 entered; policy gate)", out)
        self.assertNotIn("unsupported", out)
        # the launch gate refuses on the same value
        self.assertEqual(self.cli("start", "22", "codex", "--dry-run")[0], wf.REFUSED)


class SupervisedReviewTests(Repo):
    def test_5_a_supervised_review_is_budgeted_in_the_checkout_it_runs_in(self):
        other = self.tmp / "other"
        other.mkdir()
        tw.git(other, "init", "-q", "-b", "main")
        tw.git(other, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
               "commit", "-q", "--allow-empty", "-m", "init")
        show = (f'[ "$2" = show ] && {{ printf \'{{"result": {{"worktree": {{"path": "%s"}}}}}}\' '
                f'"{other}"; exit 0; }}')
        self.stub(f'printf "LAUNCH %s\\n" "$*" >> "{self.log}"', show=show)
        self.config(policy="gate", profiles={"eco": {"max_tokens": 5}})
        self.usage("--measure", "codex", "--task", "22", "--tokens", "9")  # this repository's 22
        self.env["ORCA_AGENT_SESSION_ID"] = "s-x"
        code, out = self.cli("review", "22", "codex")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_tokens 5 crossed for codex", out)
        self.assertEqual(self.launches(), [])
        # and the explicit current path always agreed
        code, out = self.cli("review", "22", "codex", "--worktree", f"path:{self.repo}")
        self.assertEqual(code, wf.REFUSED, out)


class LaunchFileTests(Repo):
    def switch(self):
        self.handed_off("22")
        return self.cli("switch", "22", "codex")

    def test_9_a_temp_file_failure_charges_nothing_and_leases_nothing(self):
        with mock.patch.object(wf.tempfile, "TemporaryFile", side_effect=OSError(24, "no fds")):
            code, out = self.switch()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("nothing was launched", out)
        self.assertEqual(self.launches(), [])
        led = self.budget / "ledgers"
        self.assertEqual(list(led.glob("*.json")) if led.exists() else [], [])
        common = wf._checkout(self.repo).common
        doc = wf._read_owner(wf._owner_file(Path(self.home), self.env, wf._owner_scope("22", common)))
        self.assertEqual(doc["current"]["status"], "released")  # no pending lease

    def test_9_the_reply_file_is_closed_when_orca_cannot_start(self):
        made = []
        real = wf.tempfile.TemporaryFile

        def spy(*a, **kw):
            f = real(*a, **kw)
            made.append(f)
            return f
        real_popen = subprocess.Popen

        def popen(argv, *a, **kw):  # a fenced launch runs orca under a holder process
            if isinstance(argv, list) and "-I" in argv:
                raise OSError("cannot exec")
            return real_popen(argv, *a, **kw)
        with mock.patch.object(wf.tempfile, "TemporaryFile", spy), \
                mock.patch.object(wf.subprocess, "Popen", popen):
            try:
                self.switch()
            except OSError:
                pass
        self.assertTrue(made)
        self.assertTrue(all(f.closed for f in made))


if __name__ == "__main__":
    unittest.main()
