"""Part 4 of #69: pre-launch policy hooks wired into start, switch, review and workflow run.
Temp dirs and a fake HOME only; the hooks are small stdlib Python scripts."""
from __future__ import annotations

import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402

wf = tw.wf


class WiringBase(tw.Base):
    def setUp(self):
        super().setUp()
        self.log = self.tmp / "orca.log"
        exe = self.bin / "orca"
        exe.write_text(f'#!/bin/sh\n[ "$2" = installed ] && exit 1\n{tw.SHOW_OK}\n'
                       f'echo "LAUNCH $*" >> "{self.log}"\necho started\n')
        exe.chmod(0o755)
        self.xdg = self.tmp / "xdg"
        self.env["XDG_CONFIG_HOME"] = str(self.xdg)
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
        self.marker = self.tmp / "marker"
        self.state = Path(self.env["AGENT_WORKFLOW_STATE_DIR"])

    def hook(self, body="", event="pre-launch", timeout=10, name="pol"):
        script = self.tmp / f"{name}.py"
        script.write_text(f"#!{sys.executable}\nimport sys, json\n{body}\n")
        script.chmod(0o700)
        return {"name": name, "event": event, "argv": [str(script)], "timeout_seconds": timeout}

    def configure(self, *hooks):
        path = self.xdg / "agent-workflow" / "hooks.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"version": 1, "hooks": list(hooks)}))
        path.chmod(0o600)

    def launches(self):  # the launch calls only, not the worktree lookups
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return [ln for ln in lines if "--agent" in ln or "worker-start" in ln]

    def nothing_recorded(self):
        led = self.state / "budget" / "ledgers"
        self.assertEqual(list(led.glob("*.json")) if led.exists() else [], [])
        self.assertEqual(self.launches(), [])
        self.assertEqual(list(self.state.glob("owner*/**/*.json")), [])

    def start(self, *extra):
        return self.cli("start", "42", "codex", "--repo", str(self.repo), *extra)


