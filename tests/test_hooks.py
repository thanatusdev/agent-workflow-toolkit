"""Part 3 of #69: the standalone policy-hooks module."""
import json
import os
import shutil
import signal
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import wfhooks as h  # noqa: E402


def doc(**over):
    hook = {"name": "p", "event": "pre-launch", "argv": ["/usr/bin/true"]}
    hook.update(over)
    return {"version": 1, "hooks": [hook]}


class HookCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def script(self, body, mode=0o700, name="hook.py"):
        path = os.path.join(self.dir, name)
        with open(path, "w") as f:
            f.write(f"#!{sys.executable}\n{body}\n")
        os.chmod(path, mode)
        return path

    def run_hook(self, body, timeout=10, payload=None):
        path = self.script(body)
        hook = {"name": "p", "event": "pre-launch", "argv": [path], "timeout_seconds": timeout}
        return h.run(hook, payload or {"version": 1}, dict(os.environ), self.dir)


class VerdictTests(HookCase):
    def test_exit_codes(self):
        for code, verdict in ((0, "allow"), (1, "warn"), (2, "block"), (3, "block")):
            out = self.run_hook(f"import sys; print('said {code}'); sys.exit({code})")
            want = f"said {code}" if code < 3 else "unexpected exit code 3: said 3"
            self.assertEqual((out.verdict, out.code, out.line), (verdict, code, want))

    def test_signal_blocks(self):
        out = self.run_hook("import os, signal; os.kill(os.getpid(), signal.SIGKILL)")
        self.assertEqual(out.verdict, "block")
        self.assertIn("signal", out.line)

    def test_timeout_blocks_and_kills_grandchild(self):
        pidfile = os.path.join(self.dir, "gc.pid")
        body = (f"import os, time\npid = os.fork()\n"
                f"if pid == 0:\n    time.sleep(60)\n    os._exit(0)\n"
                f"open({pidfile!r}, 'w').write(str(pid))\ntime.sleep(60)")
        t0 = time.time()
        out = self.run_hook(body, timeout=1)
        self.assertLess(time.time() - t0, 8)
        self.assertEqual(out.verdict, "block")
        self.assertIn("timed out", out.line)
        with open(pidfile) as f:
            pid = int(f.read())
        for _ in range(50):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            self.fail("grandchild still alive")

    def test_missing_nonexec_worldwritable_argv0(self):
        hook = {"name": "p", "event": "pre-launch", "timeout_seconds": 5}
        miss = h.run(dict(hook, argv=[os.path.join(self.dir, "nope")]), {}, {}, self.dir)
        self.assertEqual(miss.verdict, "block")
        self.assertIn("cannot be run", miss.line)
        noexec = self.script("pass", mode=0o600, name="a.py")
        self.assertIn("not executable", h.run(dict(hook, argv=[noexec]), {}, {}, self.dir).line)
        ww = self.script("pass", mode=0o777, name="b.py")
        os.chmod(ww, 0o777)
        out = h.run(dict(hook, argv=[ww]), {}, {}, self.dir)
        self.assertEqual(out.verdict, "block")
        self.assertIn("writable", out.line)

    def test_payload_and_env(self):
        body = ("import json, os, sys\nd = json.load(sys.stdin)\n"
                "print(d['event'], os.environ['AW_HOOK_EVENT'], os.getcwd() == "
                f"os.path.realpath({self.dir!r}))")
        out = self.run_hook(body, payload={"version": 1, "event": "pre-launch"})
        self.assertEqual(out.line, "pre-launch pre-launch True")

    def test_ansi_escaped_and_output_bounded(self):
        out = self.run_hook("print('\\x1b[31mred\\x1b[0m')")
        self.assertEqual(out.line, "\\x1b[31mred\\x1b[0m")
        big = self.run_hook("import sys; sys.stdout.write('x' * 300 + '\\n' + 'y' * (1 << 20))")
        self.assertEqual(big.verdict, "allow")
        self.assertLessEqual(len(big.line), h.LINE_CHARS)
        out = self.run_hook("import sys; sys.stdout.write('first\\n' + 'z' * (1 << 20))")
        self.assertNotIn("first", out.line)  # only the 4 KiB tail is read

    def test_popen_shell_false_list(self):
        path = self.script("pass")
        hook = {"name": "p", "event": "pre-launch", "argv": [path], "timeout_seconds": 5}
        real = h.subprocess.Popen
        with mock.patch.object(h.subprocess, "Popen", side_effect=real) as spy:
            h.run(hook, {}, dict(os.environ), self.dir)
        args, kwargs = spy.call_args
        self.assertIs(kwargs["shell"], False)
        self.assertIsInstance(args[0], list)
        self.assertTrue(kwargs["start_new_session"])

    def test_describe_dry(self):
        line = h.describe_dry({"name": "p", "event": "pre-launch", "timeout_seconds": 7,
                               "argv": ["/opt/x y/pol", "a b", "\x1b[1m"]})
        self.assertEqual(line, "policy hook pre-launch p: would run '/opt/x y/pol' 'a b' "
                               "'\\x1b[1m' (timeout 7s); not run in a dry run")


