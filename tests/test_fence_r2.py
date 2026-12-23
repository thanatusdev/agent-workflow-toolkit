"""Review round 2 of issue #59: regression tests, one class per root cause. Temp dirs, a fake
HOME and a fake orca only."""
from __future__ import annotations

import contextlib
import json
import os
import shlex
import pty
import select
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
wfowner = wf.wfowner


def commit(d, msg="c"):
    tw.git(d, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q",
           "--allow-empty", "-m", msg)


class OwnerFiles(tf.FenceBase):
    def files(self):
        return sorted(p.name for p in self.owners().iterdir() if p.suffix == ".json") \
            if self.owners().exists() else []


class CanonicalCheckoutTests(OwnerFiles):
    """RC3: one checkout value (toplevel, key, common git directory) per command decides the
    repository identity, the record name and the launch target."""

    def submodule(self):
        """A regular git submodule `mod` of the repository, used as its own checkout."""
        src = self.tmp / "src"
        src.mkdir()
        tw.git(src, "init", "-q", "-b", "main")
        commit(src, "s")
        tw.git(self.root, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(src),
               "mod")
        commit(self.root, "add mod")
        return self.root / "mod"

    def test_a_submodule_is_one_repository_for_release_switch_and_status(self):
        mod = self.submodule()
        tw.git(mod, "config", "user.email", "t@example.invalid")
        self.handed_off_in(mod, "t1")
        h = mod / "docs/agent/tasks/t1/HANDOFF.md"
        h.write_text(h.read_text() + "\nedited after the release\n")
        before = self.launches()
        out = self.refused("switch", "t1", "claude", "--worktree", f"path:{mod}")
        self.assertIn("handoff", out)
        self.assertEqual(self.launches(), before)
        self.assertEqual(len(self.files()), 1, self.files())
        self.assertNotIn("norepo", self.files()[0])
        code, out = self.cli("status", "t1", "--worktree", f"path:{mod}", "--json")
        self.assertEqual(json.loads(out)["owner"]["state"], "released", out)
        self.assertEqual(json.loads(out)["handoff"]["matches"], "no", out)
        # release finds the same record: the unchanged re-release is not a second record
        self.ok("release", "t1", "--worktree", f"path:{mod}", "--apply")
        self.assertEqual(len(self.files()), 1, self.files())
        ck = wf._checkout(mod)
        self.assertEqual(wf._read_owner(self.owners() / self.files()[0])["repo"], ck.common)
        self.assertEqual(os.path.realpath(ck.common), ck.common)
        self.assertNotEqual(ck.common, wf._checkout(self.root).common)

    def test_a_separate_git_directory_is_one_repository(self):
        sep = self.tmp / "sep"
        gd = self.tmp / "gitdir"
        sep.mkdir()
        tw.git(sep, "init", "-q", "-b", "main", "--separate-git-dir", str(gd))
        commit(sep, "i")
        self.handed_off_in(sep, "t1")
        self.assertEqual(len(self.files()), 1, self.files())
        tag = wf._repo_tag(wf._checkout(sep).common)
        self.assertEqual(self.files(), [f"t1@{tag}.json"])
        self.ok("release", "t1", "--worktree", f"path:{sep}", "--apply")
        self.ok("switch", "t1", "claude", "--worktree", f"path:{sep}")
        self.assertEqual(self.files(), [f"t1@{tag}.json"])

    def test_start_is_refused_in_a_submodule_and_a_separate_git_directory(self):
        mod = self.submodule()
        sep = self.tmp / "sep"
        sep.mkdir()
        tw.git(sep, "init", "-q", "-b", "main", "--separate-git-dir", str(self.tmp / "gitdir"))
        commit(sep, "i")
        for d in (mod, sep):
            out = self.refused("start", "t1", "codex", "do", "it", "--repo", str(d))
            self.assertIn("aw start needs a repository whose git directory is", out)
            self.assertIn("aw switch", out)
        self.assertEqual(self.launches(), 0)
        self.assertEqual(self.files(), [])

    def test_a_checkout_path_with_a_newline_is_refused(self):
        odd = self.tmp / "li\nne"
        odd.mkdir()
        tw.git(odd, "init", "-q", "-b", "main")
        commit(odd, "i")
        cwd = os.getcwd()
        os.chdir(odd)
        self.addCleanup(os.chdir, cwd)
        out = self.refused("release", "t1", "--apply")
        self.assertIn("cannot read the worktree state", out)
        self.assertNotIn("\nne", out)
        self.assertEqual(self.files(), [])


class PinnedCheckoutTests(OwnerFiles):
    """RC3, F5 and F6: a command resolves its target to one checkout once; the record, the
    prompt, the budget and the launch path all come from that value, so a path alias that moves
    mid-command cannot split them."""

    def other_repo(self):
        b = self.tmp / "repoB"
        b.mkdir()
        tw.git(b, "init", "-q", "-b", "main")
        commit(b, "i")
        return b

    def legacy_handoff(self, d, task):
        p = d / "docs/agent/tasks" / task / "HANDOFF.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"branch: main\nHEAD: {wf.git(d, 'rev-parse', 'HEAD')[:9]}\n")

    def selector_of_last_launch(self):
        args = self.log.read_text().split("==LAUNCH==\n")[-2].split("\n--\n")
        return args[args.index("--worktree") + 1]

    def test_an_alias_moved_after_the_scope_is_derived_cannot_split_the_command(self):
        a, b = self.root, self.other_repo()
        self.legacy_handoff(a, "t1")
        self.legacy_handoff(b, "t1")  # a valid legacy handoff in B too: the old code launched there
        alias = self.tmp / "alias"
        os.symlink(a, alias)
        real = wf._Fence.check

        def check(fence, *args, **kw):
            os.unlink(alias)
            os.symlink(b, alias)  # retargeted on entry, after the repository was derived
            return real(fence, *args, **kw)

        with mock.patch.object(wf._Fence, "check", check):
            self.ok("switch", "t1", "claude", "--worktree", f"path:{alias}")
        self.assertEqual(self.selector_of_last_launch(), f"path:{os.path.realpath(a)}")
        self.assertEqual(self.files(), [f"t1@{wf._repo_tag(wf._checkout(a).common)}.json"])
        cur = self.record("t1")["current"]
        self.assertEqual((cur["worktree"], cur["key"]), tuple(wf._checkout(a)[:2]))