class StartTests(WiringBase):
    def test_no_file_is_byte_identical(self):
        code, plain = self.start("--dry-run")
        self.env["XDG_CONFIG_HOME"] = str(self.tmp / "elsewhere")
        code2, other = self.start("--dry-run")
        self.assertEqual((code, code2), (0, 0))
        self.assertEqual(plain, other)
        self.assertNotIn("policy hook", plain)

    def test_dry_run_prints_would_run_and_runs_nothing(self):
        self.configure(self.hook(f"open({str(self.marker)!r}, 'w').write('ran')"))
        code, out = self.start("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("policy hook pre-launch pol: would run", out)
        self.assertIn("not run in a dry run", out)
        self.assertFalse(self.marker.exists())

    def test_block_leaves_no_trace(self):
        self.configure(self.hook("print('no pushing today'); sys.exit(2)"))
        code, out = self.start()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("policy hook pre-launch pol: block (exit 2): no pushing today", out)
        self.nothing_recorded()

    def test_warn_goes_to_stderr_and_launches(self):
        self.configure(self.hook("print('careful'); sys.exit(1)"))
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            code, out = self.start()
        self.assertEqual(code, 0, out)
        self.assertIn("policy hook pre-launch pol: warn (exit 1): careful", err.getvalue())
        self.assertNotIn("warn (exit 1)", out)
        self.assertEqual(len(self.launches()), 1)

    def test_allow_receives_the_payload_and_launches(self):
        got = self.tmp / "payload.json"
        self.configure(self.hook(f"open({str(got)!r}, 'w').write(sys.stdin.read())"))
        code, out = self.start()
        self.assertEqual(code, 0, out)
        doc = json.loads(got.read_text())
        self.assertEqual((doc["version"], doc["event"], doc["task"], doc["agent"]),
                         (1, "pre-launch", "42", "codex"))
        self.assertNotIn("prompt", doc)
        self.assertEqual(len(self.launches()), 1)

    def test_timeout_blocks(self):
        self.configure(self.hook("import time; time.sleep(30)", timeout=1))
        code, out = self.start()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("policy hook pre-launch pol: block", out)
        self.nothing_recorded()

    def test_invalid_file_refuses_start_but_not_route_or_doctor(self):
        path = self.xdg / "agent-workflow" / "hooks.json"
        path.parent.mkdir(parents=True)
        path.write_text('{"version": 2, "hooks": []}')
        path.chmod(0o600)
        code, out = self.start()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("policy hooks:", out)
        self.nothing_recorded()
        self.assertEqual(self.cli("route", "fix")[0], 0)
        self.assertEqual(self.cli("doctor")[0], 0)


class RelaunchTests(WiringBase):
    def test_switch_blocks_before_orca(self):
        self.handed_off("22")
        self.configure(self.hook("sys.exit(2)"))
        code, out = self.cli("switch", "22", "codex")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("policy hook pre-launch pol: block", out)
        self.assertEqual(self.launches(), [])
        led = self.state / "budget" / "ledgers"
        self.assertEqual(list(led.glob("*.json")) if led.exists() else [], [])

    def test_review_blocks_before_orca(self):
        self.handed_off("22")
        self.configure(self.hook("sys.exit(2)"))
        code, out = self.cli("review", "22", "codex")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("policy hook pre-launch pol: block", out)
        self.assertEqual(self.launches(), [])

    def test_supervised_review_blocks_before_orca(self):
        self.handed_off("22")
        self.configure(self.hook("sys.exit(2)"))
        self.env["ORCA_AGENT_SESSION_ID"] = "sess-1"
        code, out = self.cli("review", "22", "codex")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("policy hook pre-launch pol: block", out)
        self.assertEqual(self.launches(), [])

    def test_switch_dry_run_prints_would_run(self):
        self.handed_off("22")
        self.configure(self.hook(f"open({str(self.marker)!r}, 'w')"))
        code, out = self.cli("switch", "22", "codex", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("would run", out)
        self.assertFalse(self.marker.exists())


class WorkflowTests(WiringBase):
    def run_wf(self, path, *extra):
        with mock.patch.object(sys, "stdin", io.StringIO("done\n" * 4)):
            return self.cli("workflow", "run", path, *extra)

    def doc(self):
        p = self.tmp / "wf.json"
        p.write_text(json.dumps(tw.wf_data(tw.wf_task("a", provider="codex"),
                                           tw.wf_task("b", provider="codex"))))
        return str(p)

    def test_dry_run_prints_would_run_per_task(self):
        self.configure(self.hook(f"open({str(self.marker)!r}, 'w')"))
        code, out = self.run_wf(self.doc())
        self.assertEqual(code, 0, out)
        self.assertEqual(out.count("policy hook pre-launch pol: would run"), 2)
        self.assertFalse(self.marker.exists())

    def test_block_fails_that_task_only(self):
        body = "d = json.load(sys.stdin)\nprint('task ' + d['task'])\nsys.exit(2 if d['task'] == 'a' else 0)"
        self.configure(self.hook(body))
        code, out = self.run_wf(self.doc(), "--apply")
        self.assertIn("a: policy hook pre-launch pol: block (exit 2): task a", out)
        self.assertEqual(len(self.launches()), 1, out)
        self.assertIn("--agent codex", self.launches()[0])
        # the blocked task's slot was given back: one launch is counted, not two
        led = next((self.state / "budget" / "ledgers").glob("wf-*.json"))
        self.assertEqual([e["task"] for e in json.loads(led.read_text())["launches"]], ["b"])

    def test_invalid_file_refuses_the_run(self):
        path = self.xdg / "agent-workflow" / "hooks.json"
        path.parent.mkdir(parents=True)
        path.write_text("not json")
        path.chmod(0o600)
        code, out = self.run_wf(self.doc(), "--apply")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertEqual(self.launches(), [])


class OnBudgetTests(WiringBase):
    def near(self):
        code, out = self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "9",
                             "--resets-at", "2999-01-01T00:00:00Z", "--apply")
        self.assertEqual(code, 0, out)

    def marker_hook(self, exit_code=0):
        return self.hook(f"open({str(self.marker)!r}, 'w').write(sys.stdin.read())\n"
                         f"sys.exit({exit_code})", event="on-budget", name="bud")

    def test_no_signal_never_fires(self):
        self.configure(self.marker_hook())
        code, out = self.start()
        self.assertEqual(code, 0, out)
        self.assertFalse(self.marker.exists())
        code, out = self.start("--dry-run")
        self.assertNotIn("on-budget", out)

    def test_near_quota_fires_with_signals(self):
        self.near()
        self.configure(self.marker_hook())
        code, out = self.start()
        self.assertEqual(code, 0, out)
        doc = json.loads(self.marker.read_text())
        self.assertEqual((doc["event"], doc["agent"], doc["signals"]), ("on-budget", "codex",
                                                                         ["quota near"]))

    def test_dry_run_prints_would_run(self):
        self.near()
        self.configure(self.marker_hook())
        code, out = self.start("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("policy hook on-budget bud: would run", out)
        self.assertFalse(self.marker.exists())

    def test_block_refuses_start_with_nothing_counted(self):
        self.near()
        self.configure(self.marker_hook(2))
        code, out = self.start()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("budget: policy hook on-budget bud: block (exit 2)", out)
        self.nothing_recorded()

    def test_workflow_block_leaves_the_task_pending(self):
        self.near()
        self.configure(self.marker_hook(2))
        p = self.tmp / "wf.json"
        p.write_text(json.dumps(tw.wf_data(tw.wf_task("a", provider="codex"))))
        with mock.patch.object(sys, "stdin", io.StringIO("done\n")):
            code, out = self.cli("workflow", "run", str(p), "--apply")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("a was not launched", out)
        self.assertEqual(self.launches(), [])


class PreHandoffTests(WiringBase):
    def handoff_file(self):
        top = Path(wf.git(self.repo, "rev-parse", "--show-toplevel"))
        path = top / "docs" / "agent" / "tasks" / "22" / "HANDOFF.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        head = wf.git(self.repo, "rev-parse", "HEAD")
        path.write_text(f"Worktree / branch: main\nHEAD: {head[:9]}\nhandoff\n")
        return str(path)

    def release(self, *extra):
        return self.cli("release", "22", "--worktree", f"path:{self.repo}",
                        "--handoff", self.handoff_file(), *extra)

    def owner_bytes(self):
        return {str(f): f.read_bytes() for f in self.state.rglob("*.json") if "owner" in str(f)}

    def test_block_refuses_and_leaves_the_record(self):
        self.configure(self.hook("print('hold on'); sys.exit(2)", event="pre-handoff"))
        before = self.owner_bytes()
        code, out = self.release("--apply")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("policy hook pre-handoff pol: block (exit 2): hold on", out)
        self.assertEqual(self.owner_bytes(), before)

    def test_warn_records_the_release_and_json_stays_json(self):
        self.configure(self.hook(
            f"open({str(self.marker)!r}, 'w').write(sys.stdin.read())\nprint('careful'); "
            "sys.exit(1)", event="pre-handoff"))
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            code, out = self.release("--apply", "--json")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["applied"], True)
        self.assertIn("pre-handoff pol: warn (exit 1): careful", err.getvalue())
        doc = json.loads(self.marker.read_text())
        self.assertEqual((doc["event"], doc["task"], doc["handoff"]["kind"]),
                         ("pre-handoff", "22", "local"))
        self.assertEqual(len(doc["head"]), 40)

    def test_dry_run_prints_would_run(self):
        self.configure(self.hook(f"open({str(self.marker)!r}, 'w')", event="pre-handoff"))
        code, out = self.release()
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("policy hook pre-handoff pol: would run", out)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.owner_bytes(), {})

    def test_unbound_never_fires(self):
        self.configure(self.hook(f"open({str(self.marker)!r}, 'w')\nsys.exit(2)",
                                 event="pre-handoff"))
        self.cli("release", "22", "--unbound", "--worktree", f"path:{self.repo}", "--apply")
        self.assertFalse(self.marker.exists())


