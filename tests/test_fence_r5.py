"""Review round 4 of issue #59: regression tests, one class per finding. Temp dirs, a fake HOME
and a fake orca only."""
from __future__ import annotations

import contextlib
import io
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fence as tf  # noqa: E402
import test_workflow as tw  # noqa: E402

wf = tw.wf


class SubmoduleVerifyTests(tf.FenceBase):
    """Finding 1 (P0): `workflow run` verification never lets git open a populated submodule."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home),
                                               "XDG_CONFIG_HOME": str(self.tmp / "xdg")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.marker = self.tmp / "ran"
        self.tool = self.tmp / "tool.sh"  # marks, then behaves like cat
        self.tool.write_text(f'#!/bin/sh\ntouch "{self.marker}"\ncat\n')
        self.tool.chmod(0o755)
        self.sub = self.tmp / "subsrc"
        self.sub.mkdir()
        tw.git(self.sub, "init", "-q", "-b", "main")
        (self.sub / "a.txt").write_text("one\n")
        (self.sub / ".gitattributes").write_text("a.txt filter=mk\n")
        tw.git(self.sub, "add", "-A")
        tw.git(self.sub, "commit", "-q", "-m", "s")

    def add_submodule(self, populated=True):
        tw.git(self.root, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
               str(self.sub), "sub")
        tw.git(self.root, "commit", "-q", "-m", "sub")
        if not populated:
            tw.git(self.root, "submodule", "deinit", "-q", "--all")
            self.assertEqual(list((self.root / "sub").iterdir()), [])

    def verify(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            res = wf._verify_done({"id": "a"}, wf.git(self.root, "rev-parse", "HEAD"),
                                  f"path:{self.root}", self.env)
        return res, out.getvalue()

    def test_a_submodules_local_filter_is_never_run_by_verification(self):
        """The review's reproduction: only the submodule's own config names the filter."""
        self.add_submodule()
        tw.git(self.root / "sub", "config", "filter.mk.clean", str(self.tool))
        (self.root / "sub" / "a.txt").write_text("two\n")  # dirty inside the submodule
        res, out = self.verify()
        self.assertFalse(self.marker.exists(), out)
        self.assertFalse(res["ok"])
        self.assertIn("populated submodule", " ".join(res["reasons"]))
        self.assertIn("sub", " ".join(res["reasons"]))

    def test_a_clean_populated_submodule_is_refused_not_trusted(self):
        self.add_submodule()
        res, _ = self.verify()
        self.assertFalse(res["ok"])
        self.assertIn("populated submodule", " ".join(res["reasons"]))

    def test_a_moved_populated_submodule_is_refused(self):
        self.add_submodule()
        sub = self.root / "sub"
        (sub / "b.txt").write_text("x\n")
        tw.git(sub, "add", "-A")
        tw.git(sub, "commit", "-q", "-m", "moved")
        res, _ = self.verify()
        self.assertFalse(res["ok"])
        self.assertIn("populated submodule", " ".join(res["reasons"]))

    def test_a_submodule_that_is_not_initialized_still_verifies(self):
        self.add_submodule(populated=False)
        res, out = self.verify()
        self.assertTrue(res["ok"], out)

    def test_a_submodule_populated_during_the_checks_fails_before_the_second_status(self):
        self.add_submodule(populated=False)

        def checks(*a, **k):
            tw.git(self.root, "-c", "protocol.file.allow=always", "submodule", "update",
                   "--init", "-q")
            tw.git(self.root / "sub", "config", "filter.mk.clean", str(self.tool))
            (self.root / "sub" / "a.txt").write_text("two\n")
            return {"results": [], "reasons": []}
        with mock.patch.object(wf.wfgraph.verify, "complete", side_effect=checks):
            res, out = self.verify()
        self.assertFalse(self.marker.exists(), out)
        self.assertFalse(res["ok"])
        self.assertIn("populated submodule", " ".join(res["reasons"]))

    def test_a_subdirectory_selector_sees_the_submodules_of_the_whole_checkout(self):
        self.add_submodule()
        (self.root / "d").mkdir()
        with contextlib.redirect_stdout(io.StringIO()):
            res = wf._verify_done({"id": "a"}, wf.git(self.root, "rev-parse", "HEAD"),
                                  f"path:{self.root / 'd'}", self.env)
        self.assertFalse(res["ok"])
        self.assertIn("populated submodule", " ".join(res["reasons"]))


class DeadAwHolderTests(unittest.TestCase):
    """Finding 2 (P1): aw dies after spawning the launch holder and before the holder's startup
    acknowledgement; the holder must still wait for orca and keep the lock. Real processes."""

    # aw's side only: the pipe's read end is closed before the holder is spawned (so the
    # acknowledgement always meets a closed pipe), and aw is killed as Popen returns
    HARNESS = (
        "import fcntl, os, signal, subprocess, sys\n"
        "sys.path.insert(0, %r)\n"
        "import workflow as wf\n"
        "pipes, real_pipe, real_popen = [], os.pipe, subprocess.Popen\n"
        "def pipe():\n"
        "    r, w = real_pipe(); pipes.append(r); return r, w\n"
        "def popen(*a, **k):\n"
        "    if k.get('pass_fds'):\n"
        "        os.close(pipes[0])\n"
        "        p = real_popen(*a, **k)\n"
        "        os.kill(os.getpid(), signal.SIGKILL)\n"
        "    return real_popen(*a, **k)\n"
        "os.pipe, subprocess.Popen = pipe, popen\n"
        "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "wf._run_held(sys.argv[2], sys.argv[3:], dict(os.environ), fd)\n") % str(
            Path(wf.__file__).resolve().parent)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aw-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.owner, self.lock = self.tmp / "t.json", self.tmp / "t.launch"
        self.gate, self.done, self.pid = self.tmp / "gate", self.tmp / "done", self.tmp / "pid"
        orca = self.tmp / "fake-orca"
        orca.write_text(f'#!/bin/sh\necho $$ > "{self.pid}"\n'
                        f'while [ ! -e "{self.gate}" ]; do sleep 0.05; done\ntouch "{self.done}"\n')
        orca.chmod(0o755)
        self.orca = str(orca)
        self.addCleanup(self.reap)

    def reap(self):
        self.gate.touch()  # no orca outlives the test
        end = time.time() + 10
        while time.time() < end and wf._launch_busy(self.owner):
            time.sleep(0.05)

    def wait_for(self, cond, what, seconds=20):
        end = time.time() + seconds
        while time.time() < end:
            if cond():
                return
            time.sleep(0.05)
        self.fail(f"timed out waiting for {what}")

    def test_the_holder_keeps_the_lock_while_orca_runs_though_aw_died_unacknowledged(self):
        aw = subprocess.run([sys.executable, "-c", self.HARNESS, str(self.lock), self.orca],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
        self.assertEqual(aw.returncode, -signal.SIGKILL)
        self.wait_for(self.pid.exists, "orca to start")
        time.sleep(1.0)  # the holder has had its chance to die of the closed pipe
        self.assertTrue(wf._launch_busy(self.owner), "orca is alive: the lock must be held")
        self.assertFalse(self.done.exists())
        self.gate.touch()
        self.wait_for(self.done.exists, "orca to finish")
        self.wait_for(lambda: not wf._launch_busy(self.owner), "the lock to free once orca ended")


if __name__ == "__main__":
    unittest.main()