class StartBindingTests(OwnerFiles):
    """RC4 (F3), then review round 3: a start never guesses which worktree it made, by name,
    listing or branch. The lease stays provisional until a release names the worktree."""

    def setUp(self):
        super().setUp()
        self.real_orca()

    def other_orca(self, suffix):
        """`worktree create` makes the branch `<requested>-2` instead of `<requested>`."""
        (self.bin / "orca").write_text(tf.BINDING_ORCA.replace(
            '-b "$br" "$d"', '-b "$br-2" "$d"' if suffix else '-b "$br" "$d"'))

    def test_a_lookup_that_lands_on_another_new_checkout_does_not_bind(self):
        nested = self.tmp / "nested.sh"
        nested.write_text('"$GIT" -C "$ROOT" worktree add -q -b other-br "$WTS/other"\n')
        self.env.update(NESTED=str(nested), NEST_OUT=str(self.tmp / "nest.out"),
                        SHOW_PATH=str(self.wts / "other"))
        self.ok("start", "t1", "codex", "do", "it")
        cur = self.record("t1")["current"]
        self.assertIsNone(cur["key"])  # the fence stays provisional
        self.assertIsNotNone(cur["existing"])
        self.assertTrue((self.wts / "other").is_dir() and (self.wts / "t1").is_dir())
        # a second task cannot take t1's real checkout while the start is unbound
        self.handed_off_in(self.wts / "t1", "t2")
        out = self.refused("switch", "t2", "claude", "--worktree", f"path:{self.wts / 't1'}")
        self.assertIn("may be the one task t1 is creating", out)
        self.assertEqual(self.launches(), 1)

    def test_a_suffixed_branch_binds_nothing_either(self):
        tw.git(self.root, "branch", "task/t1")
        self.other_orca(True)
        self.ok("start", "t1", "codex", "do", "it")
        cur = self.record("t1")["current"]
        self.assertEqual((cur["key"], cur["worktree"]), (None, None))

    def test_a_branch_taken_by_another_checkout_cannot_be_bound_by_name(self):
        """Review 3.3: a pre-existing branch checked out in a second worktree made during the
        create, with the lookup returning that one: nothing binds, so two tasks cannot be
        switched into the writer's real checkout."""
        tw.git(self.root, "branch", "task/t1")
        self.other_orca(True)
        nested = self.tmp / "nested.sh"
        nested.write_text('"$GIT" -C "$ROOT" worktree add -q "$WTS/other" task/t1\n')
        self.env.update(NESTED=str(nested), NEST_OUT=str(self.tmp / "nest.out"),
                        SHOW_PATH=str(self.wts / "other"))
        self.ok("start", "t1", "codex", "do", "it")
        self.assertIsNone(self.record("t1")["current"]["key"])
        self.handed_off_in(self.wts / "t1", "t2")
        out = self.refused("switch", "t2", "claude", "--worktree", f"path:{self.wts / 't1'}")
        self.assertIn("task t1", out)
        self.assertEqual(self.launches(), 1)

    def handoff_file(self, d, task="t1"):
        p = Path(d) / "docs/agent/tasks" / task / "HANDOFF.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"branch: {wf.git(d, 'branch', '--show-current')}\n"
                     f"HEAD: {wf.git(d, 'rev-parse', 'HEAD')[:9]}\n")
        return str(p)

    def test_a_provisional_lease_is_bound_only_by_path_never_a_looked_up_selector(self):
        """#92: Orca may resolve name:/id: to a worktree made after the start."""
        self.ok("start", "t1", "codex", "do", "it")
        other = self.new_worktree("other")  # created after the start
        self.env["SHOW_PATH"] = str(other)
        h = self.handoff_file(other)
        before = self.path("t1").read_bytes()
        launches = self.launches()
        for sel in ("name:t1", "id:abc", "current"):
            for extra in ((), ("--apply",), ("--apply", "--json")):
                with self.subTest(sel=sel, extra=extra):
                    out = self.refused("release", "t1", "--worktree", sel, "--handoff", h,
                                       *extra)
                    self.assertIn("names no worktree yet", out)
                    self.assertIn("aw release t1 --worktree 'path:<the worktree the start "
                                  f"made>' --handoff {shlex.quote(h)} --apply", out)
                    self.assertIn("--unbound --worktree "
                                  + shlex.quote("path:" + str(self.root)), out)
                    self.assertIn("--unbound", out)
                    self.assertEqual(self.path("t1").read_bytes(), before)
        self.assertEqual(self.launches(), launches)
        self.assertIsNone(self.record("t1")["current"]["key"])

    def test_an_empty_selector_binds_nothing(self):
        """Review of #92: --worktree= (an empty shell variable) is not an omitted flag."""
        self.ok("start", "t1", "codex", "do", "it")
        other = self.new_worktree("other")  # the current directory, created after the start
        h = self.handoff_file(other)
        before = self.path("t1").read_bytes()
        cwd = os.getcwd()
        os.chdir(other)
        self.addCleanup(os.chdir, cwd)
        for sel in ("", "path:"):
            for extra in ((), ("--apply",)):
                with self.subTest(sel=sel, extra=extra):
                    out = self.refused("release", "t1", f"--worktree={sel}", "--handoff", h,
                                       *extra)
                    self.assertIn("names no worktree yet", out)
                    self.assertIn("names no directory", out)
                    self.assertEqual(self.path("t1").read_bytes(), before)
        self.assertIsNone(self.record("t1")["current"]["key"])

    def test_a_directory_named_with_spaces_is_still_a_path(self):
        """Only a truly empty path: suffix is refused; a space-only directory name is a name."""
        self.ok("start", "t1", "codex", "do", "it")
        tw.git(self.root, "worktree", "move", str(self.wts / "t1"), str(self.wts / " "))
        d = self.wts / " "
        h = self.handoff_file(d)
        cwd = os.getcwd()
        os.chdir(self.wts)
        self.addCleanup(os.chdir, cwd)
        self.ok("release", "t1", "--worktree", "path: ", "--handoff", h, "--apply")
        self.assertEqual(self.record("t1")["current"]["key"], wf._checkout(d).key)

    def test_the_selector_refusal_comes_before_a_bad_handoff(self):
        self.ok("start", "t1", "codex", "do", "it")
        self.env["SHOW_PATH"] = str(self.new_worktree("other"))
        out = self.refused("release", "t1", "--worktree", "name:t1", "--handoff", "nope")
        self.assertIn("names no worktree yet", out)

    def test_a_bound_lease_still_accepts_a_name_selector(self):
        d = self.started_new()  # bound to wts/t1
        h = self.handoff_file(d)
        self.ok("release", "t1", "--worktree", "name:t1", "--handoff", h, "--apply")
        cur = self.record("t1")["current"]
        self.assertEqual((cur["status"], cur["key"]), ("released", wf._checkout(d).key))

    def test_unbound_release_still_takes_a_name_selector(self):
        self.ok("start", "t1", "codex", "do", "it")
        self.env["SHOW_PATH"] = str(self.root)
        code, out = self.cli("release", "t1", "--unbound", "--worktree", "name:main")
        self.assertNotIn("names no worktree yet", out)
        self.assertEqual(code, wf.REFUSED)  # by its own rule: the start did make a worktree
        self.assertIn("worktrees were created since", out)

    def test_the_exact_branch_does_not_bind_and_the_release_records_no_base(self):
        self.ok("start", "t1", "codex", "do", "it")
        self.assertIsNone(self.record("t1")["current"]["key"])
        self.handed_off_in(self.wts / "t1", "t1")  # the writer releases from its worktree
        cur = self.record("t1")["current"]
        self.assertEqual((cur["branch"], cur["key"]),
                         ("task/t1", wf._checkout(self.wts / "t1").key))
        self.assertIsNone(cur["base"])