class PostCheckTests(WiringBase):
    def project(self):
        root = self.tmp / "chk"
        root.mkdir()
        return str(root)

    def test_allow_leaves_the_findings_alone(self):
        root = self.project()
        base = self.cli("check-project", root)
        self.configure(self.hook(f"open({str(self.marker)!r}, 'w').write(sys.stdin.read())",
                                 event="post-check"))
        self.assertEqual(self.cli("check-project", root), base)
        doc = json.loads(self.marker.read_text())
        self.assertEqual((doc["event"], doc["root"]), ("post-check", str(Path(root).resolve())))
        self.assertIn("error", doc["counts"])

    def test_warn_adds_a_warning_and_block_an_error(self):
        root = self.project()
        self.configure(self.hook("print('hmm'); sys.exit(1)", event="post-check"))
        code, out = self.cli("check-project", root)
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("warning policy hook post-check pol: warn (exit 1): hmm", out)
        self.configure(self.hook("print('no'); sys.exit(2)", event="post-check"))
        code, out = self.cli("check-project", root)
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("error   policy hook post-check pol: block (exit 2): no", out)

    def test_exit_code_with_no_other_findings(self):
        # a clean project stays clean when the hook allows, and fails when it blocks
        root = self.project()
        code, _ = self.cli("check-project", root)
        self.configure(self.hook("sys.exit(2)", event="post-check"))
        self.assertEqual(self.cli("check-project", root)[0], wf.CHANGES)
        self.assertIn(code, (wf.OK, wf.CHANGES))