class ReviewRegressionTests(HookCase):
    def test_timeout_covers_a_payload_the_hook_never_reads(self):
        big = {"version": 1, "model": "m" * 100000}
        t = time.time()
        out = self.run_hook("import time; time.sleep(2.5)", timeout=1, payload=big)
        self.assertEqual(out.verdict, "block")
        self.assertIn("timed out", out.line)
        self.assertLess(time.time() - t, 2.4)

    def test_interrupt_kills_the_hook_group(self):
        path = self.script("import time; time.sleep(30)")
        hook = {"name": "p", "event": "pre-launch", "argv": [path], "timeout_seconds": 60}
        seen = []
        real = h._kill_group
        h._kill_group = lambda proc: (seen.append(proc), real(proc))[1]
        self.addCleanup(setattr, h, "_kill_group", real)
        import subprocess
        real_wait = subprocess.Popen.wait

        def wait(self, timeout=None):
            if timeout == 60:  # the hook's own wait: Ctrl-C arrives here
                raise KeyboardInterrupt
            return real_wait(self, timeout)

        with mock.patch("subprocess.Popen.wait", wait):
            with self.assertRaises(KeyboardInterrupt):
                h.run(hook, {"version": 1}, dict(os.environ), self.dir)
        self.assertEqual(len(seen), 1)
        self.assertIsNotNone(seen[0].poll())  # reaped: the process is gone

    def test_dry_run_line_redacts_secret_shaped_arguments(self):
        secrets = ["hunter2", "s3cr3tvalue", "ghp_" + "a" * 36, "x" * 40]
        hook = {"name": "p", "event": "pre-launch", "timeout_seconds": 10,
                "argv": ["/opt/policy", "--token=hunter2", "--password", "s3cr3tvalue",
                         "ghp_" + "a" * 36, "--mode=strict", "API_KEY=" + "x" * 40, "plain"]}
        line = h.describe_dry(hook)
        for sec in secrets:
            self.assertNotIn(sec, line)
        for keep in ("/opt/policy", "[redacted]", "--mode=strict", "plain"):
            self.assertIn(keep, line)

    def test_no_part_of_a_secret_shaped_argument_is_printed(self):
        secrets = ["A" * 30 + "==", "A" * 12 + "pwd" + "B" * 15 + "==",
                   "A" * 20 + "pwd" + "B" * 19 + "==", "C" * 32, "C" * 31 + "==",
                   "D" * 40, "--token=" + "E" * 9, "API_KEY=" + "F" * 12, "--x=" + "G" * 40 + "==",
                   "K=" + "A" * 20 + "pwd" + "B" * 19, "name=" + "H" * 30 + "==", "ghp_" + "I" * 36]
        line = h.describe_dry({"name": "p", "event": "pre-launch", "timeout_seconds": 10,
                               "argv": ["/opt/policy", *secrets, "--mode=strict", "plain",
                                        "Z" * 30 + "="]})  # 31 characters: under the limit
        for sec in secrets:
            for i in range(len(sec) - 7):
                self.assertNotIn(sec[i:i + 8], line, sec)
        self.assertEqual(line.count("[redacted]"), len(secrets))
        for keep in ("/opt/policy", "--mode=strict", "plain", "Z" * 30 + "="):
            self.assertIn(keep, line)

    def test_a_value_after_a_separate_secret_flag_is_redacted(self):
        line = h.describe_dry({"name": "p", "event": "pre-launch", "timeout_seconds": 10,
                               "argv": ["/opt/policy", "--password", "hunter2xyz", "next"]})
        self.assertNotIn("hunter2", line)
        self.assertIn("--password", line)
        self.assertIn("next", line)

    def test_a_secret_flag_after_a_flag_with_auth_in_its_value_still_hides_its_value(self):
        for argv, secrets in ((["--mode=auth", "--password", "fixture", "next"], ["fixture"]),
                              (["--password", "--token", "fixture1", "next"], ["fixture1"]),
                              (["--password", "fixture2", "--token", "fixture3", "next"],
                               ["fixture2", "fixture3"])):
            line = h.describe_dry({"name": "p", "event": "pre-launch", "timeout_seconds": 10,
                                   "argv": ["/opt/policy", *argv]})
            for sec in secrets:
                self.assertNotIn(sec, line)
            self.assertIn("--mode=auth" if "--mode=auth" in argv else "next", line)
            self.assertTrue(line.split("would run ")[1].split(" (timeout")[0].endswith("next"))

    def test_names_refuse_a_trailing_newline(self):
        doc = {"version": 1, "hooks": [{"name": "pol\n", "event": "pre-launch",
                                        "argv": ["/opt/policy"]}]}
        with self.assertRaises(h.HookError):
            h.validate(doc, "f")