class VerdictTests(OwnerFiles):
    """RC7: `status` and `switch` decide by one function, so they cannot disagree; an owners
    directory that cannot be read is not an empty one."""

    def status(self, task="t1", wt=None):
        code, out = self.cli("status", task, "--worktree", f"path:{wt or self.root}", "--json")
        return code, json.loads(out)["handoff"]

    def test_a_changed_origin_is_no_for_status_and_refused_by_switch(self):
        tw.git(self.root, "remote", "add", "origin", "https://github.com/o/r.git")
        self.ok("start", "42", "codex")
        self.ok("release", "42", "--worktree", f"path:{self.root}", "--handoff",
                "https://github.com/o/r/issues/42#issuecomment-123", "--apply")
        self.assertEqual(self.status("42")[1]["matches"], "yes")
        tw.git(self.root, "remote", "set-url", "origin", "https://github.com/fork/r.git")
        code, h = self.status("42")
        self.assertEqual((code, h["matches"]), (wf.CHANGES, "no"), h)
        self.assertIn("GitHub remote", h["reason"])
        self.refused("switch", "42", "claude", "--worktree", f"path:{self.root}")

    def test_a_checkout_that_an_unbound_start_may_be_creating_is_no_for_status_too(self):
        (self.bin / "orca").write_text(tf.FAKE_ORCA.replace(tw.SHOW_OK, '[ "$2" = show ] && exit 1'))
        self.ok("start", "t1", "codex", "x")  # unbound: orca could not say where it made it
        self.assertIsNone(self.record("t1")["current"]["key"])
        self.wts = self.tmp / "wts"
        self.wts.mkdir()
        new = self.new_worktree("w2")  # made after the start began
        self.handed_off_in(new, "t2")
        code, h = self.status("t2", new)
        self.assertEqual((code, h["matches"]), (wf.CHANGES, "no"), h)
        self.assertIn("may be the one task t1 is creating", h["reason"])
        self.refused("switch", "t2", "claude", "--worktree", f"path:{new}")

    def test_an_unreadable_owners_directory_is_reported_not_shown_as_empty(self):
        self.started("t1")
        real = os.listdir
        owners = str(self.owners())

        def listdir(path=".", *a, **k):
            if os.fspath(path) == owners:
                raise PermissionError(13, "Permission denied")
            return real(path, *a, **k)

        with mock.patch.object(os, "listdir", listdir):
            code, out = self.cli("sessions", "--json")
        self.assertEqual(code, wf.CHANGES, out)
        doc = json.loads(out)
        self.assertEqual(doc["sessions"], [])
        self.assertEqual(len(doc["unreadable"]), 1, doc)
        self.assertIn("Permission denied", doc["unreadable"][0]["reason"])

    def test_the_stamp_is_compared_again_at_the_locked_reserve_without_a_record(self):
        (self.root / "u.txt").write_text("one\n")
        h = self.root / "docs/agent/tasks/t1/HANDOFF.md"
        h.parent.mkdir(parents=True)
        h.write_text("Worktree / branch: x / main\nHEAD: "
                     f"{wf.git(self.root, 'rev-parse', 'HEAD')[:9]} dirty: u.txt\n")
        real = wf._owner_lock

        @contextlib.contextmanager
        def lock(home, env):
            (self.root / "u.txt").write_text("two\n")  # between the check and the reserve
            with real(home, env):
                yield

        with mock.patch.object(wf, "_owner_lock", lock):
            out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertIn("changed while this command ran", out)
        self.assertEqual(self.launches(), 0)
        self.assertEqual(self.files(), [])

    def test_status_says_yes_exactly_when_a_switch_would_launch(self):
        git = tw.git
        cases = {}

        def case(name):
            def deco(fn):
                cases[name] = fn
                return fn
            return deco

        @case("released clean")
        def _(t):
            self.handed_off(t)

        @case("worktree moved on")
        def _(t):
            self.handed_off(t)
            self.commit("later")

        @case("handoff edited")
        def _(t):
            self.handed_off(t)
            p = self.root / "docs/agent/tasks" / t / "HANDOFF.md"
            p.write_text(p.read_text() + "edited\n")

        @case("handoff deleted")
        def _(t):
            self.handed_off(t)
            (self.root / "docs/agent/tasks" / t / "HANDOFF.md").unlink()

        @case("no record, legacy handoff")
        def _(t):
            p = self.root / "docs/agent/tasks" / t / "HANDOFF.md"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("Worktree / branch: x / " + wf.git(self.root, "branch", "--show-current")
                         + "\nHEAD: " + wf.git(self.root, "rev-parse", "HEAD")[:9] + "\n")

        @case("no record, no handoff")
        def _(t):
            pass

        @case("released without a handoff")
        def _(t):
            self.ok("release", t, "--worktree", f"path:{self.root}", "--apply")

        for i, (name, setup) in enumerate(cases.items()):
            t = f"c{i}"
            with self.subTest(name):
                setup(t)
                code, h = self.status(t)
                dry, out = self.cli("switch", t, "claude", "--worktree", f"path:{self.root}",
                                    "--dry-run")
                self.assertEqual(h["matches"] == "yes", dry == wf.OK, (h, out))
                self.assertEqual(code == wf.CHANGES, h["matches"] == "no", h)
                git(self.root, "status", "--porcelain")  # the fixtures leave the repo usable


