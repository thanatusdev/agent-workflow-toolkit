"""Fencing `aw start` and `aw switch` with ownership leases (issue #59). Temp dirs, a fake HOME and
a fake orca only: no real agent is ever launched."""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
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
SCRIPT = Path(wf.__file__).resolve()

# every launch appends its arguments and a marker; ORCA_SLEEP holds the launch, ORCA_EXIT fails it
FAKE_ORCA = ('#!/bin/sh\n' + tw.SHOW_OK + '\n'
             'for a in "$@"; do printf \'%s\\n--\\n\' "$a"; done >> "$ORCA_LOG"\n'
             'echo "==LAUNCH==" >> "$ORCA_LOG"\n'
             '[ -n "$ORCA_SLEEP" ] && sleep "$ORCA_SLEEP"\n'
             'exit "${ORCA_EXIT:-0}"\n')


# the fake orca of the tests that need a start to really create a worktree: `worktree create` adds a real git worktree under
# $WTS (and may run $NESTED, another aw command, before it returns); `worktree show` answers
# with $WTS/<name> (or fails, or names $SHOW_PATH); every launch is logged
BINDING_ORCA = """#!/bin/sh
case "$2" in
  create)
    while [ $# -gt 0 ]; do
      [ "$1" = --name ] && name=$2
      [ "$1" = --branch ] && br=$2
      shift
    done
    d="$WTS/$name"
    [ -n "$PRE_FAIL" ] && exit 1
    "$GIT" -C "$ROOT" worktree add -q -b "$br" "$d" || exit 1
    echo "==LAUNCH==" >> "$ORCA_LOG"
    [ -n "$NESTED" ] && /bin/sh "$NESTED" "$d" >> "$NEST_OUT" 2>&1
    exit "${CREATE_EXIT:-0}" ;;
  show)
    [ -n "$SHOW_FAIL" ] && exit 1
    if [ -n "$SHOW_PATH" ]; then p="$SHOW_PATH"; else p="$WTS/${4#*:}"; fi
    printf '{"result": {"worktree": {"path": "%s"}}}' "$p"; exit 0 ;;
  *) echo "==LAUNCH==" >> "$ORCA_LOG"; exit "${LAUNCH_EXIT:-0}" ;;
esac
"""


class FenceBase(tw.Base):
    def setUp(self):
        super().setUp()
        self.log = self.tmp / "orca.log"
        orca = self.bin / "orca"
        orca.write_text(FAKE_ORCA)
        orca.chmod(0o755)
        self.env["ORCA_LOG"] = str(self.log)
        self.root = self.tmp / "repo"
        self.root.mkdir()
        tw.git(self.root, "init", "-q", "-b", "main")
        self.commit("init")
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)

    def commit(self, msg="c"):
        tw.git(self.root, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
               "commit", "-q", "--allow-empty", "-m", msg)

    def real_orca(self):
        """A fake orca whose `worktree create` makes a real linked worktree under self.wts."""
        self.wts = self.tmp / "wts"
        self.wts.mkdir(exist_ok=True)
        orca = self.bin / "orca"
        orca.write_text(BINDING_ORCA)
        orca.chmod(0o755)
        self.env.update(PATH=f"{self.bin}:{os.environ['PATH']}", WTS=str(self.wts),
                        ROOT=str(self.root), GIT=shutil.which("git"))

    def new_worktree(self, name):
        d = self.wts / name
        tw.git(self.root, "worktree", "add", "-q", "-b", f"br-{name}", str(d))
        return d

    def started_new(self, task="t1", agent="codex"):
        """aw start with a fake orca that really creates the worktree; returns its path."""
        self.real_orca()
        self.ok("start", task, agent, "do", "it")
        self.bind_started(task, self.wts / wf.worktree_name(task))
        return self.wts / task

    def bind_started(self, task, d):
        """What the writer's own `aw release` from its worktree does to a provisional start
        lease before the lease is released: it names the worktree (aw never guesses it)."""
        path = self.path(task)
        doc = wf._read_owner(path)
        ck = wf._checkout(d)
        wf._write_owner(path, wfowner.bind(doc, doc["current"]["lease"], ck.top, ck.key,
                                           wf.git(d, "branch", "--show-current"),
                                           wf.git(d, "rev-parse", "HEAD")))

    def handed_off_in(self, d, task, held=False):
        """Release `task` in `d`. `held`: while another task still holds `d`, which release now
        refuses; this builds that state anyway, as a race or a hand-edited record would."""
        d = Path(d)
        p = d / "docs/agent/tasks" / task / "HANDOFF.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        branch = wf.git(d, "branch", "--show-current")
        p.write_text(f"branch: {branch}\nHEAD: {wf.git(d, 'rev-parse', 'HEAD')[:9]}\n")
        with (mock.patch.object(wf, "_cross_task", lambda *a, **k: None) if held
              else contextlib.nullcontext()):
            self.ok("release", task, "--worktree", f"path:{d}", "--handoff", str(p), "--apply")

    def launches(self):
        return self.log.read_text().count("==LAUNCH==") if self.log.exists() else 0

    def last_prompt(self):
        text = self.log.read_text().split("==LAUNCH==\n")[-2]
        args = text.split("\n--\n")
        return args[args.index("--prompt") + 1]

    def path(self, task="t1", repo=None):
        return wf._owner_file(self.home, self.env, wf._owner_scope(task, wf._checkout(repo or self.root).common))

    def record(self, task="t1"):
        return wf._read_owner(self.path(task))

    def owners(self):
        return self.tmp / "state" / "owners"

    def ok(self, *argv, env=None):
        code, out = self.cli(*argv, env=env)
        self.assertEqual(code, wf.OK, out)
        return out

    def refused(self, *argv, env=None):
        code, out = self.cli(*argv, env=env)
        self.assertEqual(code, wf.REFUSED, out)
        return out

    def started(self, task="t1", agent="codex"):
        self.ok("start", task, agent, "do", "it")

    def put(self, task="t1", launch="started", status="active", via="start", worktree=True,
            handoff=None):
        top, key = wf._checkout(self.root)[:2]
        cur = wfowner.lease("0123456789abcdef", via, "implementer", "claude", None, None,
                            f"name:{task}", top if worktree else None, key if worktree else None,
                            "main", wf.git(self.root, "rev-parse", "HEAD"), 1, handoff)
        cur["launch"] = launch
        doc = wfowner.acquire(None, cur, task, wf._owner_scope(task, wf._checkout(self.root).common), wf._checkout(self.root).common)
        wf._write_owner(self.path(task), doc)


