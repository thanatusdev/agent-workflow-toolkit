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
import test_fence_r1 as trf  # noqa: E402
import test_workflow as tw  # noqa: E402

wf = tw.wf
wfowner = tf.wfowner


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


class IncompleteListingTests(tf.FenceBase):
    """Finding 3 (P1): a worktree listing with a prunable or unreadable entry is unknown, not
    empty. Real linked worktrees, a fake orca."""

    def setUp(self):
        super().setUp()
        self.real_orca()

    def test_a_moved_checkout_does_not_make_an_unbound_release_succeed(self):
        self.ok("start", "t1", "codex", "do", "it")  # made wts/t1, still unbound
        made = self.wts / "t1"
        self.assertTrue(made.is_dir())
        out = self.refused("release", "t1", "--unbound", "--apply")  # the listing shows it
        self.assertIn("worktrees were created since", out)
        moved = self.wts / "moved"
        os.rename(made, moved)  # git's pointer is not repaired: the entry is now prunable
        listing = subprocess.run(["git", "-C", str(self.root), "worktree", "list", "--porcelain"],
                                 capture_output=True, text=True).stdout
        self.assertIn("prunable", listing)
        for where in (self.root, moved):
            with self.subTest(where=where):
                out = self.refused("release", "t1", "--unbound", "--worktree", f"path:{where}",
                                   "--apply")
                self.assertIn("cannot tell whether this start made a worktree", out)
                self.assertEqual(self.record("t1")["current"]["status"], "active")
                self.assertIsNone(self.record("t1")["current"]["worktree"])
        # a second task cannot take the moved checkout while the start is unbound
        self.refused("switch", "t2", "claude", "--worktree", f"path:{moved}")

    def test_the_printed_recovery_for_an_unknown_listing_works_as_printed(self):
        self.ok("start", "t1", "codex", "do", "it")
        os.rename(self.wts / "t1", self.wts / "moved")
        out = self.refused("release", "t1", "--unbound", "--apply")
        argv = trf.printed_command(out, "aw release t1 --unbound")
        self.assertIn("--force", argv)
        self.assertEqual(self.cli(*argv[1:])[0], wf.REFUSED)  # no terminal: a person must type
        tf.ForceTests.person(self, "t1")
        self.ok(*argv[1:])
        self.assertEqual(self.record("t1")["current"]["status"], "released")

    def test_a_prunable_entry_stops_a_release_from_a_checkout_that_existed_before_the_start(self):
        self.env["PRE_FAIL"] = "1"
        self.cli("start", "t1", "codex", "do", "it")  # no worktree made: existing = [main]
        self.assertIsNone(self.record("t1")["current"]["key"])
        gone = self.new_worktree("gone")
        shutil.rmtree(gone)  # git still lists it, prunable
        text = self.root / "docs/agent/tasks/t1/HANDOFF.md"
        text.parent.mkdir(parents=True)
        text.write_text(f"branch: main\nHEAD: {wf.git(self.root, 'rev-parse', 'HEAD')[:9]}\n")
        out = self.refused("release", "t1", "--worktree", f"path:{self.root}", "--handoff",
                           str(text), "--apply")
        self.assertIn("existed before", out)
        self.assertIn("git cannot list every worktree", out)
        self.assertIsNone(self.record("t1")["current"]["key"])

    def test_a_complete_listing_still_releases_an_unbound_start_that_made_nothing(self):
        self.env["PRE_FAIL"] = "1"
        self.cli("start", "t1", "codex", "do", "it")
        self.ok("release", "t1", "--unbound", "--apply")
        self.assertEqual(self.record("t1")["current"]["status"], "released")

    def test_the_refusal_for_a_stale_entry_at_start_says_so_and_its_release_works_as_printed(self):
        gone = self.new_worktree("gone")
        shutil.rmtree(gone)  # git lists it, prunable: aw cannot list the worktrees at the start
        self.ok("start", "t1", "codex", "do", "it")  # made wts/t1, still unbound
        self.assertIsNone(self.record("t1")["current"]["existing"])
        made = self.wts / "t1"
        for argv in (("switch", "t2", "claude", "--worktree", f"path:{self.root}"),
                     ("switch", "t2", "claude", "--worktree", f"path:{made}")):
            out = self.refused(*argv)
            self.assertIn("could not list the worktrees when the start began", out)
            self.assertNotIn("did not exist when it began", out)
            self.assertIn("git worktree prune", out)
        # the release it prints, run as printed in the worktree the start made
        argv = trf.printed_command(out, "aw release t1 --apply")
        self.assertEqual(argv, ["aw", "release", "t1", "--apply"])
        cwd = os.getcwd()
        os.chdir(made)
        try:
            self.ok(*argv[1:])
        finally:
            os.chdir(cwd)
        self.assertEqual(self.record("t1")["current"]["status"], "released")
        out = self.refused("switch", "t2", "claude", "--worktree", f"path:{self.root}")
        self.assertNotIn("is creating", out)  # the lease no longer blocks it; t2 has no handoff
        self.assertIn("no verified handoff for task t2", out)

    def test_the_refusal_for_a_known_listing_still_says_the_worktree_did_not_exist(self):
        self.ok("start", "t1", "codex", "do", "it")
        self.assertIsNotNone(self.record("t1")["current"]["existing"])
        out = self.refused("switch", "t2", "claude", "--worktree", f"path:{self.wts / 't1'}")
        self.assertIn("did not exist when it began", out)
        self.assertNotIn("could not list", out)
        self.assertIn("aw release t1 --apply", out)

    def test_an_entry_git_lists_but_aw_cannot_stat_is_an_unknown_listing(self):
        real = os.stat

        def stat(path, *a, **k):
            if os.fsencode(path).endswith(b"/unreadable"):
                raise PermissionError(13, "Permission denied")
            return real(path, *a, **k)
        listing = (b"worktree " + os.fsencode(self.root) + b"\0HEAD x\0branch refs/heads/main\0\0"
                   b"worktree " + os.fsencode(self.root / "unreadable") + b"\0HEAD y\0\0")
        with mock.patch.object(wf, "_own_git", return_value=subprocess.CompletedProcess(
                [], 0, listing, b"")), mock.patch.object(os, "stat", stat):
            self.assertIsNone(wf._repo_worktrees(self.root))
        self.assertEqual([p for p, _ in wf._repo_worktrees(self.root)], [str(self.root)])


