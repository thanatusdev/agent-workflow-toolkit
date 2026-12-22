"""Ownership records, lock, identity and worktree stamp (issue #59). Temp dirs only."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402

wf = tw.wf
wfowner = wf.wfowner
H1 = "a" * 40


def lease(lid="0123456789abcdef", **kw):
    a = dict(via="start", role="implementer", agent="claude", model=None, effort=None,
             selector="name:t", worktree=None, key=None, branch=None, base=None, now=1)
    a.update(kw)
    return wfowner.lease(lid, **a)


class OwnerBase(tw.Base):
    def setUp(self):
        super().setUp()
        self.root = self.tmp / "repo"
        self.root.mkdir()
        tw.git(self.root, "init", "-q", "-b", "main")
        tw.git(self.root, "commit", "-q", "--allow-empty", "-m", "init")
        self.path = wf._owner_file(self.home, self.env, "t@1")

    def doc(self):
        return wfowner.acquire(None, lease(), "t", "t@1", str(self.root))


class RecordIO(OwnerBase):
    def test_missing_record_is_none(self):
        self.assertIsNone(wf._read_owner(self.path))

    def test_roundtrip_and_modes(self):
        d = self.doc()
        wf._write_owner(self.path, d)
        self.assertEqual(wf._read_owner(self.path), d)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)

    def test_writer_refuses_what_reader_rejects(self):
        d = self.doc()
        d["current"]["lease"] = "nope"
        with self.assertRaises(wf.Refused):
            wf._write_owner(self.path, d)
        self.assertFalse(self.path.exists())

    def test_every_written_record_reads_back(self):
        d = self.doc()
        steps = [d]
        d = wfowner.bind(d, "0123456789abcdef", "/tmp/we\nird\u00e9", "1:2", None)
        steps.append(d)
        d = wfowner.mark(d, "0123456789abcdef", "started")
        steps.append(d)
        st = {"branch": None, "head": "f" * 64, "dirty": True, "fingerprint": "1" * 16}
        d = wfowner.release(d, "0123456789abcdef", st, None, 5)
        steps.append(d)
        d = wfowner.acquire(d, lease("1" * 16, via="switch", model="m"), "t", "t@1", None)
        steps.append(d)
        steps.append(wfowner.force(d, lease("2" * 16, via="switch")))
        for doc in steps:
            wf._write_owner(self.path, doc)
            self.assertEqual(wf._read_owner(self.path), doc)

    def test_unreadable_records_are_refused(self):
        self.path.parent.mkdir(parents=True)
        good = json.dumps(self.doc())
        for name, data in (("truncated", good[:40]), ("dup", good[:-1] + ', "task": "x"}'),
                           ("v2", good.replace('"version": 1', '"version": 2')),
                           ("array", "[]"), ("big", " " * 70000)):
            self.path.write_text(data)
            with self.assertRaises(wf.Refused, msg=name) as cm:
                wf._read_owner(self.path)
            self.assertIn("unreadable", str(cm.exception))
        self.path.unlink()
        other = self.tmp / "other.json"
        other.write_text(good)
        self.path.symlink_to(other)
        with self.assertRaises(wf.Refused):
            wf._read_owner(self.path)

    def test_leftover_tmp_files_change_nothing(self):
        wf._write_owner(self.path, self.doc())
        (self.path.parent / ".t@1.json.abc.tmp").write_text("junk")
        (self.path.parent / "registry.lock").write_text("")
        self.assertEqual(wf._read_owner(self.path), self.doc())


class LockTests(OwnerBase):
    def test_owner_lock_uses_flock_on_posix(self):
        import fcntl  # noqa: F401  (must import on darwin and linux)
        with mock.patch.object(wf.time, "sleep", side_effect=AssertionError("fallback lock used")):
            with wf._owner_lock(self.home, self.env):
                self.assertTrue((wf._owners_dir(self.home, self.env) / "registry.lock").exists())

    def test_owner_lock_excludes_another_process(self):
        d = wf._owners_dir(self.home, self.env)
        d.mkdir(parents=True)
        code = ("import fcntl,sys,time\nf=open(sys.argv[1],'a');fcntl.flock(f,fcntl.LOCK_EX)\n"
                "print('held',flush=True);time.sleep(1.0)\n")
        child = subprocess.Popen([sys.executable, "-c", code, str(d / "registry.lock")],
                                 stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.wait)
        self.assertEqual(child.stdout.readline().strip(), "held")
        got = threading.Event()

        def grab():
            with wf._owner_lock(self.home, self.env):
                got.set()
        t = threading.Thread(target=grab)
        t.start()
        self.assertFalse(got.wait(0.3), "lock was granted while another process held it")
        child.wait()
        t.join(5)
        self.assertTrue(got.is_set())


class IdentityAndStamp(OwnerBase):
    def test_identity_meets_symlink_and_subdir(self):
        (self.root / "sub").mkdir()
        link = self.tmp / "alias"
        link.symlink_to(self.root)
        a = wf._worktree_identity(self.root)
        self.assertEqual(wf._worktree_identity(self.root / "sub"), a)
        self.assertEqual(wf._worktree_identity(link), a)

    def test_identity_separates_linked_worktrees_and_nested_repos(self):
        wt = self.tmp / "wt"
        tw.git(self.root, "worktree", "add", "-q", "-b", "o", str(wt))
        nested = self.root / "inner"
        nested.mkdir()
        tw.git(nested, "init", "-q")
        keys = {wf._worktree_identity(p)[1] for p in (self.root, wt, nested)}
        self.assertEqual(len(keys), 3)

    def test_identity_refuses_a_non_repo(self):
        with self.assertRaises(wf.Refused):
            wf._worktree_identity(self.tmp)

    def test_clean_and_dirty_stamps(self):
        top = str(self.root)
        s = wf._worktree_stamp(top)
        self.assertEqual((s["branch"], s["dirty"], s["fingerprint"]), ("main", False, None))
        self.assertEqual(s["head"], wf.git(self.root, "rev-parse", "HEAD"))
        (self.root / "u.txt").write_text("one")
        d1 = wf._worktree_stamp(top)
        self.assertTrue(d1["dirty"])
        self.assertEqual(wf._worktree_stamp(top), d1)
        (self.root / "u.txt").write_text("two")  # same name, new content
        self.assertNotEqual(wf._worktree_stamp(top)["fingerprint"], d1["fingerprint"])
        (self.root / "t.txt").write_text("x")
        tw.git(self.root, "add", "t.txt")
        self.assertNotEqual(wf._worktree_stamp(top)["fingerprint"], d1["fingerprint"])

    def test_stamp_covers_tracked_edits_head_branch_and_symlinks(self):
        top = str(self.root)
        (self.root / "f").write_text("a\n")
        tw.git(self.root, "add", "f")
        tw.git(self.root, "commit", "-q", "-m", "f")
        base = wf._worktree_stamp(top)
        (self.root / "f").write_text("b\n")
        self.assertTrue(wf._worktree_stamp(top)["dirty"])
        tw.git(self.root, "checkout", "-q", "f")
        self.assertEqual(wf._worktree_stamp(top), base)
        (self.root / "ln").symlink_to("target-a")
        s1 = wf._worktree_stamp(top)["fingerprint"]
        (self.root / "ln").unlink()
        (self.root / "ln").symlink_to("target-b")
        self.assertNotEqual(wf._worktree_stamp(top)["fingerprint"], s1)
        (self.root / "ln").unlink()
        tw.git(self.root, "checkout", "-q", "-b", "other")
        self.assertEqual(wf._worktree_stamp(top)["branch"], "other")
        tw.git(self.root, "checkout", "-q", "--detach")
        self.assertIsNone(wf._worktree_stamp(top)["branch"])

    def test_excluded_handoff_does_not_change_the_stamp(self):
        top = str(self.root)
        clean = wf._worktree_stamp(top, "HANDOFF.md")
        (self.root / "HANDOFF.md").write_text("one")
        self.assertEqual(wf._worktree_stamp(top, "HANDOFF.md"), clean)
        (self.root / "HANDOFF.md").write_text("two")
        self.assertEqual(wf._worktree_stamp(top, "HANDOFF.md"), clean)
        self.assertTrue(wf._worktree_stamp(top)["dirty"])

    def test_stamp_takes_no_index_lock(self):
        top = str(self.root)
        (self.root / "f").write_text("a")
        tw.git(self.root, "add", "f")
        tw.git(self.root, "commit", "-q", "-m", "f")
        os.utime(self.root / "f", (1, 1))  # a stale stat entry tempts git to refresh the index
        idx = self.root / ".git" / "index"
        before = idx.stat().st_mtime_ns
        lock = self.root / ".git" / "index.lock"
        seen = []
        real = subprocess.run

        def spy(cmd, *a, **k):
            seen.append(lock.exists())
            return real(cmd, *a, **k)
        with mock.patch.object(wf.subprocess, "run", spy):
            wf._worktree_stamp(top)
        self.assertEqual(idx.stat().st_mtime_ns, before)
        self.assertFalse(lock.exists())
        self.assertFalse(any(seen))

    def test_unborn_head_and_git_failure_refuse(self):
        empty = self.tmp / "empty"
        empty.mkdir()
        tw.git(empty, "init", "-q")
        with self.assertRaises(wf.Refused):
            wf._worktree_stamp(str(empty))
        with self.assertRaises(wf.Refused):
            wf._worktree_stamp(str(self.tmp / "missing"))


if __name__ == "__main__":
    unittest.main()
