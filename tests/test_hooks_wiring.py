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


if __name__ == "__main__":
    unittest.main()