class DuplicateWriterTests(FenceBase):
    def test_start_then_start_is_refused_naming_the_owner(self):
        self.started()
        out = self.refused("start", "t1", "claude", "again")
        for word in ("active writer", "codex", "lease ", "session reference: not recorded",
                     "aw release t1", "--force", "do not release or force"):
            self.assertIn(word, out)
        self.assertEqual(self.launches(), 1)

    def test_start_then_switch_is_refused(self):
        self.started()
        out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertIn("active writer", out)
        self.assertEqual(self.launches(), 1)

    def test_a_second_task_cannot_take_a_worktree_a_start_just_launched_into(self):
        # amendment A: start made the worktree inside orca; its lease must name it at once
        wt = self.started_new("t1")
        cur = self.record("t1")["current"]
        top, key = wf._checkout(wt)[:2]
        self.assertEqual((cur["worktree"], cur["key"], cur["launch"]), (top, key, "started"))
        self.handed_off_in(wt, "t2", held=True)
        out = self.refused("switch", "t2", "claude", "--worktree", f"path:{wt}")
        self.assertIn("worktree", out)
        self.assertIn("held by task t1", out)
        self.assertIn("one writer per worktree", out)
        self.assertEqual(self.launches(), 1)

    def test_start_in_an_unresolvable_worktree_keeps_the_lease_and_says_so(self):
        orca = self.bin / "orca"  # `worktree show` finds nothing
        orca.write_text(FAKE_ORCA.replace(tw.SHOW_OK, '[ "$2" = show ] && exit 1'))
        out = self.ok("start", "t1", "codex", "x")
        self.assertIn("lease stays provisional", out)
        cur = self.record("t1")["current"]
        self.assertEqual((cur["status"], cur["launch"], cur["worktree"], cur["key"]),
                         ("active", "started", None, None))
        self.refused("start", "t1", "codex", "x")  # still fenced by task

    def test_the_same_worktree_through_alias_and_subdirectory_is_refused(self):
        wt = self.started_new("t1")
        (wt / "sub").mkdir()
        alias = self.tmp / "alias"
        alias.symlink_to(wt)
        for sel in (f"path:{alias}", f"path:{wt / 'sub'}", f"path:{alias / 'sub'}"):
            self.handed_off_in(wt, "t2", held=True)
            out = self.refused("switch", "t2", "claude", "--worktree", sel)
            self.assertIn("held by task t1", out, sel)
        self.assertEqual(self.launches(), 1)

    def test_a_nested_repository_is_its_own_worktree(self):
        self.started("t1")
        nested = self.root / "nested"
        nested.mkdir()
        tw.git(nested, "init", "-q", "-b", "main")
        tw.git(nested, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q",
               "--allow-empty", "-m", "i")
        hf = nested / "docs/agent/tasks/t2/HANDOFF.md"
        hf.parent.mkdir(parents=True)
        hf.write_text("branch: main\nHEAD: " + wf.git(nested, "rev-parse", "HEAD")[:9] + "\n")
        out = self.ok("switch", "t2", "claude", "--worktree", f"path:{nested}")
        self.assertIn("handoff:", out)
        self.assertEqual(self.launches(), 2)

    def test_a_review_is_never_fenced(self):
        self.started("t1")
        self.ok("review", "t1", "claude")
        self.assertEqual(self.launches(), 2)

    def test_another_task_is_checked_inside_the_locked_reserve(self):
        # task t2's early check passes; t1 takes the worktree before t2's reserve runs
        self.handed_off("t2")
        real = wf._run_orca

        def racing(cmd, env, dry_run, **kw):
            if not dry_run:
                self.put("t1")  # lands between t2's check and its reserve
            return real(cmd, env, dry_run, **kw)

        with mock.patch.object(wf, "_run_orca", racing):
            out = self.refused("switch", "t2", "claude", "--worktree", f"path:{self.root}")
        self.assertIn("held by task t1", out)
        self.assertEqual(self.launches(), 0)
        self.assertEqual(self.record("t2")["current"]["status"], "released")

    def test_a_non_dry_run_that_cannot_resolve_the_worktree_refuses(self):
        self.handed_off("t1")
        bare = dict(self.env, PATH=str(self.tmp / "empty"))
        out = self.refused("switch", "t1", "claude", env=bare)
        self.assertIn("cannot resolve the worktree", out)
        self.assertEqual(self.launches(), 0)
        self.assertEqual(self.record("t1")["current"]["status"], "released")
        # a selector orca cannot resolve is refused the same way
        orca = self.bin / "orca"
        orca.write_text(FAKE_ORCA.replace(tw.SHOW_OK, '[ "$2" = show ] && exit 1'))
        out = self.refused("switch", "t1", "claude", "--worktree", "name:gone")
        self.assertIn("gone", out)
        self.assertEqual(self.launches(), 0)

    def test_switch_with_a_non_printable_selector_is_refused(self):
        self.refused("switch", "t1", "claude", "--worktree", "path:/x\x1b[31m")
        self.refused("switch", "t1", "claude", "--worktree", "path:/" + "a" * 2000)
        self.assertFalse(self.owners().exists())


