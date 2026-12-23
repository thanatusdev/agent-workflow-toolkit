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
        a = wf._checkout(self.root)[:2]
        self.assertEqual(wf._checkout(self.root / "sub")[:2], a)
        self.assertEqual(wf._checkout(link)[:2], a)

    def test_identity_separates_linked_worktrees_and_nested_repos(self):
        wt = self.tmp / "wt"
        tw.git(self.root, "worktree", "add", "-q", "-b", "o", str(wt))
        nested = self.root / "inner"
        nested.mkdir()
        tw.git(nested, "init", "-q")
        keys = {wf._checkout(p)[1] for p in (self.root, wt, nested)}
        self.assertEqual(len(keys), 3)

    def test_identity_refuses_a_non_repo(self):
        with self.assertRaises(wf.Refused):
            wf._checkout(self.tmp)[:2]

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


class ReleaseTests(OwnerBase):
    def setUp(self):
        super().setUp()
        self.cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, self.cwd)
        self.scope = wf._owner_scope("t1", wf._checkout(self.root).common)
        self.path = wf._owner_file(self.home, self.env, self.scope)
        self.head = wf.git(self.root, "rev-parse", "HEAD")
        self.hf = self.root / "docs/agent/tasks/t1/HANDOFF.md"

    def handoff(self, text=None, path=None):
        p = path or self.hf
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text if text is not None else f"branch: main\nHEAD: {self.head[:9]}\n")
        return p

    def put(self, launch="started", handoff=None, status="active", worktree=True):
        top, key = wf._checkout(self.root)[:2]
        cur = wfowner.lease("0123456789abcdef", "switch" if handoff else "start", "implementer",
                            "claude", None, None, "name:t1", top if worktree else None,
                            key if worktree else None, "main", self.head, 1, handoff,
                            took_over=wfowner.handoff_identity(handoff) if handoff else None)
        cur["launch"] = launch
        wf._write_owner(self.path, wfowner.acquire(None, cur, "t1", self.scope,
                                                         wf._checkout(self.root).common))

    def rel(self, *extra):
        return self.cli("release", "t1", *extra)

    def test_dry_run_writes_nothing_and_apply_releases(self):
        self.handoff()
        code, out = self.rel()
        self.assertEqual(code, wf.CHANGES, out)
        self.assertFalse(wf._owners_dir(self.home, self.env).exists())
        self.assertIn("Dry run", out)
        self.assertEqual(self.rel("--apply")[0], wf.OK)
        cur = wf._read_owner(self.path)["current"]
        self.assertEqual((cur["status"], cur["agent"], cur["stamp"]["head"], cur["handoff"]["kind"]),
                         ("released", None, self.head, "local"))
        code, out = self.rel("--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("already released", out)

    def test_json_output(self):
        self.handoff()
        code, out = self.rel("--apply", "--json")
        doc = json.loads(out)
        self.assertEqual((code, doc["task"], doc["handoff"]["kind"], doc["applied"]),
                         (wf.OK, "t1", "local", True))
        self.assertNotIn("sha256", doc["handoff"])

    def test_no_handoff_is_allowed_with_a_warning(self):
        code, out = self.rel("--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("warning: no handoff", out)
        self.assertIsNone(wf._read_owner(self.path)["current"]["handoff"])

    def test_local_handoff_must_name_the_state(self):
        for text in ("nothing here", f"{self.head[:9]} only", "branch main only"):
            self.handoff(text)
            code, out = self.rel("--apply")
            self.assertEqual(code, wf.REFUSED, text)
            self.assertIn("does not follow the handoff format", out)
        self.assertFalse(self.path.exists())
        (self.root / "dirty.txt").write_text("x")
        self.handoff()
        code, out = self.rel("--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("dirty", out)
        self.handoff(f"branch: main\nHEAD: {self.head[:9]} dirty: dirty.txt")
        self.assertEqual(self.rel("--apply")[0], wf.OK)
        self.assertTrue(wf._read_owner(self.path)["current"]["stamp"]["dirty"])

    def test_handoff_path_rules(self):
        real = self.handoff()
        link = self.root / "link.md"
        link.symlink_to(real)
        outside = self.tmp / "out.md"
        outside.write_text(f"main {self.head}")
        big = self.root / "big.md"
        big.write_text("x" * 70000)
        binary = self.root / "bin.md"
        binary.write_bytes(b"\xff\xfe")
        for arg in (str(link), str(outside), str(big), str(binary), str(self.root),
                    "http://example.com/x", "https://github.com/o/r/pull/1"):
            code, out = self.rel("--handoff", arg, "--apply")
            self.assertEqual(code, wf.REFUSED, arg)
        self.assertFalse(self.path.exists())

    def test_committed_handoff_may_name_its_parent_commit(self):
        self.handoff()  # names the commit before the one that holds this file
        tw.git(self.root, "add", "-A")
        tw.git(self.root, "commit", "-q", "-m", "handoff")
        self.assertNotEqual(wf.git(self.root, "rev-parse", "HEAD"), self.head)
        self.assertEqual(self.rel("--apply")[0], wf.OK)
        self.assertEqual(wf._read_owner(self.path)["current"]["stamp"]["head"],
                         wf.git(self.root, "rev-parse", "HEAD"))

    def test_named_ancestor_is_refused_when_other_files_changed(self):
        self.handoff()
        (self.root / "code.py").write_text("x")
        tw.git(self.root, "add", "-A")
        tw.git(self.root, "commit", "-q", "-m", "handoff and code")
        code, out = self.rel("--apply")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertFalse(self.path.exists())

    def test_github_handoff(self):
        tw.git(self.root, "remote", "add", "origin", "git@github.com:Acme/Repo.git")
        url = "https://github.com/acme/repo/issues/59#issuecomment-123"
        for bad in ("https://github.com/acme/other/issues/59#issuecomment-1",
                    "https://github.com/acme/repo/issues/58#issuecomment-1",
                    "https://github.com/acme/repo/issues/59", "https://github.com/acme/repo"):
            code, out = self.cli("release", "59", "--handoff", bad, "--apply")
            self.assertEqual(code, wf.REFUSED, bad)
        self.assertEqual(self.cli("release", "59", "--handoff", url)[0], wf.CHANGES)
        code, out = self.cli("release", "59", "--handoff", url, "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("attested", out)
        path = wf._owner_file(self.home, self.env, wf._owner_scope("59", wf._checkout(self.root).common))
        h = wf._read_owner(path)["current"]["handoff"]
        self.assertEqual((h["kind"], h["ref"], h["checked"]), ("github", url, False))

    def test_github_handoff_for_a_non_issue_task_or_no_remote_is_refused(self):
        url = "https://github.com/acme/repo/issues/59#issuecomment-123"
        self.assertEqual(self.cli("release", "59", "--handoff", url, "--apply")[0], wf.REFUSED)
        tw.git(self.root, "remote", "add", "origin", "https://github.com/acme/repo")
        self.assertEqual(self.rel("--handoff", url, "--apply")[0], wf.REFUSED)

    def test_other_worktree_is_refused(self):
        self.put(worktree=True)
        wt = self.tmp / "wt"
        tw.git(self.root, "worktree", "add", "-q", "-b", "o", str(wt))
        code, out = self.rel("--worktree", f"path:{wt}", "--apply")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("is for worktree", out)

    def test_first_release_fills_in_the_worktree(self):
        self.put(worktree=False)
        self.handoff()
        self.assertEqual(self.rel("--apply")[0], wf.OK)
        cur = wf._read_owner(self.path)["current"]
        self.assertEqual((cur["worktree"], cur["status"], cur["agent"]),
                         (wf._checkout(self.root)[0], "released", "claude"))

    def test_re_release_updates_stamp_and_keeps_the_lease(self):
        self.put()
        self.handoff()
        self.rel("--apply")
        first = wf._read_owner(self.path)["current"]
        tw.git(self.root, "commit", "-q", "--allow-empty", "-m", "more")
        self.head = wf.git(self.root, "rev-parse", "HEAD")
        self.handoff()
        self.assertEqual(self.rel("--apply")[0], wf.OK)
        second = wf._read_owner(self.path)["current"]
        self.assertEqual(second["lease"], first["lease"])
        self.assertEqual(second["released_at"], second["handoff"]["at"])
        self.assertEqual(second["stamp"]["head"], self.head)

    def test_the_handoff_a_started_lease_took_over_from_is_stale(self):
        p = self.handoff()
        self.put(launch="started", handoff={"kind": "local", "ref": str(p.resolve()),
                 "sha256": wf.hashlib.sha256(p.read_bytes()).hexdigest(), "checked": True, "at": 1})
        code, out = self.rel("--handoff", str(p), "--apply")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("took over from", out)
        p.write_text(p.read_text() + "\nnew work noted\n")
        self.assertEqual(self.rel("--handoff", str(p), "--apply")[0], wf.OK)

    def test_a_takeover_that_never_started_can_release_with_the_same_handoff(self):
        p = self.handoff()
        h = {"kind": "local", "ref": str(p.resolve()),
             "sha256": wf.hashlib.sha256(p.read_bytes()).hexdigest(), "checked": True, "at": 1}
        for launch in ("unknown", "pending"):
            self.put(launch=launch, handoff=h)
            code, out = self.rel("--handoff", str(p), "--apply")
            self.assertEqual(code, wf.OK, out)
            cur = wf._read_owner(self.path)["current"]
            self.assertEqual((cur["status"], cur["handoff"]["sha256"]), ("released", h["sha256"]))
            self.put(launch=launch, handoff=h)
            self.assertEqual(self.rel("--apply")[0], wf.OK)  # no --handoff: the old one is reused
            self.assertEqual(wf._read_owner(self.path)["current"]["handoff"]["ref"], h["ref"])

    def test_ownership_changed_during_the_command(self):
        self.put()
        self.handoff()
        real = wf._owner_lock

        @wf.contextlib.contextmanager
        def racing(home, env):
            with real(home, env):
                d = wf._read_owner(self.path)
                wf._write_owner(self.path, wfowner.release(d, d["current"]["lease"],
                                wf._worktree_stamp(str(self.root)), None, 5))
                yield
        with mock.patch.object(wf, "_owner_lock", racing):
            code, out = self.rel("--apply")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("ownership changed", out)

    def test_unreadable_record_is_refused_and_a_task_in_another_repo_is_separate(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{")
        code, out = self.rel("--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("unreadable", out)
        self.assertNotEqual(wf._owner_scope("t1", wf._checkout(self.root).common),
                            wf._owner_scope("t1", "/elsewhere/.git"))

    def test_escaping(self):
        self.put()
        self.handoff()
        top = wf._checkout(self.root)[0]
        d = wf._read_owner(self.path)
        d["current"]["worktree"] = top + "\x1b[31m\nforged"
        wf._write_owner(self.path, d)
        self.rel("--apply")
        self.assertNotIn("\x1b", wf._lease_line(wf._read_owner(self.path)["current"]))