class BranchFieldTests(tf.FenceBase):
    """Finding 5 (P1): the `Branch:` form holds only a branch name; the `Worktree / branch:` form
    holds a path and a branch; a second field on either line is refused."""

    def handoff(self, line):
        p = self.root / "docs/agent/tasks/t1/HANDOFF.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        head = wf.git(self.root, "rev-parse", "HEAD")[:9]
        p.write_text(f"{line}\nHEAD: {head}\n")
        return p

    def release(self, line):
        self.ok("start", "t1", "codex", "do", "it")
        p = self.handoff(line)
        return self.cli("release", "t1", "--worktree", f"path:{self.root}", "--handoff", str(p),
                        "--apply")

    def test_the_review_reproductions_are_refused_and_the_controls_pass(self):
        for line in ("Branch: develop  Worktree / branch: wt / main",
                     "Branch: develop / main", "Worktree / branch: wt / main_",
                     "Worktree / branch: wt  Branch: develop / main",
                     "Worktree / branch: wt / main  Branch: main", "Branch: main  HEAD: x"):
            with self.subTest(line=line):
                self.assertTrue(wfowner.names_state(f"{line}\nHEAD: {H}\n", "main", [H], False))
        for line in ("Branch: main", "**Branch:** `main`", "- branch: main",
                     "Worktree / branch: wt / main", "Worktree / branch: /a b/c / d / main",
                     "**Worktree / branch:** wt / `main`"):
            with self.subTest(line=line):
                self.assertEqual(wfowner.names_state(f"{line}\nHEAD: {H}\n", "main", [H],
                                                     False), [])

    def test_release_refuses_a_contradictory_branch_line(self):
        code, out = self.release("Branch: develop  Worktree / branch: wt / main")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("second field", out)
        self.assertNotEqual(self.record("t1")["current"]["status"], "released")

    def test_release_accepts_the_two_label_forms(self):
        code, out = self.release("Worktree / branch: wt / main")
        self.assertEqual(code, wf.OK, out)


H = "a" * 40


if __name__ == "__main__":
    unittest.main()