class HandoffVerificationTests(FenceBase):
    def release(self, task="t1", *extra):
        return self.ok("release", task, "--worktree", f"path:{self.root}", *extra, "--apply")

    def hf_path(self, task="t1"):
        return self.root / "docs/agent/tasks" / task / "HANDOFF.md"

    def write_handoff(self, task="t1", text=None):
        p = self.hf_path(task)
        p.parent.mkdir(parents=True, exist_ok=True)
        head = wf.git(self.root, "rev-parse", "HEAD")
        p.write_text(text or f"branch: main\nHEAD: {head[:9]}\n")
        return p

    def switch(self, task="t1", *extra):
        return self.cli("switch", task, "claude", "--worktree", f"path:{self.root}", *extra)

    def test_a_verified_handoff_passes_and_the_prompt_says_so(self):
        self.started()
        self.write_handoff()
        self.release()
        code, out = self.switch()
        self.assertEqual(code, wf.OK, out)
        self.assertIn("handoff: local", out)
        self.assertIn("(verified)", out)
        self.assertIn("aw checked the handoff", self.last_prompt())
        self.assertIn("don't redo work", self.last_prompt())
        self.assertIn("at HEAD " + wf.git(self.root, "rev-parse", "HEAD")[:9],
                      self.last_prompt())

    def test_takeover_records_history_retries_and_base(self):
        self.started()
        self.write_handoff()
        self.release()
        released_head = wf.git(self.root, "rev-parse", "HEAD")
        self.ok("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        doc = self.record()
        self.assertEqual(doc["retries"], 1)
        self.assertEqual([h["ended"] for h in doc["history"]], ["released"])
        cur = doc["current"]
        self.assertEqual((cur["status"], cur["via"], cur["launch"], cur["base"]),
                         ("active", "switch", "started", released_head))
        out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertIn("active writer", out)

    def test_no_release_means_no_takeover(self):
        self.started()
        self.write_handoff()
        out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertIn("active writer", out)

    def test_released_without_a_handoff_gives_r3(self):
        self.started()
        self.release()
        out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertIn("no verified handoff for task t1", out)
        self.assertIn("aw release t1 --handoff", out)

    def refused_after(self, change, why):
        (self.root / "a.txt").write_text("v1\n")
        tw.git(self.root, "add", "a.txt")
        self.commit("a")
        self.put("t1")
        self.write_handoff()
        self.release()
        change()
        out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertIn("worktree changed since task t1 was released", out)
        self.assertIn(why, out)
        self.assertIn("release again", out)
        self.assertEqual(self.launches(), 0)

    def test_head_moving_since_the_release_is_refused(self):
        self.refused_after(lambda: self.commit("more"), "HEAD moved")

    def test_a_branch_change_since_the_release_is_refused(self):
        self.refused_after(lambda: tw.git(self.root, "checkout", "-q", "-b", "other"),
                           "branch changed")

    def test_an_edited_tracked_file_since_the_release_is_refused(self):
        self.refused_after(lambda: (self.root / "a.txt").write_text("v2\n"),
                           "uncommitted changes differ")

    def test_a_new_untracked_file_since_the_release_is_refused(self):
        self.refused_after(lambda: (self.root / "new.txt").write_text("x\n"),
                           "uncommitted changes differ")

    def test_untracked_content_changing_under_the_same_name_is_caught(self):
        (self.root / "u.txt").write_text("one\n")
        self.put("t1")
        self.write_handoff(text="branch: main\nHEAD: " + wf.git(self.root, "rev-parse", "HEAD")[:9]
                           + " dirty: u.txt\n")
        self.release()
        (self.root / "u.txt").write_text("two\n")
        out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertIn("uncommitted changes differ", out)

    def test_the_handoff_file_changing_or_going_missing_is_refused(self):
        for mutate in (lambda p: p.write_text(p.read_text() + "more\n"), lambda p: p.unlink()):
            self.put("t1")
            p = self.write_handoff()
            self.release()
            mutate(p)
            out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}")
            self.assertIn("is no longer a regular file inside the worktree (no symlink) since task t1 was released", out)
            for f in self.owners().glob("*.json"):
                f.unlink()

    def test_a_committed_handoff_may_name_its_parent_commit(self):
        # amendment B, through release and through switch
        self.put("t1")
        parent = wf.git(self.root, "rev-parse", "HEAD")
        p = self.write_handoff(text=f"branch: main\nHEAD: {parent[:9]}\n")
        tw.git(self.root, "add", "-A")
        self.commit("handoff")
        self.release()
        out = self.ok("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertIn("(verified)", out)
        self.assertTrue(p.exists())

    def test_a_committed_handoff_naming_an_older_commit_with_other_changes_is_refused(self):
        self.put("t1")
        parent = wf.git(self.root, "rev-parse", "HEAD")
        (self.root / "code.py").write_text("x = 1\n")
        self.write_handoff(text=f"branch: main\nHEAD: {parent[:9]}\n")
        tw.git(self.root, "add", "-A")
        self.commit("code and handoff")
        out = self.refused("release", "t1", "--worktree", f"path:{self.root}", "--apply")
        self.assertIn("does not follow the handoff format", out)

    def test_legacy_no_record_a_local_handoff_naming_the_state_passes(self):
        self.write_handoff("t9")
        out = self.ok("switch", "t9", "claude", "--worktree", f"path:{self.root}")
        self.assertIn("verified by content, no release record", out)
        self.assertIn("aw checked the handoff", self.last_prompt())
        self.assertEqual(self.record("t9")["current"]["via"], "switch")

    def test_legacy_committed_handoff_naming_its_parent_passes(self):
        parent = wf.git(self.root, "rev-parse", "HEAD")
        self.write_handoff("t9", text=f"branch: main\nHEAD: {parent[:9]}\n")
        tw.git(self.root, "add", "-A")
        self.commit("handoff")
        out = self.ok("switch", "t9", "claude", "--worktree", f"path:{self.root}")
        self.assertIn("verified by content", out)

    def test_legacy_handoff_that_misses_the_state_is_refused(self):
        self.write_handoff("t9", text="branch: main\nHEAD: 1234567\n")
        out = self.refused("switch", "t9", "claude", "--worktree", f"path:{self.root}")
        self.assertIn("does not follow the handoff format", out)

    def test_legacy_issue_task_without_a_record_gives_r3(self):
        out = self.refused("switch", "42", "claude", "--worktree", f"path:{self.root}")
        self.assertIn("no verified handoff for task 42", out)

    def test_a_github_handoff_passes_labelled_attested(self):
        tw.git(self.root, "remote", "add", "origin", "https://github.com/o/r.git")
        url = "https://github.com/o/r/issues/42#issuecomment-123"
        self.ok("start", "42", "codex")
        self.ok("release", "42", "--worktree", f"path:{self.root}", "--handoff", url, "--apply")
        out = self.ok("switch", "42", "claude", "--worktree", f"path:{self.root}")
        self.assertIn("attested, content not checked", out)
        self.assertIn(url, self.last_prompt())

    def test_a_dry_run_refuses_like_a_real_run_and_writes_nothing(self):
        out = self.refused("switch", "42", "claude", "--worktree", f"path:{self.root}",
                           "--dry-run")
        self.assertIn("no verified handoff", out)
        self.write_handoff("t9")
        out = self.ok("switch", "t9", "claude", "--worktree", f"path:{self.root}", "--dry-run")
        self.assertIn("verified by content", out)
        self.assertFalse(self.owners().exists())
        self.assertEqual(self.launches(), 0)

    def test_release_then_head_moves_then_release_again(self):
        # stale state across runs (e)
        self.started()
        self.write_handoff()
        self.release()
        self.commit("later")
        self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.write_handoff()
        self.release()
        self.write_handoff()  # same content; HEAD in it is current now
        self.ok("switch", "t1", "claude", "--worktree", f"path:{self.root}")


def shutil_rmtree(p):
    import shutil
    shutil.rmtree(p, ignore_errors=True)


class LaunchOutcomeTests(FenceBase):
    def test_orca_failing_after_start_keeps_the_lease_and_prints_the_recovery(self):
        env = dict(self.env, ORCA_EXIT="3")
        code, out = self.cli("start", "t1", "codex", "x", env=env)
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("ownership kept: orca exited with status 3", out)
        cur = self.record()["current"]
        self.assertEqual((cur["status"], cur["launch"]), ("active", "unknown"))
        cmd = re.search(r"run (aw release .*?--apply)", out).group(1)
        argv = shlex.split(cmd)[1:]
        self.assertEqual(self.cli(*argv)[0], wf.OK)  # no --force needed
        self.started()  # and the task starts again

    def test_a_failed_takeover_is_recoverable_without_force(self):
        # amendment C: the takeover never started, so the handoff it took over from stands
        self.started()
        hf = self.root / "docs/agent/tasks/t1/HANDOFF.md"
        hf.parent.mkdir(parents=True)
        hf.write_text("branch: main\nHEAD: " + wf.git(self.root, "rev-parse", "HEAD")[:9] + "\n")
        self.ok("release", "t1", "--worktree", f"path:{self.root}", "--handoff", str(hf),
                "--apply")
        env = dict(self.env, ORCA_EXIT="1")
        code, out = self.cli("switch", "t1", "claude", "--worktree", f"path:{self.root}", env=env)
        self.assertEqual(code, wf.REFUSED)
        self.assertEqual(self.record()["current"]["launch"], "unknown")
        cmd = re.search(r"run (aw release .*?--apply)", out).group(1)
        code, rel = self.cli(*shlex.split(cmd)[1:])
        self.assertEqual(code, wf.OK, rel)  # R13 does not apply: the launch never started
        self.assertEqual(self.record()["current"]["status"], "released")
        self.ok("switch", "t1", "claude", "--worktree", f"path:{self.root}")

    def test_a_failed_takeover_released_without_a_handoff_keeps_the_one_it_took_over_from(self):
        self.started()
        hf = self.root / "notes/h.md"
        hf.parent.mkdir(parents=True)
        hf.write_text("branch: main\nHEAD: " + wf.git(self.root, "rev-parse", "HEAD")[:9] + "\n")
        self.ok("release", "t1", "--worktree", f"path:{self.root}", "--handoff", str(hf),
                "--apply")
        env = dict(self.env, ORCA_EXIT="1")
        self.cli("switch", "t1", "claude", "--worktree", f"path:{self.root}", env=env)
        self.ok("release", "t1", "--worktree", f"path:{self.root}", "--apply")
        self.assertEqual(self.record()["current"]["handoff"]["ref"], os.path.realpath(hf))
        self.ok("switch", "t1", "claude", "--worktree", f"path:{self.root}")

    def test_a_started_takeover_cannot_release_with_the_handoff_it_took_over_from(self):
        self.started()
        hf = self.root / "docs/agent/tasks/t1/HANDOFF.md"
        hf.parent.mkdir(parents=True)
        hf.write_text("branch: main\nHEAD: " + wf.git(self.root, "rev-parse", "HEAD")[:9] + "\n")
        self.ok("release", "t1", "--worktree", f"path:{self.root}", "--handoff", str(hf),
                "--apply")
        self.ok("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        out = self.refused("release", "t1", "--worktree", f"path:{self.root}", "--handoff",
                           str(hf), "--apply")
        self.assertIn("took over from", out)

    def test_orca_that_cannot_run_rolls_the_lease_back_byte_for_byte(self):
        self.started()
        self.handed_off("t1")
        before = self.path().read_bytes()
        broken = self.tmp / "broken"
        broken.mkdir()
        exe = broken / "orca"
        exe.write_text("not a script\n")  # executable, no shebang: exec fails with ENOEXEC
        exe.chmod(0o755)
        env = dict(self.env, PATH=str(broken))
        try:
            code, out = self.cli("switch", "t1", "claude", "--worktree", f"path:{self.root}",
                                 env=env)
            self.assertEqual(code, wf.REFUSED, out)
        except OSError:
            pass
        self.assertEqual(self.path().read_bytes(), before)
        ledger = self.tmp / "state" / "budget"
        self.assertEqual(self.cli("usage", "--task", "t1")[1].count("2/"), 0)
        self.assertTrue(ledger.exists())

    def test_a_first_launch_that_cannot_run_leaves_no_record(self):
        broken = self.tmp / "broken"
        broken.mkdir()
        exe = broken / "orca"
        exe.write_text("not a script\n")
        exe.chmod(0o755)
        try:
            self.cli("start", "t1", "codex", "x", env=dict(self.env, PATH=str(broken)))
        except OSError:
            pass
        self.assertFalse(self.path().exists())


class StaleStateTests(FenceBase):
    def test_a_pending_record_from_a_killed_aw_is_still_a_writer(self):
        self.put("t1", launch="pending")
        out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertIn("launch outcome not recorded", out)
        self.assertIn("active writer", out)
        self.handed_off("t1")
        self.ok("switch", "t1", "claude", "--worktree", f"path:{self.root}")

    def test_unreadable_records_refuse_start_switch_and_release(self):
        scope = self.path()
        good = wfowner.acquire(None, wfowner.lease("0123456789abcdef", "start", "implementer",
                                                   "claude", None, None, "name:t1", None, None,
                                                   None, None, 1), "t1",
                               wf._owner_scope("t1", wf._checkout(self.root).common), wf._checkout(self.root).common)
        text = json.dumps(good)
        dup = text.replace('"version": 1', '"version": 1, "version": 1', 1)
        v2 = text.replace('"version": 1', '"version": 2', 1)
        elsewhere = self.tmp / "elsewhere.json"
        elsewhere.write_text(text)
        cases = {"truncated": lambda: scope.write_text(text[:40]),
                 "duplicate key": lambda: scope.write_text(dup),
                 "version 2": lambda: scope.write_text(v2),
                 "symlink": lambda: scope.symlink_to(elsewhere)}
        for name, make in cases.items():
            with self.subTest(name):
                scope.parent.mkdir(parents=True, exist_ok=True)
                if scope.is_symlink() or scope.exists():
                    scope.unlink()
                make()
                for argv in (("start", "t1", "codex", "x"),
                             ("switch", "t1", "claude", "--worktree", f"path:{self.root}"),
                             ("release", "t1", "--worktree", f"path:{self.root}", "--apply")):
                    out = self.refused(*argv)
                    self.assertIn("is unreadable", out, argv)
                self.assertEqual(self.launches(), 0)

    def test_leftover_tmp_and_lock_files_change_nothing(self):
        d = self.owners()
        d.mkdir(parents=True, mode=0o700)
        (d / "registry.lock").write_text("")
        (d / ".issue-1@x.json.tmp").write_text("{garbage")
        (d / f"{self.path().name}.tmp").write_text("{garbage")
        self.started()
        self.assertEqual(self.record()["current"]["status"], "active")

    def test_dry_runs_leave_no_owners_directory(self):
        self.ok("start", "t1", "codex", "x", "--dry-run")
        self.handed_off("t2")
        shutil_rmtree(self.owners())
        self.ok("switch", "t2", "claude", "--worktree", f"path:{self.root}", "--dry-run")
        self.assertEqual(self.cli("release", "t3", "--worktree", f"path:{self.root}")[0],
                         wf.CHANGES)  # a dry run with a pending change
        self.assertEqual([p.name for p in self.owners().glob("*") if "t3" in p.name], [])


class ConcurrencyTests(FenceBase):
    def run_switch(self, task, env):
        return subprocess.Popen(
            [sys.executable, str(SCRIPT), "switch", task, "claude", "--home", str(self.home),
             "--worktree", f"path:{self.root}"], env=env, cwd=self.root,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def test_concurrent_switch_launches_once(self):
        self.started()
        self.handed_off("t1")
        env = dict(self.env, ORCA_SLEEP="1", PATH=f"{self.bin}:{os.environ['PATH']}")
        procs = [self.run_switch("t1", env) for _ in range(2)]
        outs = [p.communicate(timeout=60)[0] for p in procs]
        codes = sorted(p.returncode for p in procs)
        self.assertEqual(codes, [wf.OK, wf.REFUSED], outs)
        self.assertEqual(self.launches(), 2)  # the start, and exactly one takeover
        loser = outs[0] if procs[0].returncode else outs[1]
        self.assertTrue("ownership changed while this command ran" in loser
                        or "active writer" in loser
                        or "is being launched by another aw process" in loser, loser)


class PromptAndPrivacyTests(FenceBase):
    def test_the_lease_never_records_request_words_or_env_values(self):
        env = dict(self.env, ORCA_PAIRING_CODE="PAIR-SECRET-9", ORCA_SPAWN_TOKEN="TOK-SECRET-9")
        code, out = self.cli("start", "t1", "claude", "SECRET-WORD-123", "--model", "m1",
                             env=env)
        self.assertEqual(code, wf.OK, out)
        blob = b"".join(p.read_bytes() for p in self.owners().glob("*") if p.is_file())
        for secret in (b"SECRET-WORD-123", b"PAIR-SECRET-9", b"TOK-SECRET-9"):
            self.assertNotIn(secret, blob)
        self.assertIn(b'"model": "m1"', blob)

    def test_the_start_next_line_names_release(self):
        out = self.ok("start", "t1", "codex", "x")
        self.assertIn("aw release t1 --handoff", out)
        self.assertIn("aw switch t1 <agent>", out)


class FakeStdin:
    def __init__(self, tty):
        self.tty = tty

    def isatty(self):
        return self.tty


class ForceTests(FenceBase):
    """--force needs a person: stdin on a terminal AND a /dev/tty that opens (amendment D)."""

    def person(self, answer, stdin_tty=True):
        """Patch in a terminal the 'person' types `answer` on."""
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        os.write(master, answer.encode() + b"\n")
        stack = [mock.patch.object(wf, "_open_tty", lambda: os.dup(slave)),
                 mock.patch.object(sys, "stdin", FakeStdin(stdin_tty))]
        for m in stack:
            m.start()
            self.addCleanup(m.stop)
        self.addCleanup(os.close, slave)

    def force_switch(self, task="t1"):
        return self.cli("switch", task, "claude", "--worktree", f"path:{self.root}", "--force")

    def test_a_confirmed_force_replaces_the_active_lease(self):
        self.started()
        self.person("t1")
        code, out = self.force_switch()
        self.assertEqual(code, wf.OK, out)
        self.assertIn("--force confirmed", out)
        doc = self.record()
        self.assertEqual([h["ended"] for h in doc["history"]], ["forced"])
        self.assertEqual((doc["current"]["forced"], doc["current"]["status"],
                          doc["current"]["via"]), (True, "active", "switch"))
        self.assertEqual(doc["retries"], 1)
        self.assertEqual(self.launches(), 2)
        self.assertNotIn("aw checked the handoff", self.last_prompt())  # nothing was verified

    def test_a_force_on_start_works_the_same_way(self):
        self.started()
        self.person("t1")
        self.ok("start", "t1", "codex", "again", "--force")
        self.assertEqual(self.record()["current"]["forced"], True)

    def test_a_wrong_answer_launches_nothing_and_writes_nothing(self):
        self.started()
        before = self.path().read_bytes()
        self.person("t2")
        out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}",
                           "--force")
        self.assertIn("confirmation did not match", out)
        self.assertEqual((self.path().read_bytes(), self.launches()), (before, 1))

    def test_no_controlling_terminal_is_refused(self):
        self.started()
        before = self.path().read_bytes()

        def no_tty():
            raise OSError(6, "Device not configured")

        with mock.patch.object(wf, "_open_tty", no_tty), \
                mock.patch.object(sys, "stdin", FakeStdin(True)):
            out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}",
                               "--force")
        self.assertIn("needs a person at a terminal", out)
        self.assertEqual((self.path().read_bytes(), self.launches()), (before, 1))

    def test_a_tty_that_opens_is_not_enough_when_stdin_is_not_a_terminal(self):
        # amendment D: an agent whose stdin is a pipe must not pass by opening /dev/tty
        self.started()
        self.person("t1", stdin_tty=False)
        out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}",
                           "--force")
        self.assertIn("needs a person at a terminal", out)
        self.assertEqual(self.launches(), 1)

    def test_open_tty_fails_without_controlling_terminal(self):
        # the real function, in a child with no controlling terminal: the OSError path runs
        code = ("import sys; sys.path.insert(0, %r); import workflow\n"
                "try:\n    workflow._open_tty()\nexcept OSError as e:\n    print('OSERROR')\n"
                "else:\n    print('OPENED')\n" % str(SCRIPT.parent))
        done = subprocess.run([sys.executable, "-c", code], start_new_session=True,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=60)
        self.assertEqual(done.stdout.strip(), "OSERROR", done.stderr)

    def test_a_person_at_a_real_terminal_can_force(self):
        # no mocks: a child with a controlling pty, the way a person's shell has one
        import pty
        import select
        self.started()
        env = dict(self.env, PATH=f"{self.bin}:{os.environ['PATH']}")
        pid, fd = pty.fork()
        if pid == 0:  # child
            os.chdir(self.root)
            os.execve(sys.executable, [sys.executable, str(SCRIPT), "switch", "t1", "claude",
                                       "--home", str(self.home), "--worktree",
                                       f"path:{self.root}", "--force"], env)
        seen = b""
        sent = False
        deadline = time.time() + 60
        while time.time() < deadline:
            ready, _, _ = select.select([fd], [], [], 1)
            if ready:
                try:
                    chunk = os.read(fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                seen += chunk
                if b"to continue:" in seen and not sent:
                    os.write(fd, b"t1\n")
                    sent = True
        _, status = os.waitpid(pid, 0)
        os.close(fd)
        self.assertEqual(os.WEXITSTATUS(status), 0, seen.decode(errors="replace"))
        self.assertTrue(sent, seen.decode(errors="replace"))
        self.assertTrue(self.record()["current"]["forced"])

    def test_a_forced_switch_with_no_terminal_is_refused_end_to_end(self):
        self.started()
        env = dict(self.env, PATH=f"{self.bin}:{os.environ['PATH']}")
        done = subprocess.run(
            [sys.executable, str(SCRIPT), "switch", "t1", "claude", "--home", str(self.home),
             "--worktree", f"path:{self.root}", "--force"], env=env, cwd=self.root,
            start_new_session=True, stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=60)
        self.assertEqual(done.returncode, wf.REFUSED, done.stdout)
        self.assertIn("needs a person at a terminal", done.stdout)
        self.assertEqual(self.launches(), 1)

    def test_a_dry_run_force_asks_nobody_and_writes_nothing(self):
        self.started()
        before = self.path().read_bytes()

        def never():
            raise AssertionError("a dry run must not open the terminal")

        with mock.patch.object(wf, "_open_tty", never):
            code, out = self.cli("switch", "t1", "claude", "--worktree", f"path:{self.root}",
                                 "--force", "--dry-run")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("would replace", out)
        self.assertEqual(self.path().read_bytes(), before)

    def test_force_without_an_active_lease_asks_nothing(self):
        self.handed_off("t1")

        def never():
            raise AssertionError("no lease is active: nothing to confirm")

        with mock.patch.object(wf, "_open_tty", never):
            self.ok("switch", "t1", "claude", "--worktree", f"path:{self.root}", "--force")
        self.assertFalse(self.record()["current"]["forced"])

    def test_a_force_does_not_override_another_tasks_worktree(self):
        wt = self.started_new("t1")
        self.person("t2")
        out = self.refused("switch", "t2", "claude", "--worktree", f"path:{wt}", "--force")
        self.assertIn("held by task t1", out)


class WorkflowRunTests(FenceBase):
    """`workflow run --apply` refuses a worktree an aw lease holds (one way only: its own
    launches take no lease)."""

    def setUp(self):
        super().setUp()
        self.env["AW_PROFILE"] = "balanced"
        installed = self.tmp / "installed.json"
        installed.write_text('{"ok": true, "result": {"agents": [{"id": "claude"}, '
                             '{"id": "codex"}]}}')
        reply = self.tmp / "reply.json"
        reply.write_text('{"ok": true, "result": {"orca_session_id": "s-1", '
                         '"outcome": {"kind": "structured"}}}')
        orca = self.bin / "orca"
        orca.write_text('#!/bin/sh\nif [ "$2" = installed ]; then /bin/cat ' + str(installed)
                        + '; exit 0; fi\n' + tw.SHOW_SAME + '\n'
                        'printf "LAUNCH %s\\n" "$*" >> "$ORCA_LOG"\n/bin/cat ' + str(reply) + '\n')
        orca.chmod(0o755)
        self.wfile = self.tmp / "wf.json"
        self.wfile.write_text(json.dumps(tw.wf_data(tw.wf_task("a", provider="codex"))))

    def runs(self):
        return self.log.read_text().count("LAUNCH ") if self.log.exists() else 0

    def run_apply(self, *extra):
        shutil.rmtree(self.tmp / "state" / "runs", ignore_errors=True)
        with mock.patch.object(sys, "stdin", io.StringIO("done\n")):
            return self.cli("workflow", "run", str(self.wfile), "--apply", *extra)

    def test_an_active_lease_on_the_target_worktree_refuses_the_run_up_front(self):
        self.put("t1")
        code, out = self.run_apply()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("workflow task a", out)
        self.assertIn("active writer", out)
        self.assertIn("held by task t1", out)
        self.assertIn("nothing was launched", out)
        self.assertEqual(self.runs(), 0)

    def test_a_pending_lease_also_refuses(self):
        self.put("t1", launch="pending")
        self.assertEqual(self.run_apply()[0], wf.REFUSED)
        self.assertEqual(self.runs(), 0)

    def test_a_released_lease_does_not_block_the_run(self):
        self.put("t1", status="active")
        self.free("t1")
        code, out = self.run_apply()
        self.assertNotEqual(code, wf.REFUSED, out)
        self.assertEqual(self.runs(), 1)

    def test_a_lease_on_another_worktree_does_not_block_the_run(self):
        other = self.tmp / "elsewhere"
        other.mkdir()
        tw.git(other, "init", "-q", "-b", "main")
        tw.git(other, "-c", "user.email=t@e.invalid", "-c", "user.name=t", "commit", "-q",
               "--allow-empty", "-m", "i")
        top, key = wf._checkout(other)[:2]
        cur = wfowner.lease("0123456789abcdef", "start", "implementer", "claude", None, None,
                            f"path:{other}", top, key, "main", "a" * 40, 1)
        wf._write_owner(self.path("t9", other), wfowner.acquire(
            None, cur, "t9", wf._owner_scope("t9", wf._checkout(other).common), wf._checkout(other).common))
        self.assertNotEqual(self.run_apply()[0], wf.REFUSED)
        self.assertEqual(self.runs(), 1)

    # finding 3 (preflight) and 4: same-repo unverifiable records, and one checkout identity
    def test_an_unreadable_record_of_this_repository_refuses_the_run(self):
        self.put("t1")
        self.free("t1")
        tag = wf._repo_tag(wf._checkout(self.root).common)
        (self.owners() / f"t7@{tag}.json").write_text("{")
        code, out = self.run_apply()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("is unreadable", out)
        self.assertEqual(self.runs(), 0)

    def test_an_unreadable_record_of_another_repository_does_not_block_the_run(self):
        self.owners().mkdir(parents=True, exist_ok=True)
        (self.owners() / "t7@0badc0de.json").write_text("{")
        code, out = self.run_apply()
        self.assertNotEqual(code, wf.REFUSED, out)
        self.assertEqual(self.runs(), 1)

    def test_an_unbound_start_lease_refuses_the_run_into_a_new_worktree(self):
        top, key = wf._checkout(self.root)[:2]
        cur = wfowner.lease("0123456789abcdef", "start", "implementer", "claude", None, None,
                            "name:t1", None, None, "main", "a" * 40, 1, None, existing=[])
        wf._write_owner(self.path("t1"), wfowner.acquire(
            None, cur, "t1", wf._owner_scope("t1", wf._checkout(self.root).common), wf._checkout(self.root).common))
        code, out = self.run_apply()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("may be the one task t1 is creating", out)
        self.assertEqual(self.runs(), 0)

    def test_a_subdirectory_selector_meets_a_lease_on_the_checkout(self):
        self.put("t1")
        sub = self.root / "sub"
        sub.mkdir()
        code, out = self.run_apply("--worktree", f"path:{sub}")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("held by task t1", out)
        self.assertEqual(self.runs(), 0)

    def test_an_unresolved_selector_refuses_while_a_lease_is_active(self):
        self.put("t1")
        code, out = self.run_apply("--worktree", f"path:{self.tmp / 'missing'}")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertEqual(self.runs(), 0)

    def test_an_unresolved_selector_is_fine_with_no_lease(self):
        code, out = self.run_apply("--worktree", f"path:{self.tmp / 'missing'}")
        self.assertNotIn("active writer", out)  # the fence adds no refusal of its own

    def test_a_filter_in_the_checkouts_own_config_refuses_the_run(self):
        # review round 3, finding 1: the same refusal as start, switch, release and status
        marker = self.tmp / "ran"
        tool = self.tmp / "tool.sh"
        tool.write_text(f'#!/bin/sh\ntouch "{marker}"\ncat\n')
        tool.chmod(0o755)
        (self.root / ".gitattributes").write_text("a.txt filter=mk\n")
        tw.git(self.root, "config", "filter.mk.clean", str(tool))
        code, out = self.run_apply()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("filter.mk.clean", out)
        self.assertIn(".git/config", out)
        self.assertEqual(self.runs(), 0)
        self.assertFalse(marker.exists())

    def test_a_dry_run_launches_and_writes_nothing(self):
        self.put("t1")
        before = self.path("t1").read_bytes()
        code, out = self.cli("workflow", "run", str(self.wfile))
        self.assertEqual(code, wf.OK, out)
        self.assertEqual(self.runs(), 0)
        self.assertEqual(self.path("t1").read_bytes(), before)

    # review round 2, finding 6: the checkout the preflight checked is the one launched into
    def retarget_after_the_preflight(self, action):
        """Run `action` at the first _budget_header after the lease preflight (_cross_task)."""
        seen = []
        real_cross, real_header = wf._cross_task, wf._budget_header

        def cross(*a, **k):
            seen.append(1)
            return real_cross(*a, **k)

        def header(*a, **k):
            if seen:
                seen.clear()
                action()
            return real_header(*a, **k)
        return mock.patch.multiple(wf, _cross_task=cross, _budget_header=header)

    def free_checkout_behind_an_alias(self):
        free = self.tmp / "free"
        tw.git(self.root, "worktree", "add", "-q", "-b", "free", str(free))
        alias = self.tmp / "alias"
        os.symlink(free, alias)
        return free, alias

    def test_an_alias_moved_onto_the_leased_checkout_after_the_preflight_launches_where_checked(self):
        self.put("t1")  # the root is leased
        free, alias = self.free_checkout_behind_an_alias()

        def retarget():
            os.unlink(alias)
            os.symlink(self.root, alias)
        with self.retarget_after_the_preflight(retarget):
            code, out = self.run_apply("--worktree", f"path:{alias}")
        self.assertEqual(self.runs(), 1, out)
        launched = self.log.read_text()
        self.assertIn(f"--worktree path:{os.path.realpath(free)} ", launched)
        self.assertNotIn(str(alias), launched)
        self.assertNotIn(f"path:{os.path.realpath(self.root)}", launched)

    def test_a_checkout_replaced_after_the_preflight_fails_the_task_unlaunched(self):
        self.put("t1")
        free, _alias = self.free_checkout_behind_an_alias()
        free = Path(os.path.realpath(free))

        def swap():
            os.rename(free, f"{free}.moved")
            os.symlink(self.root, free)  # the checked path now names the leased root
        with self.retarget_after_the_preflight(swap):
            code, out = self.run_apply("--worktree", f"path:{free}")
        self.assertIn("worktree changed since the preflight; not launched", out)
        self.assertEqual(self.runs(), 0)
        self.assertNotEqual(code, wf.OK, out)


if __name__ == "__main__":
    unittest.main()