class LaunchLockTests(OwnerFiles):
    """RC2 (F2): from the pending lease to the recorded outcome the launching process holds a
    flock, and no command takes the lease over while it is held. Real aw processes."""

    def setUp(self):
        super().setUp()
        self.go = self.tmp / "go"
        (self.bin / "orca").write_text(tf.FAKE_ORCA.replace(
            '[ -n "$ORCA_SLEEP" ] && sleep "$ORCA_SLEEP"',
            'while [ -n "$GO" ] && [ ! -e "$GO" ]; do sleep 0.05; done'))
        self.proc_env = dict(self.env, PATH=f"{self.bin}:{os.environ['PATH']}")
        self.procs = []
        self.addCleanup(self.reap)

    def reap(self):
        self.go.touch()
        for p in self.procs:
            if p.poll() is None:
                p.kill()
            try:
                p.communicate()
            except ValueError:  # already collected by the test
                pass

    def switch_proc(self, task="t1", block=False, **extra):
        env = dict(self.proc_env, **({"GO": str(self.go)} if block else {}), **extra)
        p = subprocess.Popen(
            [sys.executable, str(tf.SCRIPT), "switch", task, "claude", "--home", str(self.home),
             "--worktree", f"path:{self.root}"], env=env, cwd=self.root,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.procs.append(p)
        return p

    def wait_for(self, cond, what, seconds=20):
        end = time.time() + seconds
        while time.time() < end:
            if cond():
                return
            time.sleep(0.05)
        self.fail(f"timed out waiting for {what}")

    def released(self, task="t1"):
        self.started(task)
        self.handed_off(task)
        return self.launches()

    def test_a_recovery_during_the_budget_wait_cannot_let_two_launchers_through(self):
        before = self.released()
        ledger = wf._scope_file(self.home, self.env, wf._task_scope("t1", self.root))
        with wf._locked(ledger):  # the budget wait of both switches is open-ended
            a = self.switch_proc()
            time.sleep(2)
            self.assertIsNone(a.poll(), "switch A should wait for the budget ledger")
            code, out = self.cli("release", "t1", "--worktree", f"path:{self.root}", "--apply")
            self.assertEqual(code, wf.OK, out)
            self.assertIn("already released", out)  # nothing was written yet: nothing to recover
            b = self.switch_proc()
            time.sleep(2)
        outs = [p.communicate(timeout=60)[0] for p in (a, b)]
        self.assertEqual(sorted([a.returncode, b.returncode]), [wf.OK, wf.REFUSED], outs)
        self.assertEqual(self.launches(), before + 1)

    def test_a_live_launcher_cannot_be_released_forced_or_mistaken_for_a_dead_one(self):
        before = self.released()
        a = self.switch_proc(block=True)
        self.wait_for(lambda: self.launches() == before + 1, "switch A to reach orca")
        self.assertEqual(self.record()["current"]["launch"], "pending")
        code, out = self.cli("release", "t1", "--worktree", f"path:{self.root}", "--apply")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("is being launched by another aw process right now", out)
        self.assertEqual(self.record()["current"]["status"], "active")
        code, out = self.cli("sessions")
        self.assertIn("launch pending (aw is launching it now)", out)
        self.assertNotIn("aw stopped", out)
        self.assertIn("aw is launching it now", self.cli("status", "t1")[1])
        with mock.patch.object(wf, "_confirm_force") as confirm:
            out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}",
                               "--force")
        confirm.assert_not_called()  # nobody is asked to force a live launch
        self.assertIn("is being launched by another aw process right now", out)
        self.go.touch()
        out = a.communicate(timeout=60)[0]
        self.assertEqual(a.returncode, wf.OK, out)
        self.assertEqual(self.record()["current"]["launch"], "started")
        self.assertEqual(self.launches(), before + 1)

    def test_a_launcher_that_died_can_be_recovered_without_force(self):
        before = self.released()
        a = self.switch_proc(block=True)
        self.wait_for(lambda: self.launches() == before + 1, "switch A to reach orca")
        a.kill()
        self.go.touch()  # the orphaned fake orca (it holds A's pipe) and later launches finish
        a.communicate()
        code, out = self.cli("sessions")
        self.assertIn("aw stopped during the launch", out)
        self.assertNotIn("aw is launching it now", out)
        code, out = self.cli("release", "t1", "--worktree", f"path:{self.root}", "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertEqual(self.record()["current"]["status"], "released")
        self.ok("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertEqual(self.launches(), before + 2)

    # ----- review round 3, finding 2: the lock follows the orca child, not aw
    def slow_orca(self, daemon=False):
        """A fake orca that signals it was entered and waits for the gate BEFORE it logs its
        launch; with `daemon` it leaves a background process behind and exits."""
        script = ('#!/bin/sh\n' + tw.SHOW_OK + '\n[ -n "$ENTERED" ] && touch "$ENTERED"\n'
                  'while [ -n "$GO" ] && [ ! -e "$GO" ]; do sleep 0.05; done\n'
                  'for a in "$@"; do printf \'%s\\n--\\n\' "$a"; done >> "$ORCA_LOG"\n'
                  'echo "==LAUNCH==" >> "$ORCA_LOG"\n')
        if daemon:
            script += ('sleep 300 </dev/null >/dev/null 2>&1 &\necho $! > "$DAEMON"\n')
        (self.bin / "orca").write_text(script + 'exit "${ORCA_EXIT:-0}"\n')
        self.entered, self.daemon = self.tmp / "entered", self.tmp / "daemon"
        self.extra = {"ENTERED": str(self.entered), "DAEMON": str(self.daemon)}
        self.addCleanup(self.kill_daemon)

    def kill_daemon(self):
        try:
            os.kill(int(self.daemon.read_text()), 9)
        except (OSError, ValueError, AttributeError):
            pass

    def busy(self):
        return wf._launch_busy(self.path())

    def test_a_killed_aw_does_not_free_the_lock_while_its_orca_child_lives(self):
        before = self.released()
        self.slow_orca()
        a = self.switch_proc(block=True, **self.extra)
        self.wait_for(self.entered.exists, "orca to be entered")
        self.assertEqual(self.record()["current"]["launch"], "pending")
        a.kill()
        a.wait()
        self.assertTrue(self.busy(), "the orca child is alive: the lock must be held")
        code, out = self.cli("release", "t1", "--worktree", f"path:{self.root}", "--apply")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("is being launched by another aw process right now", out)
        self.assertEqual(self.launches(), before)
        with mock.patch.object(wf, "_confirm_force") as confirm:
            out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}",
                               "--force")
        confirm.assert_not_called()
        out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertEqual(self.launches(), before)
        self.go.touch()  # the orphan dispatches; only then is the launch over
        self.wait_for(lambda: self.launches() == before + 1 and not self.busy(),
                      "the orphan to dispatch and the lock to free")
        code, out = self.cli("release", "t1", "--worktree", f"path:{self.root}", "--apply")
        self.assertEqual(code, wf.OK, out)
        self.ok("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertEqual(self.launches(), before + 2)

    def test_a_daemon_left_behind_by_orca_does_not_hold_the_lock(self):
        before = self.released()
        self.slow_orca(daemon=True)
        self.go.touch()
        a = self.switch_proc(block=True, **self.extra)
        out = a.communicate(timeout=60)[0]
        self.assertEqual(a.returncode, wf.OK, out)
        self.assertEqual(self.launches(), before + 1)
        os.kill(int(self.daemon.read_text()), 0)  # the daemon is alive
        self.assertFalse(self.busy(), "a descendant of orca must not hold the launch lock")
        self.assertEqual(self.record()["current"]["launch"], "started")

    def test_start_holds_the_lock_while_orca_runs_after_aw_is_killed(self):
        self.slow_orca()
        env = dict(self.proc_env, GO=str(self.go), **self.extra)
        a = subprocess.Popen([sys.executable, str(tf.SCRIPT), "start", "t7", "codex", "x",
                              "--home", str(self.home)], env=env, cwd=self.root,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.procs.append(a)
        self.wait_for(self.entered.exists, "orca to be entered")
        a.kill()
        a.wait()
        self.assertTrue(wf._launch_busy(self.path("t7")))
        self.go.touch()
        self.wait_for(lambda: not wf._launch_busy(self.path("t7")), "the lock to free")

    def test_dry_runs_create_no_launch_lock(self):
        self.ok("start", "t9", "codex", "x", "--dry-run")
        self.assertFalse(self.owners().exists())
        self.handed_off("t2")
        self.ok("switch", "t2", "claude", "--worktree", f"path:{self.root}", "--dry-run")
        self.ok("sessions")
        self.ok("status", "t2")
        self.assertEqual([p.name for p in self.owners().glob("*.launch")], [])

    def test_a_launch_lock_that_is_not_a_regular_file_refuses_the_launch(self):
        self.released()
        self.path().with_suffix(".launch").unlink()
        os.mkfifo(self.path().with_suffix(".launch"))
        before = self.launches()
        out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertIn(".launch is not a regular file", out)
        self.assertEqual(self.launches(), before)
        self.assertEqual(self.record()["current"]["status"], "released")


class LaunchHolderTests(unittest.TestCase):
    """The holder between aw and orca (finding 2): exit status and signals pass through, stdin and
    stdout are orca's own, a start that fails is reported, Ctrl-C reaches orca once. Real
    processes and a real pty; temp dirs only."""

    HARNESS = (
        "import fcntl, os, sys\n"
        "sys.path.insert(0, %r)\n"
        "import workflow as wf\n"
        "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "try:\n"
        "    rc = wf._run_held(sys.argv[2], sys.argv[3:], dict(os.environ), fd)\n"
        "except KeyboardInterrupt:\n"
        "    print('HARNESS-INTERRUPTED', flush=True); sys.exit(130)\n"
        "except OSError as exc:\n"
        "    print('HARNESS-OSERROR', exc, flush=True); sys.exit(99)\n"
        "print('HARNESS-RC', rc, flush=True)\n"
        "sys.exit(0)\n") % str(Path(wf.__file__).resolve().parent)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aw-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.owner, self.lock = self.tmp / "t.json", self.tmp / "t.launch"
        self.addCleanup(self.reap)
        self.procs = []

    def reap(self):
        for p in self.procs:
            if p.poll() is None:
                p.kill()
                p.wait()
            if p.stdout:
                p.stdout.close()

    def orca(self, body):
        path = self.tmp / "fake-orca"
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)
        return str(path)

    def busy(self):
        return wf._launch_busy(self.owner)

    def run_harness(self, exe, *args, **kw):
        return subprocess.run([sys.executable, "-c", self.HARNESS, str(self.lock), exe, *args],
                              capture_output=True, text=True, timeout=60, **kw)

    def wait_for(self, cond, what, seconds=20):
        end = time.time() + seconds
        while time.time() < end:
            if cond():
                return
            time.sleep(0.05)
        self.fail(f"timed out waiting for {what}")

    def test_the_exit_status_of_orca_is_the_status_aw_sees(self):
        for code in (0, 1, 7, 130, 255):
            with self.subTest(code=code):
                r = self.run_harness(self.orca(f"exit {code}\n"))
                self.assertIn(f"HARNESS-RC {code}", r.stdout, r)
        self.assertFalse(self.busy())

    def test_a_signal_death_of_orca_is_the_same_signal_for_aw(self):
        for name, num in (("KILL", 9), ("TERM", 15), ("HUP", 1), ("SEGV", 11)):
            with self.subTest(sig=name):
                r = self.run_harness(self.orca(f"kill -{name} $$\nsleep 5\n"))
                self.assertIn(f"HARNESS-RC {-num}", r.stdout, r)
        self.assertFalse(self.busy())

    def test_stdin_and_stdout_are_orcas_own(self):
        r = self.run_harness(self.orca('cat\necho to-stderr >&2\nexit 3\n'),
                             input="line one\nline two\n")
        self.assertEqual(r.stdout, "line one\nline two\nHARNESS-RC 3\n", r)
        self.assertEqual(r.stderr, "to-stderr\n", r)

    def test_orca_that_cannot_start_is_reported_and_holds_nothing(self):
        r = self.run_harness(str(self.tmp / "missing"))
        self.assertIn("HARNESS-OSERROR", r.stdout, r)
        self.assertEqual(r.returncode, 99)
        self.assertFalse(self.busy())

    def test_the_lock_is_held_while_orca_runs_and_not_by_what_it_leaves(self):
        gate, pidfile = self.tmp / "gate", self.tmp / "pid"
        exe = self.orca(f'sleep 300 </dev/null >/dev/null 2>&1 &\necho $! > "{pidfile}"\n'
                        f'while [ ! -e "{gate}" ]; do sleep 0.05; done\nexit 0\n')
        p = subprocess.Popen([sys.executable, "-c", self.HARNESS, str(self.lock), exe],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.procs.append(p)
        self.wait_for(pidfile.exists, "orca to start")
        self.addCleanup(lambda: os.kill(int(pidfile.read_text()), 9))
        self.assertTrue(self.busy())
        p.kill()
        p.wait()
        self.assertTrue(self.busy(), "aw is dead, orca is alive")
        gate.touch()
        self.wait_for(lambda: not self.busy(), "the lock to free once orca exited")
        os.kill(int(pidfile.read_text()), 0)  # its daemon still lives, and does not hold it

    def test_sigterm_and_sighup_sent_to_the_holder_reach_orca(self):
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig):
                mark = self.tmp / f"got{int(sig)}"
                exe = self.orca(f'trap \'echo got > "{mark}"; exit 4\' TERM HUP\n'
                                'while :; do sleep 0.05; done\n')
                p = subprocess.Popen([sys.executable, "-c", self.HARNESS, str(self.lock), exe],
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                self.procs.append(p)
                self.wait_for(self.busy, "the lock to be taken")
                time.sleep(0.5)  # orca is installed its traps
                holder = subprocess.run(["pgrep", "-P", str(p.pid)], capture_output=True,
                                        text=True).stdout.split()
                self.assertEqual(len(holder), 1, holder)
                os.kill(int(holder[0]), sig)
                out = p.communicate(timeout=30)[0]
                self.assertTrue(mark.exists(), out)
                self.assertIn("HARNESS-RC 4", out)

    def pty_run(self, exe, send, seconds=20):
        """Run the harness on a pty as the foreground process group, send `send` bytes once the
        lock is held, and return (output, exit status)."""
        pid, master = pty.fork()
        if pid == 0:  # the child: a session leader with the pty as its controlling terminal
            signal.signal(signal.SIGINT, signal.SIG_DFL)  # a test run in the background ignores it
            os.execv(sys.executable, [sys.executable, "-c", self.HARNESS, str(self.lock), exe])
        self.addCleanup(self.kill_pty, pid)
        if send:  # orca touches `ready` once its traps are set
            self.wait_for((self.tmp / "ready").exists, "orca to be ready")
            self.assertTrue(self.busy())
        for chunk in send:
            os.write(master, chunk)
            time.sleep(1.0)
        out, end = b"", time.time() + seconds
        while time.time() < end:  # until aw is gone (orca may outlive it, holding the pty)
            if select.select([master], [], [], 0.2)[0]:
                try:
                    data = os.read(master, 4096)
                except OSError:
                    break
                if not data:
                    break
                out += data
            elif os.waitpid(pid, os.WNOHANG) != (0, 0):
                break
        status = None
        for _ in range(100):  # bounded: a harness that never ended is a failure, not a hang
            try:
                done, status = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:  # collected above
                break
            if done:
                break
            time.sleep(0.1)
        else:
            self.fail("aw (the harness) did not end: " + out.decode(errors="replace"))
        return out.decode(errors="replace"), status

    @staticmethod
    def kill_pty(pid):
        try:
            os.kill(pid, 9)
            os.waitpid(pid, 0)
        except OSError:  # already gone and collected
            pass

    def test_ctrl_c_reaches_orca_once_and_the_lock_follows_orca(self):
        count = self.tmp / "ints"
        exe = self.orca(f'trap \'echo x >> "{count}"; exit 130\' INT\n'
                        f'touch "{self.tmp}/ready"\nwhile :; do sleep 0.05; done\n')
        out, status = self.pty_run(exe, [b"\x03"])
        self.assertEqual(count.read_text().count("x"), 1, out)  # once: not forwarded again
        self.assertIn("HARNESS-INTERRUPTED", out)  # aw is interrupted as it was before
        self.assertFalse(self.busy())

    def test_ctrl_c_that_orca_ignores_ends_with_a_terminate_and_never_frees_the_lock_early(self):
        mark = self.tmp / "term"
        exe = self.orca(f'trap \'\' INT\ntrap \'echo t > "{mark}"; exit 0\' TERM\n'
                        f'touch "{self.tmp}/ready"\nwhile :; do sleep 0.05; done\n')
        out, status = self.pty_run(exe, [b"\x03"])
        self.assertTrue(mark.exists(), out)  # aw asked it to stop after the grace
        self.assertIn("HARNESS-INTERRUPTED", out)
        self.assertFalse(self.busy())

    def test_a_second_ctrl_c_leaves_aw_and_the_lock_stays_with_orca(self):
        gate = self.tmp / "gate"
        exe = self.orca(f'trap \'\' INT TERM HUP\ntouch "{self.tmp}/ready"\n'
                        f'while [ ! -e "{gate}" ]; do sleep 0.05; done\n')
        out, status = self.pty_run(exe, [b"\x03", b"\x03"], seconds=5)
        self.assertTrue(self.busy(), out)  # aw is gone; orca (and its holder) are not
        gate.touch()
        self.wait_for(lambda: not self.busy(), "the lock to free once orca ended")

    def test_orca_sees_the_terminal_aw_has(self):
        mark = self.tmp / "tty"
        exe = self.orca(f'[ -t 0 ] && [ -t 1 ] && [ -t 2 ] && echo tty > "{mark}"\nexit 0\n')
        out, status = self.pty_run(exe, [])
        self.assertTrue(mark.exists(), out)


class TookOverTests(OwnerFiles):
    """RC6 (F9): the handoff a switch took over from is part of its lease, fixed at acquire and
    kept by every release; a started lease cannot release with that handoff again."""

    def write(self, rel, text=None, extra=""):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text or f"branch: main\nHEAD: {wf.git(self.root, 'rev-parse', 'HEAD')[:9]}\n"
                     + extra)
        return p

    def rel(self, *extra):
        return self.cli("release", "t1", "--worktree", f"path:{self.root}", *extra, "--apply")

    def took_over(self, p):
        self.started()
        self.ok("release", "t1", "--worktree", f"path:{self.root}", "--handoff", str(p), "--apply")
        self.ok("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        cur = self.record()["current"]
        self.assertEqual((cur["launch"], cur["took_over"]["kind"]), ("started", "local"))

    def test_the_identity_survives_a_release_with_a_new_handoff_and_a_restore(self):
        h = self.write("notes/h.md")
        original = h.read_text()
        self.took_over(h)
        h.write_text(original + "finished the work\n")  # a new version of the handoff
        code, out = self.rel("--handoff", str(h))
        self.assertEqual(code, wf.OK, out)
        self.assertIsNotNone(self.record()["current"]["took_over"])
        h.write_text(original)  # restore the handoff the lease took over from
        code, out = self.rel("--handoff", str(h))
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("took over from", out)
        self.assertNotEqual(self.record()["current"]["handoff"]["sha256"],
                            wf.hashlib.sha256(original.encode()).hexdigest())

    def test_a_release_without_a_handoff_does_not_forget_it_either(self):
        h = self.write("notes/h.md")
        self.took_over(h)
        self.assertEqual(self.rel()[0], wf.OK)  # no artifact: nothing recorded
        self.assertIsNone(self.record()["current"]["handoff"])
        code, out = self.rel("--handoff", str(h))
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("took over from", out)

    def test_the_same_content_at_another_path_is_the_same_handoff(self):
        h = self.write("notes/h.md")
        self.took_over(h)
        text = h.read_text()
        h.unlink()
        copy = self.write("notes/copy.md", text=text)
        self.assertEqual(self.rel("--handoff", str(copy))[0], wf.REFUSED)

    def test_a_failed_launch_may_release_with_the_handoff_it_took_over_from(self):
        h = self.write("notes/h.md")
        self.started()
        self.ok("release", "t1", "--worktree", f"path:{self.root}", "--handoff", str(h), "--apply")
        self.cli("switch", "t1", "claude", "--worktree", f"path:{self.root}",
                 env=dict(self.env, ORCA_EXIT="1"))
        cur = self.record()["current"]
        self.assertEqual((cur["launch"], cur["took_over"] is not None), ("unknown", True))
        self.assertEqual(self.rel("--handoff", str(h))[0], wf.OK)
        self.ok("switch", "t1", "claude", "--worktree", f"path:{self.root}")

    def test_a_github_comment_is_the_same_handoff_whatever_its_owner_case_or_zeros(self):
        tw.git(self.root, "remote", "add", "origin", "https://github.com/o/r.git")
        self.ok("start", "42", "codex")
        rel = lambda url: self.cli("release", "42", "--worktree", f"path:{self.root}",  # noqa: E731
                                   "--handoff", url, "--apply")
        self.assertEqual(rel("https://github.com/o/r/issues/42#issuecomment-123")[0], wf.OK)
        self.ok("switch", "42", "claude", "--worktree", f"path:{self.root}")
        self.assertEqual(self.record("42")["current"]["took_over"], {"kind": "github", "id": "123"})
        for url in ("https://github.com/O/r/issues/42#issuecomment-123",
                    "https://github.com/o/r/issues/42#issuecomment-0123",
                    "https://github.com/o/R/issues/42#issuecomment-00000123"):
            code, out = rel(url)
            self.assertEqual(code, wf.REFUSED, (url, out))
            self.assertIn("took over from", out)
        self.assertEqual(rel("https://github.com/o/r/issues/42#issuecomment-124")[0], wf.OK)


class RecordHardeningTests(OwnerFiles):
    """Review P2 15b, 16 and 17: what the tool prints to recover, state that is canonical or
    refused (never a crash or a hang), and a record that stays writable."""

    def setUp(self):
        super().setUp()
        self.proc_env = dict(self.env, PATH=f"{self.bin}:{os.environ['PATH']}")

    def use_handoff_helpers(self):
        self.write_handoff = tf.HandoffVerificationTests.write_handoff.__get__(self)
        self.hf_path = tf.HandoffVerificationTests.hf_path.__get__(self)

    def sessions_proc(self, timeout=15):
        p = subprocess.run([sys.executable, str(tf.SCRIPT), "sessions", "--home", str(self.home)],
                           env=self.proc_env, cwd=self.root, capture_output=True, text=True,
                           timeout=timeout)
        return p.returncode, p.stdout + p.stderr

    def raw_record(self, mutate, task="t1"):
        """Write the record of `task` as it is, after `mutate`, bypassing the writer's checks."""
        doc = self.record(task)
        mutate(doc)
        wf.atomic_write(self.path(task), (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode(),
                        0o600)

    # -- 15b: the recovery printed after a failed forced switch
    def test_a_failed_forced_switch_prints_a_recovery_that_works(self):
        self.started()
        person = tf.ForceTests.person.__get__(self)
        self.person = person  # reuse the tests' fake terminal
        person("t1")
        before = self.launches()
        code, out = self.cli("switch", "t1", "claude", "--worktree", f"path:{self.root}",
                             "--force", env=dict(self.env, ORCA_EXIT="1"))
        self.assertEqual(code, wf.REFUSED, out)
        self.assertEqual(self.launches(), before + 1)
        self.assertIn("rerun the same aw switch command with --force", out)
        self.assertNotIn("aw release", out)  # releasing a forced lease leaves no handoff to switch from
        self.assertEqual(self.record()["current"]["launch"], "unknown")
        person("t1")  # the person runs what it says, and the launch goes through
        code, out = self.cli("switch", "t1", "claude", "--worktree", f"path:{self.root}",
                             "--force")
        self.assertEqual(code, wf.OK, out)
        self.assertEqual((self.launches(), self.record()["current"]["launch"]),
                         (before + 2, "started"))

    # -- 16
    def test_a_key_with_a_leading_zero_is_not_a_valid_key(self):
        for key in ("01:2", "1:02", "00:0", "1:", ":1", "1:2:3", "-1:2", "1" * 31 + ":1"):
            d = wfowner.acquire(None, wfowner.lease("0123456789abcdef", "switch", "implementer",
                                "claude", None, None, "name:t", "/wt", key, None, None, 1),
                                "t", "t@abcd1234", "/repo")
            with self.assertRaises(wfowner.Invalid, msg=key):
                wfowner.check(d)
        d["current"]["key"] = "0:7"
        wfowner.check(d)

    def test_a_record_with_a_padded_key_is_unreadable_not_a_second_writer_slot(self):
        self.put()
        self.raw_record(lambda d: d["current"].update(key="0" + d["current"]["key"]))
        self.use_handoff_helpers()
        self.write_handoff("t2")
        out = self.refused("release", "t2", "--worktree", f"path:{self.root}", "--apply")
        self.assertIn("is unreadable", out)

    def test_an_unbound_start_without_a_repository_is_invalid(self):
        d = wfowner.acquire(None, wfowner.lease("0123456789abcdef", "start", "implementer",
                            "claude", None, None, "name:t", None, None, None, None, 1),
                            "t", "t@norepo", None)
        with self.assertRaises(wfowner.Invalid):
            wfowner.check(d)
        d["repo"] = "/repo"
        wfowner.check(d)

    def test_existing_elements_that_are_not_keys_are_invalid_not_a_crash(self):
        for bad in ([{}], [[1]], [None], [1, 2], [["1:2"]]):
            d = wfowner.acquire(None, wfowner.lease("0123456789abcdef", "start", "implementer",
                                "claude", None, None, "name:t", None, None, None, None, 1,
                                existing=["1:2"]), "t", "t@abcd1234", "/repo")
            d["current"]["existing"] = bad
            with self.assertRaises(wfowner.Invalid, msg=bad):
                wfowner.check(d)
        self.started()
        self.raw_record(lambda d: d["current"].update(existing=[{}]))
        code, out = self.cli("sessions")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("unreadable", out)

    def test_an_owner_record_that_is_a_fifo_does_not_block_a_command(self):
        self.started()
        p = self.path()
        p.unlink()
        os.mkfifo(p)
        code, out = self.sessions_proc()  # TimeoutExpired here means it blocked
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("unreadable", out)

    def test_a_stored_time_outside_the_calendar_does_not_crash_status(self):
        self.started()
        self.ok("context", "--provider", "codex", "--tokens", "50000", "--session", "k1", "--apply")
        f = wf.state_dir(self.home, self.env) / "context" / "k1.json"
        doc = json.loads(f.read_text())
        doc["observed_at"] = 10 ** 12
        f.write_text(json.dumps(doc))
        code, out = self.cli("status", "t1", "--session", "k1", "--worktree", f"path:{self.root}")
        self.assertIn("observed invalid time", out, out)
        code, out = self.cli("status", "t1", "--session", "k1", "--json",
                             "--worktree", f"path:{self.root}")
        self.assertEqual(json.loads(out)["context"]["observed_at"], 10 ** 12)
        self.assertEqual(wf._ts(10 ** 12), "invalid time")
        self.assertEqual(wf._ts(10 ** 30), "invalid time")

    # -- 17
    def padded(self, doc, width):
        for h in doc["history"]:
            h["worktree"] = "/" + "a" * width
        return doc

    def seed_big(self):
        """An active record whose history fills the 64 KiB limit to within a few hundred bytes."""
        self.put()
        doc = self.record()
        cur = doc["current"]
        for i in range(wfowner.HISTORY_MAX):
            old = dict(cur, lease=f"{i:016x}", ended="released", status="released",
                       stamp={"branch": None, "head": "a" * 40, "dirty": False,
                              "fingerprint": None}, released_at=cur["acquired_at"])
            doc["history"].append(old)
        width = 100
        while True:
            size = len(json.dumps(self.padded(doc, width + 1), indent=2, sort_keys=True)) + 1
            if size > wf.OWNER_MAX - 300:
                break
            width += 1
        self.padded(doc, width)
        data = (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode()
        self.assertLessEqual(len(data), wf.OWNER_MAX)
        wf.atomic_write(self.path(), data, 0o600)
        wf._read_owner(self.path())  # the seed is a valid record
        return len(data)

    def test_a_record_near_the_size_limit_still_releases_by_dropping_old_history(self):
        size = self.seed_big()
        self.assertGreater(size, wf.OWNER_MAX - 400)
        self.use_handoff_helpers()
        self.write_handoff()
        code, out = self.cli("release", "t1", "--worktree", f"path:{self.root}", "--apply")
        self.assertEqual(code, wf.OK, out)
        doc = self.record()
        self.assertEqual(doc["current"]["status"], "released")
        self.assertLess(len(doc["history"]), wfowner.HISTORY_MAX)
        self.assertLessEqual(len(self.path().read_bytes()), wf.OWNER_MAX)

    def test_a_record_that_does_not_fit_even_without_history_is_still_refused(self):
        self.started()
        doc = self.record()
        doc["current"]["selector"] = "x" * 1024
        doc["current"]["handoff"] = None
        with mock.patch.object(wf, "OWNER_MAX", 200), self.assertRaises(wf.Refused):
            wf._write_owner(self.path(), doc)

    def test_a_re_release_records_when_it_happened(self):
        self.started()
        self.use_handoff_helpers()
        self.write_handoff()
        rel = lambda: self.cli("release", "t1", "--worktree", f"path:{self.root}",  # noqa: E731
                               "--apply")
        self.assertEqual(rel()[0], wf.OK)
        first = self.record()["current"]
        self.hf_path().write_text(self.hf_path().read_text() + "more notes\n")
        with mock.patch.object(wf.time, "time", return_value=time.time() + 100):
            self.assertEqual(rel()[0], wf.OK)
        cur = self.record()["current"]
        self.assertEqual(cur["released_at"], cur["handoff"]["at"])
        self.assertGreaterEqual(cur["released_at"], first["released_at"] + 99)


if __name__ == "__main__":
    unittest.main()