class ValidateTests(unittest.TestCase):
    def refuse(self, d, needle):
        with self.assertRaises(h.HookError) as cm:
            h.validate(d, "/cfg/hooks.json")
        self.assertIn("/cfg/hooks.json", str(cm.exception))
        self.assertIn(needle, str(cm.exception))

    def test_valid_default_timeout(self):
        self.assertEqual(h.validate(doc(), "p")[0]["timeout_seconds"], 10)
        self.assertEqual(h.validate({"version": 1, "hooks": []}, "p"), [])

    def test_refusals(self):
        self.refuse(doc(argv=["bin/x"]), "argv[0]")
        self.refuse(doc(argv=["/bin/sh", "-c", "x"]), "argv[0]")
        self.refuse(doc(argv=["/usr/bin/env", "x"]), "argv[0]")
        self.refuse(doc(event="pre-merge"), "event")
        self.refuse(doc(timeout_seconds=0), "timeout_seconds")
        self.refuse(doc(timeout_seconds=121), "timeout_seconds")
        self.refuse(doc(argv="/usr/bin/true"), "argv")
        self.refuse(doc(argv=["/usr/bin/true", "a\0b"]), "argv[1]")
        self.refuse(doc(argv=["/usr/bin/true", ""]), "argv[1]")
        self.refuse(doc(extra=1), "extra")
        self.refuse(doc(name="Bad Name"), "name")
        self.refuse({"version": 2, "hooks": []}, "version")
        self.refuse({"version": 1, "hooks": [], "x": 1}, "x")
        d = doc()
        d["hooks"].append(dict(d["hooks"][0]))
        self.refuse(d, "duplicate")
        d = {"version": 1, "hooks": [dict(doc()["hooks"][0], name=f"h{i}") for i in range(17)]}
        self.refuse(d, "at most")


class LoadTests(HookCase):
    def write(self, text, mode=0o600):
        path = os.path.join(self.dir, "hooks.json")
        with open(path, "w") as f:
            f.write(text)
        os.chmod(path, mode)
        return path

    def test_missing_is_none(self):
        self.assertIsNone(h.load(os.path.join(self.dir, "hooks.json")))

    def test_valid(self):
        path = self.write(json.dumps(doc()))
        self.assertEqual(h.load(path)[0]["name"], "p")

    def test_refusals(self):
        with self.assertRaises(h.HookError):
            h.load(self.write(json.dumps(doc()), mode=0o660))
        with self.assertRaises(h.HookError):
            h.load(self.write(json.dumps(doc()), mode=0o602))
        with self.assertRaises(h.HookError):
            h.load(self.write('{"version": 1, "hooks": [], "hooks": []}'))
        with self.assertRaises(h.HookError):
            h.load(self.write("x" * (h.MAX_FILE_BYTES + 1)))

    def test_foreign_owner(self):
        path = self.write(json.dumps(doc()))
        real = os.fstat(os.open(path, os.O_RDONLY))
        fake = mock.Mock(st_mode=real.st_mode, st_size=real.st_size, st_uid=real.st_uid + 1)
        with mock.patch.object(h.os, "fstat", return_value=fake):
            with self.assertRaises(h.HookError) as cm:
                h.load(path)
        self.assertIn("owned", str(cm.exception))

    def test_symlink_and_directory(self):
        real = self.write(json.dumps(doc()))
        link = os.path.join(self.dir, "link.json")
        os.symlink(real, link)
        with self.assertRaises(h.HookError):
            h.load(link)
        with self.assertRaises(h.HookError):
            h.load(self.dir)


if __name__ == "__main__":
    unittest.main()