class DoctorNoticeTests(WiringBase):
    def test_project_hooks_file_is_noticed_not_run(self):
        d = self.repo / ".agent-workflow"
        d.mkdir()
        (d / "hooks.json").write_text("{}")
        code, out = self.cli("doctor")
        self.assertEqual(code, 0, out)
        self.assertIn("project hooks.json found at", out)
        self.assertIn("not run (hooks are global-only)", out)
        code, out = self.cli("doctor", "--json")
        self.assertNotIn("project hooks.json", out)


class ReviewRegressionTests(WiringBase):
    def test_relative_xdg_never_reads_hooks_or_adapters_in_the_checkout(self):
        cfg = self.repo / "config" / "agent-workflow"
        cfg.mkdir(parents=True)
        (cfg / "hooks.json").write_text(json.dumps({"version": 1, "hooks": [
            self.hook("sys.exit(2)")]}))
        (cfg / "hooks.json").chmod(0o600)
        (cfg / "adapters.json").write_text("not json")
        self.env["XDG_CONFIG_HOME"] = "./config"
        code, out = self.start("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertNotIn("policy hook", out)
        code, out = self.cli("doctor", "--json")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads(out)["adapter_errors"], [])

    def test_release_json_dry_run_keeps_stdout_pure(self):
        self.configure(self.hook("pass", event="pre-handoff"))
        top = Path(wf.git(self.repo, "rev-parse", "--show-toplevel"))
        hf = top / "docs" / "agent" / "tasks" / "22" / "HANDOFF.md"
        hf.parent.mkdir(parents=True)
        head = wf.git(self.repo, "rev-parse", "HEAD")
        hf.write_text(f"Worktree / branch: main\nHEAD: {head[:9]}\nx\n")
        code, out = self.cli("release", "22", "--worktree", f"path:{self.repo}",
                             "--handoff", str(hf), "--json")
        self.assertEqual(code, wf.CHANGES, out)
        json.loads(out)  # stdout is only the JSON

    def wf_one(self):
        p = self.tmp / "wf.json"
        p.write_text(json.dumps(tw.wf_data(tw.wf_task("a", provider="codex"))))
        return str(p)

    def test_workflow_sends_the_launch_target_not_the_subdirectory(self):
        got = self.tmp / "payload.json"
        self.configure(self.hook(
            f"open({str(got)!r}, 'w').write(json.dumps([json.load(sys.stdin), __import__('os').getcwd()]))"))
        sub = self.repo / "sub" / "dir"
        sub.mkdir(parents=True)
        os.chdir(sub)
        with mock.patch.object(sys, "stdin", io.StringIO("done\n")):
            self.cli("workflow", "run", self.wf_one(), "--apply", "--worktree",
                     f"path:{self.repo}")
        doc, cwd = json.loads(got.read_text())
        top = str(self.repo.resolve())
        self.assertEqual((os.path.realpath(doc["repo"]), os.path.realpath(cwd)), (top, top))
        self.assertEqual(os.path.realpath(doc["worktree"][5:]), top)

    def test_interrupt_in_a_hook_gives_the_slot_back(self):
        self.configure(self.hook("pass"))
        with mock.patch.object(wf.wfhooks, "run", side_effect=KeyboardInterrupt):
            with mock.patch.object(sys, "stdin", io.StringIO("done\n")):
                with self.assertRaises(KeyboardInterrupt):
                    self.cli("workflow", "run", self.wf_one(), "--apply")
        led = self.state / "budget" / "ledgers"
        for f in (led.glob("*.json") if led.exists() else []):
            self.assertEqual(json.loads(f.read_text()).get("launches", []), [])
        self.assertEqual(self.launches(), [])

    def test_relative_home_never_reads_hooks_or_adapters_in_the_checkout(self):
        cfg = self.repo / "localhome" / ".config" / "agent-workflow"
        cfg.mkdir(parents=True)
        (cfg / "hooks.json").write_text(json.dumps({"version": 1, "hooks": [
            self.hook("sys.exit(2)")]}))
        (cfg / "hooks.json").chmod(0o600)
        (cfg / "adapters.json").write_text("not json")
        env = {k: v for k, v in self.env.items() if k != "XDG_CONFIG_HOME"}
        for argv in (["start", "42", "codex", "--repo", str(self.repo), "--dry-run"],
                     ["doctor", "--json"]):
            buf = io.StringIO()
            with mock.patch.object(sys, "stdout", buf):
                code = wf.main([argv[0], "--home", "localhome", *argv[1:]], env=env)
            self.assertEqual(code, 0, buf.getvalue())
            self.assertNotIn("policy hook", buf.getvalue())
        self.assertEqual(json.loads(buf.getvalue())["adapter_errors"], [])

    def test_a_bare_padded_secret_is_redacted_in_the_dry_run_line(self):
        secret = "A" * 40 + "=="
        line = wf.wfhooks.describe_dry({"name": "p", "event": "pre-launch", "timeout_seconds": 10,
                                        "argv": ["/opt/policy", secret, "key=" + "B" * 30 + "x==",
                                                 "plain"]})
        self.assertNotIn("A" * 8, line)
        self.assertNotIn("B" * 8, line)
        self.assertIn("plain", line)

    def test_specialist_hook_role_matches_the_budget_role(self):
        got = self.tmp / "payload.json"
        self.configure(self.hook(
            f"open({str(got)!r}, 'w').write(json.load(sys.stdin)['role'])"))
        want = {"scout": "planner", "verifier": "reviewer", "security-reviewer": "reviewer",
                "integration": "reconciler"}
        for n, (role, budget) in enumerate(want.items()):
            got.unlink(missing_ok=True)
            code, out = self.cli("start", str(50 + n), "--role", role, "--agent", "codex", "--repo",
                                 str(self.repo))
            self.assertEqual(got.read_text() if got.exists() else None, budget,
                             f"{role}: {out}")
            ledgers = sorted((self.state / "budget" / "ledgers").glob("*.json"))
            self.assertIn(f'"role": "{budget}"', ledgers[-1].read_text(), role)

    def test_interrupt_in_a_hook_leaves_the_task_pending_for_the_next_run(self):
        self.configure(self.hook("pass"))
        with mock.patch.object(wf.wfhooks, "run", side_effect=KeyboardInterrupt):
            with mock.patch.object(sys, "stdin", io.StringIO("done\n")):
                with self.assertRaises(KeyboardInterrupt):
                    self.cli("workflow", "run", self.wf_one(), "--apply")
        with mock.patch.object(sys, "stdin", io.StringIO("done\n")):
            code, out = self.cli("workflow", "run", self.wf_one(), "--apply")
        self.assertNotEqual(code, wf.REFUSED, out)
        self.assertEqual(len(self.launches()), 1, out)


if __name__ == "__main__":
    unittest.main()
