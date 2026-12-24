"""Review round 1 of issue #59: regression tests, one class per finding group. Temp dirs, a fake
HOME and a fake orca only."""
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
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fence as tf  # noqa: E402
import test_workflow as tw  # noqa: E402

wf = tw.wf
wfowner = wf.wfowner


class Race:
    def during_reserve(self, action):
        """Run `action` after the check and before the lease is reserved (the race window)."""
        real = wf._Fence.wrap

        def wrap(fence, budget_reserve):
            reserve = real(fence, budget_reserve)

            def raced():
                action()
                return reserve()
            return raced
        return mock.patch.object(wf._Fence, "wrap", wrap)


class GitProgramTests(tf.FenceBase):
    """Finding 1 (rounds 1 and 2): ownership code never runs a program a checkout's own config
    names, whatever the driver is called, and the stamp it reads stays usable."""

    KINDS = {"clean": [("clean", "{tool}")], "smudge": [("smudge", "{tool}")],
             "process": [("process", "{tool} x")],
             "required": [("clean", "{tool}"), ("smudge", "{tool}"), ("required", "true")]}

    def setUp(self):
        super().setUp()
        # git reads the global config from HOME: a fake one, so no real user config is involved
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home),
                                               "XDG_CONFIG_HOME": str(self.tmp / "xdg")})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.marker = self.tmp / "ran"
        self.tool = self.tmp / "tool.sh"  # `tool.sh <ignored>`: marks, then behaves like cat
        self.tool.write_text(f'#!/bin/sh\ntouch "{self.marker}"\n[ "$1" = x ] && exit 1\ncat\n')
        self.tool.chmod(0o755)
        (self.root / "a.txt").write_text("one\n")
        self.attributes("mk")
        tw.git(self.root, "add", "-A")
        self.commit("a")
        self.pristine = (self.root / ".git" / "config").read_bytes()

    def attributes(self, driver):
        (self.root / ".gitattributes").write_text(f"a.txt filter={driver}\n")

    def dirty(self):
        (self.root / "a.txt").write_text("two\n")

    def configure(self, kind, where="local", driver="mk"):
        """Configure the program `kind` (fsmonitor or a filter variable set) in `where`."""
        keys = ([("core.fsmonitor", str(self.tool))] if kind == "fsmonitor" else
                [(f"filter.{driver}.{k}", v.format(tool=self.tool)) for k, v in self.KINDS[kind]])
        if where == "local":
            for k, v in keys:
                tw.git(self.root, "config", k, v)
        elif where == "include":
            inc = self.tmp / "inc.cfg"
            for k, v in keys:
                subprocess.run(["git", "config", "--file", str(inc), k, v], check=True)
            tw.git(self.root, "config", "include.path", str(inc))
        elif where == "worktree":
            tw.git(self.root, "config", "extensions.worktreeConfig", "true")
            for k, v in keys:
                tw.git(self.root, "config", "--worktree", k, v)

    def reset(self):
        shutil.rmtree(self.tmp / "state", ignore_errors=True)  # owners and the budget ledger
        shutil.rmtree(self.root / "docs", ignore_errors=True)
        (self.root / ".git" / "config").write_bytes(self.pristine)  # no section of any test
        wt = self.root / ".git" / "config.worktree"
        if wt.exists():
            wt.unlink()
        (self.root / "a.txt").write_text("one\n")
        self.marker.unlink() if self.marker.exists() else None

    def flow(self, label):
        """The whole life of a dirty checkout: status, a start, a release and a switch must all
        succeed with a usable stamp, and none may run the configured program."""
        at = f"path:{self.root}"
        self.started()
        self.dirty()
        code, out = self.cli("status", "t1", "--worktree", at, "--json")
        self.assertEqual(code, wf.OK, (label, out))
        self.assertIs(json.loads(out)["state"].get("dirty"), True, (label, out))
        self.assertFalse(self.marker.exists(), ("status", label))
        head = wf.git(self.root, "rev-parse", "HEAD")
        self.handed_off("t1", text=f"Worktree / branch: main\nHEAD: {head[:9]} dirty: a.txt\n")
        self.assertFalse(self.marker.exists(), ("release", label))
        self.ok("switch", "t1", "claude", "--worktree", at)
        self.assertFalse(self.marker.exists(), ("switch", label))

    def test_fsmonitor_in_every_scope_runs_nothing(self):
        for where in ("local", "include", "worktree"):
            with self.subTest(where=where):
                self.reset()
                self.configure("fsmonitor", where)
                self.flow(where)

    def test_the_callers_git_environment_neither_redirects_nor_injects(self):
        other = self.tmp / "other"
        other.mkdir()
        tw.git(other, "init", "-q", "-b", "elsewhere")
        tw.git(other, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q",
               "--allow-empty", "-m", "o")
        want = wf._worktree_stamp(str(self.root))
        self.dirty()
        clean_run = wf._worktree_stamp(str(self.root))
        for var, value in (("GIT_DIR", str(other / ".git")), ("GIT_WORK_TREE", str(other)),
                           ("GIT_INDEX_FILE", str(other / ".git" / "index"))):
            with self.subTest(var=var), mock.patch.dict(os.environ, {var: value}):
                st = wf._worktree_stamp(str(self.root))
                self.assertEqual((st["branch"], st["head"]), (want["branch"], want["head"]))
                self.assertEqual(st, clean_run)
                self.assertEqual(wf._checkout(self.root)[0],
                                 os.path.realpath(self.root))
        env = {"GIT_CONFIG_PARAMETERS": f"'filter.mk.clean={self.tool}'"}
        with self.subTest(var="GIT_CONFIG_PARAMETERS"), mock.patch.dict(os.environ, env):
            wf._worktree_stamp(str(self.root))
            self.assertFalse(self.marker.exists())
        env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "filter.mk.clean",
               "GIT_CONFIG_VALUE_0": str(self.tool)}
        with self.subTest(var="GIT_CONFIG_COUNT"), mock.patch.dict(os.environ, env):
            wf._worktree_stamp(str(self.root))
            self.assertFalse(self.marker.exists())

    # ----- review round 3, finding 1: a filter in the checkout's own config refuses
    def write_config(self, where, text):
        path = {"local": self.root / ".git" / "config",
                "worktree": self.root / ".git" / "config.worktree"}[where]
        with open(path, "a") as fh:
            fh.write(text)

    def ready(self):
        """A started task and a dirty checkout, before any filter is configured."""
        self.started()
        self.dirty()
        self.owner_path = self.path("t1")

    def every_command(self, label, expect_file):
        """Each ownership command refuses (exit 2, names the file and the way out), runs no
        program and changes nothing."""
        at = f"path:{self.root}"
        launched = self.launches()
        before = (self.owner_path.read_bytes(), wf.git(self.root, "rev-parse", "HEAD"))
        for argv in (("status", "t1", "--worktree", at, "--json"),
                     ("release", "t1", "--worktree", at),
                     ("release", "t1", "--worktree", at, "--apply"),
                     ("switch", "t1", "claude", "--worktree", at),
                     ("switch", "t1", "claude", "--worktree", at, "--dry-run"),
                     ("start", "t2", "codex", "do", "it"),
                     ("start", "t2", "codex", "do", "it", "--dry-run"),
                     ("sessions",)):
            with self.subTest(label=label, argv=argv[0]):
                code, out = self.cli(*argv)
                self.assertEqual(code, wf.REFUSED, (label, argv, out))
                self.assertIn(expect_file, out)
                self.assertIn("filter", out)
                self.assertIn("global git config", out)
                self.assertFalse(self.marker.exists(), (label, argv))
        self.assertEqual((self.owner_path.read_bytes(), wf.git(self.root, "rev-parse", "HEAD")),
                         before)
        self.assertEqual(self.launches(), launched)

    def test_every_filter_variable_in_every_scope_refuses_every_command(self):
        for kind in self.KINDS:
            for where, name in (("local", ".git/config"), ("include", "inc.cfg"),
                                ("worktree", "config.worktree")):
                with self.subTest(kind=kind, where=where):
                    self.reset()
                    self.ready()
                    self.configure(kind, where)
                    self.every_command((kind, where), name)

    def test_the_other_driver_names_and_variables_refuse_too(self):
        cases = {
            "empty subsection": ('[filter ""]\n\tclean = {t}\n', "local"),  # git accepts it
            "equals sign": ('[filter "a=b"]\n\tclean = {t}\n', "local"),
            "quote": ('[filter "we\\"ird"]\n\tclean = {t}\n', "local"),
            "space": ('[filter "a b"]\n\tsmudge = {t}\n', "local"),
            "an unknown variable": ('[filter "mk"]\n\tfoo = bar\n', "local"),
            "no subsection": ('[filter]\n\tclean = {t}\n', "local"),
            "capitals": ('[FILTER "MK"]\n\tClean = {t}\n', "local"),
            "worktree, empty subsection": ('[filter ""]\n\tclean = {t}\n', "worktree"),
        }
        for label, (text, where) in cases.items():
            with self.subTest(label):
                self.reset()
                self.ready()
                if where == "worktree":
                    tw.git(self.root, "config", "extensions.worktreeConfig", "true")
                self.write_config(where, text.format(t=self.tool))
                self.attributes("")
                self.every_command(label, "config.worktree" if where == "worktree" else ".git/config")

    def test_an_included_file_under_includeif_refuses(self):
        inc = self.tmp / "cond.cfg"
        inc.write_text(f'[filter "mk"]\n\tclean = {self.tool}\n')
        self.ready()
        self.write_config("local", f'[includeIf "gitdir:{self.root}/"]\n\tpath = {inc}\n')
        self.every_command("includeIf", "cond.cfg")

    def test_a_redirected_config_listing_does_not_hide_a_local_filter(self):
        # GIT_CONFIG=/dev/null redirects `git config --list` alone; the ordinary local driver
        # then ran. The shell's GIT_* variables are ignored, so the listing sees the file.
        self.started()
        self.dirty()
        self.configure("clean", "local")
        for var, value in (("GIT_CONFIG", os.devnull), ("GIT_CONFIG_GLOBAL", os.devnull),
                           ("GIT_CONFIG_SYSTEM", os.devnull), ("GIT_CONFIG_NOSYSTEM", "1"),
                           ("GIT_DIR", str(self.tmp / "nowhere")),
                           ("GIT_CONFIG_COUNT", "0")):
            with self.subTest(var=var), mock.patch.dict(os.environ, {var: value}):
                code, out = self.cli("status", "t1", "--worktree", f"path:{self.root}", "--json")
                self.assertEqual(code, wf.REFUSED, out)
                self.assertFalse(self.marker.exists())

    def test_the_environment_of_an_own_git_call_holds_no_variable_of_the_caller(self):
        env = {"GIT_CONFIG": "x", "GIT_AUTHOR_NAME": "x", "GIT_EXEC_PATH": "/x", "GIT_SSH": "x",
               "GIT_PAGER": "x", "GIT_TRACE": "1", "GIT_CONFIG_GLOBAL": "x", "GIT_DIR": "/x",
               "GIT_CONFIG_KEY_0": "filter.mk.clean", "GIT_CONFIG_VALUE_0": "x",
               "GIT_CONFIG_COUNT": "7"}
        with mock.patch.dict(os.environ, env):
            got = wf._own_git_env(self.root)
        self.assertEqual(sorted(k for k in got if k.startswith("GIT_") and k not in wf.GIT_LOCAL_ENV
                                and not k.startswith("GIT_CONFIG_")), [])
        self.assertEqual(got["GIT_CONFIG_COUNT"], str(len(wf._GIT_BASE_CONFIG)))
        self.assertEqual({got[f"GIT_CONFIG_KEY_{i}"] for i in range(len(wf._GIT_BASE_CONFIG))},
                         {k for k, _ in wf._GIT_BASE_CONFIG})
        self.assertEqual(got["GIT_NO_LAZY_FETCH"], "1")

    def test_a_filter_in_global_config_is_the_users_own_and_still_runs(self):
        # a globally installed Git LFS keeps working: only the checkout's own config refuses
        (self.home / ".gitconfig").write_text(f'[filter "mk"]\n\tclean = {self.tool}\n')
        self.dirty()
        code, out = self.cli("status", "t1", "--worktree", f"path:{self.root}", "--json")
        self.assertEqual(code, wf.OK, out)
        self.assertTrue(self.marker.exists())

    def test_a_filter_set_through_the_callers_environment_is_ignored(self):
        cfg = self.tmp / "globalcfg"
        subprocess.run(["git", "config", "--file", str(cfg), "filter.mk.clean", str(self.tool)],
                       check=True)
        self.dirty()
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(cfg)}):
            code, out = self.cli("status", "t1", "--worktree", f"path:{self.root}", "--json")
        self.assertEqual(code, wf.OK, out)
        self.assertFalse(self.marker.exists())

    # ----- review round 3, finding 1 completed: every git call of aw ignores the shell's GIT_*
    def test_the_other_git_helpers_ignore_the_shells_git_variables(self):
        other = self.tmp / "other"
        other.mkdir()
        tw.git(other, "init", "-q", "-b", "elsewhere")
        tw.git(other, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q",
               "--allow-empty", "-m", "o")
        head = wf.git(self.root, "rev-parse", "HEAD")
        env = {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(wf.git(self.root, "branch", "--show-current"), "main")
            self.assertEqual(wf.git_toplevel(self.root), os.path.realpath(self.root))
            self.assertEqual(wf._git_text(self.root, "branch", "--show-current"), "main")
            self.assertEqual(wf._git_text(self.root, "rev-parse", "HEAD"), head)
            self.assertTrue(wf._commit_in(head, self.root))
        cfg = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.abbrev",
               "GIT_CONFIG_VALUE_0": "12"}
        with mock.patch.dict(os.environ, cfg):
            self.assertEqual(len(wf.git(self.root, "rev-parse", "--short", "HEAD")), 7)
            self.assertEqual(len(wf._git_text(self.root, "rev-parse", "--short", "HEAD")), 7)

    def verify(self, **kw):
        return wf._verify_done({"id": "a"}, wf.git(self.root, "rev-parse", "HEAD"),
                               f"path:{self.root}", self.env, **kw)

    def test_a_task_checkout_with_a_local_filter_fails_its_verification(self):
        self.dirty()
        self.configure("clean", "local")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            res = self.verify()
        self.assertFalse(res["ok"], out.getvalue())
        self.assertIn("filter", " ".join(res["reasons"]))
        self.assertFalse(self.marker.exists())

    def test_a_task_checkout_that_gains_a_filter_during_its_checks_fails(self):
        def checks(*a, **k):
            self.configure("clean", "local")
            return {"results": [], "reasons": []}
        with mock.patch.object(wf.wfgraph.verify, "complete", side_effect=checks), \
                contextlib.redirect_stdout(io.StringIO()):
            res = self.verify()
        self.assertFalse(res["ok"])
        self.assertIn("filter", " ".join(res["reasons"]))
        self.assertFalse(self.marker.exists())

    def test_a_task_checkout_without_a_filter_still_verifies_under_a_hostile_environment(self):
        other = self.tmp / "other"
        other.mkdir()
        tw.git(other, "init", "-q", "-b", "elsewhere")
        (other / "dirty").write_text("x\n")
        with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git"),
                                          "GIT_WORK_TREE": str(other)}), \
                contextlib.redirect_stdout(io.StringIO()):
            res = self.verify()
        self.assertTrue(res["ok"], res)

    def test_an_unlistable_config_refuses_without_naming_a_filter(self):
        for out in (b"local\0file:x\0filter.mk.clean", b"local\0filter.mk.clean\0",
                    b"local\0file:x\0filter.mk.clean\0local\0", b"junk"):
            with self.subTest(out=out), mock.patch.object(
                    wf, "_run_git", return_value=subprocess.CompletedProcess([], 0, out, b"")):
                with self.assertRaises(wf.Refused) as cm:
                    wf._refuse_local_filters(self.root)
                self.assertNotIsInstance(cm.exception, wf.ConfigRefused)
                self.assertIn("cannot read the git config", str(cm.exception))
        for bad in (None, subprocess.CompletedProcess([], 1, b"", b"")):
            with mock.patch.object(wf, "_run_git", return_value=bad):
                with self.assertRaises(wf.Refused):
                    wf._refuse_local_filters(self.root)

    def test_a_checkout_without_a_filter_is_not_refused(self):
        self.started()
        self.dirty()
        self.assertEqual(self.cli("status", "t1", "--worktree", f"path:{self.root}", "--json")[0],
                         wf.OK)


    def test_a_submodule_s_own_config_does_not_run(self):
        sub = self.tmp / "subsrc"
        sub.mkdir()
        tw.git(sub, "init", "-q", "-b", "main")
        (sub / "f").write_text("x\n")
        tw.git(sub, "add", "-A")
        tw.git(sub, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "s")
        tw.git(self.root, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
               str(sub), "mod")
        self.commit("mod")
        subprocess.run(["git", "-C", str(self.root / "mod"), "config", "core.fsmonitor",
                        str(self.tool)], check=True)
        (self.root / "mod" / "f").write_text("changed\n")
        self.cli("status", "t1", "--worktree", f"path:{self.root}", "--json")
        self.cli("release", "t1", "--worktree", f"path:{self.root}", "--apply")
        self.assertFalse(self.marker.exists())


class StampIntegrityTests(tf.FenceBase):
    """Review 2, findings 8 and 13: a changed gitlink is not hidden by configuration, a symlink
    and a file of the same bytes are different states, and a branch the record cannot hold is
    refused instead of reading as a detached HEAD."""

    def submodule(self):
        sub = self.tmp / "subsrc"
        sub.mkdir()
        tw.git(sub, "init", "-q", "-b", "main")
        (sub / "f").write_text("x\n")
        tw.git(sub, "add", "-A")
        tw.git(sub, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "s")
        tw.git(self.root, "-c", "protocol.file.allow=always", "submodule", "add", "-q",
               str(sub), "mod")
        self.commit("mod")

    def handoff_committed_with_a_gitlink_change(self):
        """A handoff naming the parent commit, committed together with a new commit of `mod`."""
        parent = wf.git(self.root, "rev-parse", "HEAD")
        tw.git(self.root / "mod", "-c", "user.email=t@example.invalid", "-c", "user.name=t",
               "commit", "-q", "--allow-empty", "-m", "moved")
        h = self.root / "docs/agent/tasks/t1/HANDOFF.md"
        h.parent.mkdir(parents=True)
        h.write_text(f"branch: main\nHEAD: {parent[:9]}\n")
        tw.git(self.root, "add", "-A")
        tw.git(self.root, "add", "-f", "mod")  # -A skips a submodule marked ignore=all
        self.commit("handoff and a new submodule commit")
        self.assertIn("mod", wf.git(self.root, "diff", "--name-only", "--ignore-submodules=none",
                                    "HEAD~1", "HEAD"))

    def refused_switch(self):
        code, out = self.cli("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("does not follow the handoff format", out)
        self.assertEqual(self.launches(), 0)

    def test_a_gitlink_change_with_the_handoff_is_not_hidden_by_diff_ignore_submodules(self):
        self.submodule()
        tw.git(self.root, "config", "diff.ignoreSubmodules", "all")
        self.handoff_committed_with_a_gitlink_change()
        self.refused_switch()

    def test_a_gitlink_change_with_the_handoff_is_not_hidden_by_gitmodules_ignore(self):
        self.submodule()
        tw.git(self.root, "config", "-f", ".gitmodules", "submodule.mod.ignore", "all")
        tw.git(self.root, "add", ".gitmodules")
        self.commit("ignore the submodule")
        self.handoff_committed_with_a_gitlink_change()
        self.refused_switch()

    def test_a_handoff_alone_after_a_gitlink_is_still_accepted(self):
        self.submodule()
        tw.git(self.root, "config", "diff.ignoreSubmodules", "all")
        parent = wf.git(self.root, "rev-parse", "HEAD")
        h = self.root / "docs/agent/tasks/t1/HANDOFF.md"
        h.parent.mkdir(parents=True)
        h.write_text(f"branch: main\nHEAD: {parent[:9]}\n")
        tw.git(self.root, "add", "-A")
        self.commit("handoff")
        self.ok("switch", "t1", "claude", "--worktree", f"path:{self.root}")

    def test_a_symlink_replacing_an_untracked_file_of_the_same_bytes_changes_the_fingerprint(self):
        u = self.root / "u"
        u.write_bytes(b"target")
        as_file = wf._worktree_stamp(str(self.root))
        self.handed_off("t1", text=f"Worktree / branch: main\nHEAD: {as_file['head'][:9]} dirty: u\n")
        u.unlink()
        os.symlink("target", u)
        as_link = wf._worktree_stamp(str(self.root))
        self.assertTrue(as_file["dirty"] and as_link["dirty"])
        self.assertNotEqual(as_file["fingerprint"], as_link["fingerprint"])
        code, out = self.cli("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("uncommitted changes differ", out)

    def test_a_branch_the_record_cannot_hold_is_refused_not_read_as_detached(self):
        long = "/".join(c * 100 for c in "abc")
        tw.git(self.root, "checkout", "-q", "-b", long)
        with self.assertRaises(wf.Refused) as cm:
            wf._worktree_stamp(str(self.root))
        self.assertIn("cannot be recorded", str(cm.exception))
        self.assertIn("rename the branch", str(cm.exception))
        h = self.root / "docs/agent/tasks/t1/HANDOFF.md"
        h.parent.mkdir(parents=True)
        h.write_text(f"branch: {long}\nHEAD: {wf.git(self.root, 'rev-parse', 'HEAD')[:9]}\n")
        code, out = self.cli("release", "t1", "--worktree", f"path:{self.root}", "--handoff",
                             str(h), "--apply")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("rename the branch", out)
        self.assertFalse(self.path().exists())


class StartBindingTests(tf.FenceBase):
    """Finding 2: until a start lease is bound to the worktree it created, a switch of another
    task into a worktree that did not exist at its start is refused."""

    def setUp(self):
        super().setUp()
        self.real_orca()
        self.nest_out = self.tmp / "nested.out"
        self.env["NEST_OUT"] = str(self.nest_out)
        self.nested = self.tmp / "nested.sh"

    def nested_switch(self, task="t2"):
        """A script run inside `worktree create`, after the worktree exists: task t2 is handed
        off in it and then switched into it, as a second agent would, in the same instant."""
        self.nested.write_text(f"""d=$1
/bin/mkdir -p "$d/docs/agent/tasks/{task}"
b=$("$GIT" -C "$d" branch --show-current)
h=$("$GIT" -C "$d" rev-parse HEAD | /usr/bin/cut -c1-9)
printf 'branch: %s\nHEAD: %s\n' "$b" "$h" > "$d/docs/agent/tasks/{task}/HANDOFF.md"
{shlex.quote(sys.executable)} {shlex.quote(str(tf.SCRIPT))} release {task} --home {shlex.quote(str(self.home))} --worktree "path:$d" --handoff "$d/docs/agent/tasks/{task}/HANDOFF.md" --apply
{shlex.quote(sys.executable)} {shlex.quote(str(tf.SCRIPT))} switch {task} claude --home {shlex.quote(str(self.home))} --worktree "path:$d"
echo "switch exit $?"
""")
        self.env["NESTED"] = str(self.nested)

    def test_a_switch_between_create_and_bind_is_refused(self):
        self.nested_switch("t2")
        self.ok("start", "t1", "codex", "do", "it")
        nested = self.nest_out.read_text()
        self.assertIn("switch exit 2", nested)
        self.assertIn("may be the one task t1 is creating", nested)
        self.assertEqual(self.launches(), 1, nested)  # the start; the switch never launched
        self.assertIsNone(self.record("t1")["current"]["key"])  # provisional: aw never guesses

    def test_a_provisional_start_blocks_new_worktrees_until_released_from_its_own(self):
        self.ok("start", "t1", "codex", "do", "it")
        self.assertIsNone(self.record("t1")["current"]["key"])
        new = self.wts / "t1"
        self.assertTrue(new.is_dir())  # create did succeed
        out = self.refused("switch", "t2", "claude", "--worktree", f"path:{new}")
        self.assertIn("may be the one task t1 is creating", out)  # names the blocking task
        self.assertEqual(self.launches(), 1)
        # the printed --unbound recovery, run as printed, refuses to free a start that made one
        unbound = printed_command(out, "aw release t1 --unbound")
        code, refusal = self.cli(*unbound[1:])
        self.assertEqual(code, wf.REFUSED, refusal)
        self.assertIn("worktrees were created since", refusal)
        self.assertIn(os.path.realpath(new), refusal)
        self.assertEqual(self.record("t1")["current"]["status"], "active")
        # the writer's own release, from its worktree, binds and frees it
        self.handed_off_in(new, "t1")
        self.assertEqual(self.record("t1")["current"]["key"], wf._checkout(new).key)
        tw.git(new, "add", "-A")
        tw.git(new, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-q",
               "-m", "handoff")
        self.handed_off_in(new, "t2")
        self.ok("switch", "t2", "claude", "--worktree", f"path:{new}")
        self.assertEqual(self.launches(), 2)

    def test_a_nonzero_create_keeps_the_lease_provisional_with_a_working_recovery(self):
        self.env["CREATE_EXIT"] = "3"
        code, out = self.cli("start", "t1", "codex", "do", "it")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIsNone(self.record("t1")["current"]["key"])
        unbound = printed_command(out, "aw release t1 --unbound")
        code, refusal = self.cli(*unbound[1:])  # it did create a worktree: not freed
        self.assertEqual(code, wf.REFUSED, refusal)
        self.assertIn(os.path.realpath(self.wts / "t1"), refusal)
        self.handed_off_in(self.wts / "t1", "t1")  # the printed advice: release from there
        self.assertEqual(self.record("t1")["current"]["status"], "released")

    def test_a_start_that_failed_before_any_worktree_releases_unbound_as_printed(self):
        self.env["PRE_FAIL"] = "1"
        code, out = self.cli("start", "t1", "codex", "do", "it")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertFalse((self.wts / "t1").exists())
        self.assertIsNone(self.record("t1")["current"]["key"])
        unbound = printed_command(out, "aw release t1 --unbound")
        dry = self.cli(*unbound[1:-1])  # the dry run first: exit 1, nothing written
        self.assertEqual(dry[0], wf.CHANGES, dry[1])
        self.assertEqual(self.record("t1")["current"]["status"], "active")
        self.ok(*unbound[1:])
        cur = self.record("t1")["current"]
        self.assertEqual((cur["status"], cur["worktree"], cur["key"], cur["stamp"], cur["handoff"]),
                         ("released", None, None, None, None))
        code, out = self.cli(*unbound[1:])  # again: already released, nothing to do
        self.assertEqual(code, wf.OK, out)
        self.assertIn("already released", out)
        del self.env["PRE_FAIL"]
        self.ok("start", "t1", "codex", "do", "it")  # no dead end: the task can start again
        self.assertEqual(self.launches(), 1)

    def test_a_failed_start_while_another_task_holds_main_is_not_a_dead_end(self):
        self.started("t1")  # t1 is active on the main checkout
        self.bind_started("t1", self.root)
        self.env["PRE_FAIL"] = "1"
        code, out = self.cli("start", "t2", "codex", "do", "it")
        self.assertEqual(code, wf.REFUSED, out)
        printed = printed_command(out, "aw release t2 --unbound")
        self.ok(*printed[1:])  # works as printed although t1 holds the main checkout it names
        self.assertEqual(self.record("t2")["current"]["status"], "released")
        self.assertEqual(self.record("t1")["current"]["status"], "active")

    def test_two_provisional_starts_release_in_either_order(self):
        for order in ((1, 2), (2, 1)):
            for t in ("t1", "t2"):
                self.cleanup_task(t)
            self.ok("start", "t1", "codex", "do", "it")
            self.ok("start", "t2", "codex", "do", "it")  # t1 is still provisional
            wt = {1: self.wts / "t1", 2: self.wts / "t2"}
            for n in order:
                self.handed_off_in(wt[n], f"t{n}")
            for n in (1, 2):
                cur = self.record(f"t{n}")["current"]
                self.assertEqual((cur["status"], cur["key"]),
                                 ("released", wf._checkout(wt[n]).key), order)

    def cleanup_task(self, t):
        d = self.wts / t
        if d.exists():
            tw.git(self.root, "worktree", "remove", "--force", str(d))
            tw.git(self.root, "branch", "-D", f"task/{t}")
        if self.path(t).exists():
            self.path(t).unlink()

    def test_a_later_provisional_start_names_the_blocking_task_and_its_release(self):
        self.ok("start", "t1", "codex", "do", "it")
        self.ok("start", "t2", "codex", "do", "it")
        self.handed_off_in(self.wts / "t2", "t3")
        out = self.refused("switch", "t3", "claude", "--worktree", f"path:{self.wts / 't2'}")
        self.assertIn("task t1", out)  # t1 began first: this worktree is newer than its start
        self.assertIn("aw release t1 --unbound", out)

    def test_an_unbound_release_is_refused_while_the_launch_runs(self):
        import fcntl
        self.env["PRE_FAIL"] = "1"
        self.cli("start", "t1", "codex", "do", "it")
        doc = self.record("t1")
        doc["current"]["launch"] = "pending"
        wf._write_owner(self.path("t1"), doc)
        fd = os.open(wf._launch_path(self.path("t1")), os.O_RDWR | os.O_CREAT)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        out = self.refused("release", "t1", "--unbound", "--apply")
        self.assertIn("being launched by another aw process", out)
        self.assertEqual(self.record("t1")["current"]["status"], "active")
        fcntl.flock(fd, fcntl.LOCK_UN)  # the launcher is gone: recoverable
        self.ok("release", "t1", "--unbound", "--apply")

    def test_an_unbound_release_that_cannot_tell_needs_a_person(self):
        self.env["PRE_FAIL"] = "1"
        self.cli("start", "t1", "codex", "do", "it")
        doc = self.record("t1")
        doc["current"]["existing"] = None  # the worktrees that existed were not recorded
        wf._write_owner(self.path("t1"), doc)
        out = self.refused("release", "t1", "--unbound", "--apply")
        self.assertIn("cannot tell whether this start made a worktree", out)
        out = self.refused("release", "t1", "--unbound", "--force", "--apply")  # no terminal
        self.assertIn("needs a person at a terminal", out)
        self.assertEqual(self.record("t1")["current"]["status"], "active")
        tf.ForceTests.person(self, "t1")
        self.ok("release", "t1", "--unbound", "--force", "--apply")
        self.assertEqual(self.record("t1")["current"]["status"], "released")

    def test_unbound_is_only_for_a_start_without_a_worktree(self):
        wt = self.started_new("t1")  # bound to its worktree
        out = self.refused("release", "t1", "--unbound", "--apply")
        self.assertIn("not a start lease without a worktree", out)
        self.assertIn(f"--worktree path:{os.path.realpath(wt)}", out)
        self.refused("release", "t1", "--force", "--apply")  # --force only goes with --unbound
        self.assertEqual(self.record("t1")["current"]["status"], "active")

    def test_a_release_cannot_bind_a_worktree_another_task_holds(self):
        self.ok("start", "t1", "codex", "do", "it")
        d = self.wts / "t1"
        other = wfowner.lease("1123456789abcdef", "start", "implementer", "claude", None, None,
                              "name:t2", *wf._checkout(d)[:2], "br-t1", "a" * 40, 1)
        common = wf._checkout(self.root).common
        wf._write_owner(self.path("t2"), wfowner.acquire(
            None, other, "t2", wf._owner_scope("t2", common), common))
        before = self.path("t1").read_bytes()
        hf = d / "docs/agent/tasks/t1/HANDOFF.md"
        hf.parent.mkdir(parents=True)
        hf.write_text("branch: task/t1\nHEAD: " + wf.git(d, "rev-parse", "HEAD")[:9] + "\n")
        out = self.refused("release", "t1", "--worktree", f"path:{d}", "--handoff", str(hf),
                           "--apply")
        self.assertIn("held by task t2", out)
        self.assertEqual(self.path("t1").read_bytes(), before)

    def test_a_release_from_an_old_checkout_cannot_stand_for_a_worktree_the_start_made(self):
        self.ok("start", "t1", "codex", "do", "it")  # made wts/t1, still unbound
        hf = self.root / "HANDOFF.md"
        hf.write_text("branch: main\nHEAD: " + wf.git(self.root, "rev-parse", "HEAD")[:9] + "\n")
        before = self.path("t1").read_bytes()
        out = self.refused("release", "t1", "--worktree", f"path:{self.root}", "--handoff",
                           str(hf), "--apply")
        self.assertIn("existed before task t1's start began", out)
        self.assertIn("worktrees created since", out)  # names the one it did make
        self.assertEqual(self.path("t1").read_bytes(), before)

    def test_worktrees_that_existed_stay_usable_and_other_starts_proceed(self):
        old = self.new_worktree("old")
        self.env["SHOW_FAIL"] = "1"
        self.ok("start", "t1", "codex", "do", "it")
        self.assertIsNone(self.record("t1")["current"]["key"])
        self.handed_off_in(old, "t2")
        self.ok("switch", "t2", "claude", "--worktree", f"path:{old}")  # existed at t1's start
        self.ok("start", "t3", "codex", "other")  # a parallel start is not fenced by t1
        self.assertEqual(self.launches(), 3)

    def test_past_the_bound_every_new_worktree_is_refused(self):
        a, b = self.new_worktree("a"), self.new_worktree("b")
        with mock.patch.object(wf, "EXISTING_MAX", 2):  # three worktrees exist: over the bound
            self.env["SHOW_FAIL"] = "1"
            self.ok("start", "t1", "codex", "do", "it")
        self.assertIsNone(self.record("t1")["current"]["existing"])
        self.handed_off_in(a, "t2")
        out = self.refused("switch", "t2", "claude", "--worktree", f"path:{a}")
        self.assertIn("task t1", out)


class FailClosedTests(tf.FenceBase):
    """Finding 3: another task's record that cannot be verified refuses a launch into a
    worktree of the same repository, and only of that repository."""

    def setUp(self):
        super().setUp()
        self.wt = self.started_new("t1")
        self.handed_off_in(self.wt, "t2", held=True)

    def switch_t2(self):
        return self.refused("switch", "t2", "claude", "--worktree", f"path:{self.wt}")

    def test_a_truncated_record_of_this_repository_refuses(self):
        self.path("t1").write_text("{")
        out = self.switch_t2()
        self.assertIn("is unreadable", out)
        self.assertIn("nothing was launched", out)
        self.assertEqual(self.launches(), 1)

    def test_an_unreadable_record_of_another_repository_does_not_block(self):
        elsewhere = self.owners() / "t9@0badc0de.json"
        elsewhere.write_text("{")
        # t1 still holds the worktree: the refusal must name t1, not the foreign file
        out = self.switch_t2()
        self.assertIn("held by task t1", out)
        self.assertNotIn("t9@0badc0de", out)

    def test_a_partial_active_record_with_a_path_but_no_key_refuses(self):
        doc = self.record("t1")
        doc["current"].update(key=None, via="switch")
        self.path("t1").write_text(json.dumps(doc))  # the writer itself would not write this
        out = self.switch_t2()
        self.assertIn("worktree and key must both be set", out)
        self.assertEqual(self.launches(), 1)

    def test_a_failing_listing_refuses(self):
        real = os.listdir

        def boom(p="."):
            if str(p) == str(self.owners()):
                raise PermissionError(13, "Permission denied")
            return real(p)
        with mock.patch.object(wf.os, "listdir", boom):
            out = self.switch_t2()
        self.assertIn("cannot list the ownership records", out)
        self.assertEqual(self.launches(), 1)


class PinnedTargetTests(Race, tf.FenceBase):
    """Finding 5: a switch launches into the checkout it checked, and rechecks that identity
    when it reserves; two repositories whose names differ by a trailing space stay apart."""

    def setUp(self):
        super().setUp()
        self.a = self.started_new("t1")  # released below: free for t1 to come back to
        self.handed_off_in(self.a, "t1")
        self.b = self.started_new("t2")  # t2 is active here
        (self.bin / "orca").write_text(tf.FAKE_ORCA)  # logs every argument of a launch
        self.alias = self.tmp / "alias"
        os.symlink(self.a, self.alias)

    def last_selector(self):
        args = self.log.read_text().split("==LAUNCH==\n")[-2].split("\n--\n")
        return args[args.index("--worktree") + 1]

    def retarget(self):
        os.unlink(self.alias)
        os.symlink(self.b, self.alias)

    def test_the_launch_goes_to_the_checked_path_not_the_mutable_alias(self):
        with self.during_reserve(self.retarget):
            out = self.ok("switch", "t1", "claude", "--worktree", f"path:{self.alias}")
        self.assertEqual(self.last_selector(), f"path:{os.path.realpath(self.a)}", out)

    def test_a_checkout_replaced_before_the_reservation_is_refused(self):
        def swap():
            os.rename(self.a, f"{self.a}.old")
            os.symlink(self.b, self.a)  # the checked path now names t2's checkout
        before = self.launches()
        with self.during_reserve(swap):
            out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.a}")
        self.assertIn("changed while this command ran", out)
        self.assertEqual(self.launches(), before)
        self.assertEqual(self.record("t1")["current"]["status"], "released")

    def test_a_name_selector_launches_where_it_was_checked(self):
        # `active` style selectors: orca resolves them at call time, so aw must pass the path
        (self.bin / "orca").write_text(tf.FAKE_ORCA.replace(
            tw.SHOW_OK, f'[ "$2" = show ] && {{ printf \'{{"result": {{"worktree": {{"path": '
            f'"%s"}}}}}}\' "{self.a}"; exit 0; }}'))
        self.ok("switch", "t1", "claude", "--worktree", "name:whatever")
        self.assertEqual(self.last_selector(), f"path:{os.path.realpath(self.a)}")

    def test_a_trailing_space_in_a_checkout_name_is_kept(self):
        d = self.tmp / "repo "
        d.mkdir()
        tw.git(d, "init", "-q", "-b", "main")
        self.assertEqual(wf._checkout(d)[0], os.path.realpath(d))


class RecordIdentityTests(tf.FenceBase):
    """Finding 6: GitHub issue 42 and the local task `issue-42` share one record name; a record
    is only ever read, replaced or released as its own task's."""

    def setUp(self):
        super().setUp()
        self.started_new("42")  # record of GitHub issue 42, in the worktree issue-42
        self.wt = self.wts / "issue-42"

    def test_the_two_forms_share_a_file_name(self):
        self.assertEqual(self.path("42"), self.path("issue-42"))

    def test_releasing_the_local_task_does_not_touch_the_issue_record(self):
        before = self.path("42").read_bytes()
        out = self.refused("release", "issue-42", "--worktree", f"path:{self.wt}", "--apply")
        self.assertIn("belongs to task 42", out)
        self.assertEqual(self.path("42").read_bytes(), before)
        self.assertEqual(self.record("42")["current"]["status"], "active")

    def test_starting_the_local_task_is_refused(self):
        out = self.refused("start", "issue-42", "codex", "do", "it")
        self.assertIn("belongs to task 42", out)
        self.assertEqual(self.launches(), 1)

    def test_switching_the_local_task_is_refused_and_launches_nothing(self):
        self.handed_off_in(self.wt, "42")
        out = self.refused("switch", "issue-42", "claude", "--worktree", f"path:{self.wt}")
        self.assertIn("belongs to task 42", out)
        self.assertEqual(self.launches(), 1)
        self.assertEqual(self.record("42")["current"]["status"], "released")

    def test_status_of_the_local_task_does_not_report_the_issue_lease(self):
        code, out = self.cli("status", "issue-42", "--worktree", f"path:{self.wt}")
        self.assertIn("does not belong", out)
        self.assertNotIn("active", out)

    def test_the_same_task_still_works(self):
        self.handed_off_in(self.wt, "42")
        self.ok("switch", "#42", "claude", "--worktree", f"path:{self.wt}")
        self.assertEqual(self.launches(), 2)


class StaleHandoffTests(Race, tf.FenceBase):
    """Finding 7: between the verification and the reservation the checkout or the handoff may
    change; the locked step compares the whole record and verifies the state again."""

    def setUp(self):
        super().setUp()
        self.wt = self.started_new("t1")
        self.handed_off_in(self.wt, "t1")
        self.before = self.launches()

    def switch(self):
        return self.refused("switch", "t1", "claude", "--worktree", f"path:{self.wt}")

    def test_a_file_added_after_the_verification_refuses(self):
        with self.during_reserve(lambda: (self.wt / "late.txt").write_text("x\n")):
            out = self.switch()
        self.assertIn("changed", out)
        self.assertEqual(self.launches(), self.before)
        self.assertEqual(self.record("t1")["current"]["status"], "released")

    def test_a_handoff_replaced_and_released_again_refuses(self):
        h = self.wt / "docs/agent/tasks/t1/HANDOFF.md"

        def rerelease():
            h.write_text(h.read_text() + "newer notes\n")
            self.ok("release", "t1", "--worktree", f"path:{self.wt}", "--handoff", str(h),
                    "--apply")
        with self.during_reserve(rerelease):
            out = self.switch()
        self.assertIn("ownership changed while this command ran", out)
        self.assertEqual(self.launches(), self.before)

    def test_an_untouched_checkout_still_switches(self):
        with self.during_reserve(lambda: None):
            self.ok("switch", "t1", "claude", "--worktree", f"path:{self.wt}")
        self.assertEqual(self.launches(), self.before + 1)


class IndexAndHiddenStateTests(tf.FenceBase):
    """Finding 8: the stamp covers the index on its own, and tracked files that git status
    hides (assume-unchanged, skip-worktree) when they exist on disk."""

    def setUp(self):
        super().setUp()
        self.f = self.root / "f.txt"
        self.f.write_text("base\n")
        tw.git(self.root, "add", "f.txt")
        self.commit("f")

    def put_text(self, text):
        self.f.write_text(text)

    def stage(self, text):
        self.put_text(text)
        tw.git(self.root, "add", "f.txt")

    def release(self, task="t1"):
        h = self.root / "docs/agent/tasks" / task / "HANDOFF.md"
        h.parent.mkdir(parents=True, exist_ok=True)
        dirty = wf._worktree_stamp(str(self.root), os.path.relpath(h, self.root))["dirty"]
        h.write_text(f"branch: main\nHEAD: {wf.git(self.root, 'rev-parse', 'HEAD')[:9]}"
                     f"{' dirty: f.txt' if dirty else ''}\n")
        self.ok("release", task, "--worktree", f"path:{self.root}", "--handoff", str(h),
                "--apply")

    def switch(self):
        return self.cli("switch", "t1", "claude", "--worktree", f"path:{self.root}")

    def test_a_different_staged_version_with_the_same_worktree_file_refuses(self):
        self.stage("A\n")
        self.put_text("W\n")
        self.release()
        self.stage("B\n")
        self.put_text("W\n")  # status is still MM and the diff against HEAD is unchanged
        code, out = self.switch()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("uncommitted changes differ", out)
        self.assertEqual(self.launches(), 0)

    def test_an_unchanged_mixed_state_still_switches(self):
        self.stage("A\n")
        self.put_text("W\n")
        self.release()
        self.assertEqual(self.switch()[0], wf.OK)

    def hidden(self, flag):
        tw.git(self.root, "update-index", flag, "f.txt")

    def test_an_edit_to_an_assume_unchanged_file_refuses(self):
        self.hidden("--assume-unchanged")
        self.put_text("edit one\n")
        self.release()
        self.put_text("edit two\n")
        code, out = self.switch()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("uncommitted changes differ", out)

    def test_an_edit_to_a_skip_worktree_file_refuses(self):
        self.hidden("--skip-worktree")
        self.put_text("edit one\n")
        self.release()
        self.put_text("edit two\n")
        code, out = self.switch()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("uncommitted changes differ", out)

    def test_a_sparse_file_absent_from_disk_does_not_block(self):
        self.hidden("--skip-worktree")
        self.f.unlink()
        self.assertFalse(wf._worktree_stamp(str(self.root))["dirty"])
        self.release()
        self.assertEqual(self.switch()[0], wf.OK)


class LegacyHandoffContentTests(tf.FenceBase):
    """Finding 9, and review 2 finding 7: a legacy handoff (no release record) must follow the
    handoff grammar and state the worktree's state; the same line the template and the skill
    teach passes, and a HEAD field that does not name the commit fails whatever else is said."""

    def setUp(self):
        super().setUp()
        (self.root / "wip.txt").write_text("uncommitted\n")  # the branch is dirty
        self.head = wf.git(self.root, "rev-parse", "HEAD")
        self.h = self.root / "docs/agent/tasks/t1/HANDOFF.md"
        self.h.parent.mkdir(parents=True)

    def switch(self, text):
        self.h.write_text(text)
        return self.cli("switch", "t1", "claude", "--worktree", f"path:{self.root}")

    def refused_for(self, text, *words):
        code, out = self.switch(text)
        self.assertEqual(code, wf.REFUSED, (text, out))
        self.assertIn("does not follow the handoff format", out)
        for w in words:
            self.assertIn(w, out)
        self.assertEqual(self.launches(), 0)

    def test_contradicting_fields_are_refused(self):
        self.refused_for(f"Branch: mainline\nBase: {self.head[:9]}\nHEAD: 0000000\n"
                         "Clean, not dirty\n")

    def test_a_head_field_that_is_not_a_commit_is_refused_whatever_the_text_says(self):
        for head_line in ("**HEAD:** 0000000", "HEAD: unknown", "HEAD: dirty: wip.txt",
                          f"HEAD: 0000000 {self.head[:9]}"):
            for tail in ("Dirty: false", "Dirty: no", f"{self.head[:9]} dirty: wip.txt"):
                with self.subTest(head_line=head_line, tail=tail):
                    self.refused_for(f"Branch: main\nBase: {self.head[:9]}\n{head_line}\n{tail}\n")

    def test_a_dirty_worktree_needs_dirty_colon_in_the_head_field(self):
        for text in (f"branch: main\nHEAD: {self.head[:9]}\nDirty: yes\n",
                     f"branch: main\nHEAD: {self.head[:9]}\ndirty: wip.txt\n"):
            with self.subTest(text=text):
                self.refused_for(text, "says clean but the worktree has uncommitted changes")
        self.refused_for(f"branch: main\nHEAD: {self.head[:9]} dirty\n", 'not "dirty: <files>"')

    def test_review_3_the_head_and_branch_lines_are_exact_whole_lines(self):
        h = self.head[:9]
        for dirty_tail in (" dirty: no", " not dirty: wip.txt", " dirty:", f" HEAD: {'0' * 9}",
                           " dirty: none", f" dirty: wip.txt HEAD: {'0' * 9}"):
            with self.subTest(tail=dirty_tail):
                self.refused_for(f"Worktree / branch: wt / main\nHEAD: {h}{dirty_tail}\n")
                shutil.rmtree(self.tmp / "state", ignore_errors=True)
        (self.root / "wip.txt").unlink()  # a clean tree: `main_` is another branch than `main`
        for branch_line in ("Worktree / branch: wt / main_", "Branch: main_", "branch: main (pushed)"):
            with self.subTest(branch_line=branch_line):
                self.refused_for(f"{branch_line}\nHEAD: {h}\n", "branch field")
                shutil.rmtree(self.tmp / "state", ignore_errors=True)

    def test_a_checks_row_quoting_git_show_head_is_not_a_field(self):
        h = self.head[:9]
        code, out = self.switch(f"Worktree / branch: wt / main\nHEAD: {h} dirty: wip.txt\n"
                                "| Command | Result |\n| `git show HEAD:a.txt` | pass |\n")
        self.assertEqual(code, wf.OK, out)

    def test_a_handoff_that_names_the_state_is_accepted(self):
        code, out = self.switch(f"Worktree / branch: wt / main\nBase: {self.head[:9]}\nHEAD: "
                                f"{self.head[:9]} dirty: wip.txt\n")
        self.assertEqual(code, wf.OK, out)
        self.assertEqual(self.launches(), 1)

    def test_the_templates_head_line_passes_clean_and_dirty_with_base_behind_head(self):
        template = (Path(wf.__file__).resolve().parent.parent / "templates/HANDOFF.md").read_text()
        self.commit("later")  # Base is now behind HEAD
        head = wf.git(self.root, "rev-parse", "HEAD")
        base = wf.git(self.root, "rev-parse", "HEAD~1")
        for dirty in (True, False):
            with self.subTest(dirty=dirty):
                if not dirty:
                    (self.root / "wip.txt").unlink(missing_ok=True)
                head_value = f"{head[:9]} dirty: wip.txt" if dirty else head[:9]
                text = template.replace("{{BASE}}", base[:9]).replace("{{BRANCH}}", "main")
                text = text.replace("TODO(agent-workflow) / main", "wt / main").replace(
                    'TODO(agent-workflow): commit SHA, then " dirty: <files not committed>" if '
                    "any", head_value)
                self.assertEqual(self.switch(text)[0], wf.OK)
                shutil.rmtree(self.tmp / "state", ignore_errors=True)

    def test_the_recheck_ignores_the_handoff_timestamp(self):
        ticks = iter(range(1_700_000_000, 1_700_000_100))  # every call to the clock moves on
        with mock.patch.object(wf.time, "time", lambda: next(ticks)):
            code, out = self.switch(f"Worktree / branch: wt / main\nHEAD: {self.head[:9]} "
                                    "dirty: wip.txt\n")
        self.assertEqual(code, wf.OK, out)


class RenamedHandoffTests(tf.FenceBase):
    """Finding 10: a handoff naming an ancestor commit is accepted only when the handoff is the
    one path changed since; a rename into it removes another file and must not hide that."""

    def test_a_rename_into_the_handoff_is_refused(self):
        src = self.root / "src.txt"
        src.write_text("".join(f"line {i}\n" for i in range(40)))
        tw.git(self.root, "add", "src.txt")
        self.commit("add src")
        parent = wf.git(self.root, "rev-parse", "HEAD")
        h = self.root / "docs/agent/tasks/t1/HANDOFF.md"
        h.parent.mkdir(parents=True)
        os.rename(src, h)
        h.write_text(h.read_text() + f"branch: main\nHEAD: {parent[:9]}\n")
        tw.git(self.root, "add", "-A")
        self.commit("move src into the handoff")
        renamed = wf.git(self.root, "diff", "--name-status", "-M", "HEAD~1", "HEAD")
        self.assertTrue(renamed.startswith("R"), renamed)  # the setup is a detected rename
        code, out = self.cli("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("does not follow the handoff format", out)
        self.assertEqual(self.launches(), 0)

    def test_a_handoff_added_alone_after_the_named_commit_is_accepted(self):
        parent = wf.git(self.root, "rev-parse", "HEAD")
        h = self.root / "docs/agent/tasks/t1/HANDOFF.md"
        h.parent.mkdir(parents=True)
        h.write_text(f"branch: main\nHEAD: {parent[:9]}\n")
        tw.git(self.root, "add", "-A")
        self.commit("handoff")
        code, out = self.cli("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertEqual(code, wf.OK, out)


class HandoffUseTimeTests(tf.FenceBase):
    """Finding 11: the recorded local handoff is checked again, as a regular file inside the
    worktree that no symlink leads to, wherever it is used; a re-release is compared to the
    handoff it took over from by content (local) or URL (GitHub), not by path."""

    def setUp(self):
        super().setUp()
        self.wt = self.started_new("t1")
        self.handed_off_in(self.wt, "t1")
        self.h = self.wt / "docs/agent/tasks/t1/HANDOFF.md"
        self.before = self.launches()
        self.outside = self.tmp / "outside"
        self.outside.mkdir()

    def switch(self):
        return self.cli("switch", "t1", "claude", "--worktree", f"path:{self.wt}")

    def status(self):
        code, out = self.cli("status", "t1", "--worktree", f"path:{self.wt}", "--json")
        return code, json.loads(out)["handoff"]

    def test_a_handoff_replaced_by_a_symlink_to_the_same_bytes_is_refused(self):
        moved = self.outside / "HANDOFF.md"
        os.rename(self.h, moved)
        os.symlink(moved, self.h)
        code, out = self.switch()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("regular file inside the worktree", out)
        self.assertEqual(self.launches(), self.before)
        code, h = self.status()
        self.assertEqual(h["matches"], "no", h)

    def test_a_handoff_reached_through_a_symlinked_directory_is_refused(self):
        moved = self.outside / "t1"
        os.rename(self.h.parent, moved)
        os.symlink(moved, self.h.parent)
        code, out = self.switch()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertEqual(self.launches(), self.before)
        self.assertEqual(self.status()[1]["matches"], "no")

    def test_a_handoff_through_a_symlinked_directory_inside_the_worktree_is_refused(self):
        os.symlink(self.h.parent, self.wt / "p")
        before = self.record()
        out = self.refused("release", "t1", "--worktree", f"path:{self.wt}", "--handoff",
                           str(self.wt / "p" / "HANDOFF.md"), "--apply")
        self.assertIn("HANDOFF.md path inside the worktree", out)
        self.assertEqual(self.record(), before)
        # a link back at the worktree root is a symlink component too
        os.symlink(self.wt, self.wt / "root")
        self.refused("release", "t1", "--worktree", f"path:{self.wt}", "--handoff",
                     str(self.wt / "root" / "docs/agent/tasks/t1/HANDOFF.md"), "--apply")
        # the same file by its plain path still releases
        os.unlink(self.wt / "p")
        os.unlink(self.wt / "root")
        self.ok("release", "t1", "--worktree", f"path:{self.wt}", "--handoff", str(self.h),
                "--apply")

    def test_the_default_handoff_behind_a_symlinked_directory_is_refused_on_the_legacy_path(self):
        real = self.wt / "real_t3"
        real.mkdir()
        head = wf.git(self.wt, "rev-parse", "HEAD")[:9]
        # the tree is dirty (t1's own handoff is untracked), so the handoff says so
        (real / "HANDOFF.md").write_text(
            f"branch: {wf.git(self.wt, 'branch', '--show-current')}\n"
            f"HEAD: {head} dirty: docs/agent/tasks/t1/HANDOFF.md\n")
        t3 = self.wt / "docs/agent/tasks/t3"
        os.symlink(real, t3)
        before = self.launches()
        out = self.refused("switch", "t3", "claude", "--worktree", f"path:{self.wt}")
        self.assertIn("HANDOFF.md path inside the worktree", out)
        self.assertEqual(self.launches(), before)
        os.unlink(t3)
        os.rename(real, t3)
        self.ok("switch", "t3", "claude", "--worktree", f"path:{self.wt}")

    def test_a_handoff_path_that_is_not_printable_is_refused(self):
        odd = self.wt / "a\nownership: FORGED.md"
        odd.write_text(self.h.read_text())
        out = self.refused("release", "t1", "--worktree", f"path:{self.wt}", "--handoff", str(odd),
                           "--apply")
        self.assertIn("HANDOFF.md path inside the worktree", out)
        self.assertNotIn("\nownership: FORGED", out)

    def test_a_regular_handoff_still_matches_and_switches(self):
        self.assertEqual(self.status()[1]["matches"], "yes")
        self.assertEqual(self.switch()[0], wf.OK)

    def test_a_renamed_unchanged_handoff_cannot_re_release_a_started_takeover(self):
        self.ok("switch", "t1", "claude", "--worktree", f"path:{self.wt}")
        copy = self.wt / "copy.md"
        os.rename(self.h, copy)
        code, out = self.cli("release", "t1", "--worktree", f"path:{self.wt}", "--handoff",
                             str(copy), "--apply")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("took over from", out)

    def test_a_github_handoff_is_stale_by_its_url_alone(self):
        tw.git(self.root, "remote", "add", "origin", "https://github.com/o/r.git")
        tw.git(self.wt, "config", "--local", "user.name", "t")
        url = "https://github.com/o/r/issues/7#issuecomment-1"
        self.ok("release", "7", "--worktree", f"path:{self.wt}", "--handoff", url, "--apply")
        self.ok("switch", "7", "claude", "--worktree", f"path:{self.wt}")
        code, out = self.cli("release", "7", "--worktree", f"path:{self.wt}", "--handoff", url,
                             "--apply")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("took over from", out)


class GitHubHandoffOriginTests(tf.FenceBase):
    """Finding 12: a GitHub handoff is tied to this repository's origin at release and again at
    switch (no network), the host is anchored, and the prompt says it is attested, not read."""

    URL = "https://github.com/o/r/issues/42#issuecomment-123"

    def setUp(self):
        super().setUp()
        tw.git(self.root, "remote", "add", "origin", "https://github.com/o/r.git")
        self.ok("start", "42", "codex")
        self.before = self.launches()

    def release(self):
        return self.cli("release", "42", "--worktree", f"path:{self.root}", "--handoff", self.URL,
                        "--apply")

    def switch(self):
        return self.cli("switch", "42", "claude", "--worktree", f"path:{self.root}")

    def test_a_changed_origin_refuses_the_switch(self):
        self.assertEqual(self.release()[0], wf.OK)
        tw.git(self.root, "remote", "set-url", "origin", "https://github.com/different/repo.git")
        code, out = self.switch()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("this repository's GitHub remote", out)
        self.assertEqual(self.launches(), self.before)

    def test_a_removed_origin_refuses_the_switch(self):
        self.assertEqual(self.release()[0], wf.OK)
        tw.git(self.root, "remote", "remove", "origin")
        self.assertEqual(self.switch()[0], wf.REFUSED)
        self.assertEqual(self.launches(), self.before)

    def test_a_host_that_only_ends_in_github_com_does_not_qualify(self):
        for url in ("https://notgithub.com/o/r.git", "git@notgithub.com:o/r.git",
                    "https://example.com/github.com/o/r.git"):
            tw.git(self.root, "remote", "set-url", "origin", url)
            code, out = self.release()
            self.assertEqual(code, wf.REFUSED, (url, out))

    def test_a_url_whose_authority_is_hidden_behind_a_query_or_fragment_does_not_qualify(self):
        for url in ("https://example.org?@github.com/o/r.git", "https://example.org#@github.com/o/r.git",
                    "https://github.com/o/r.git?x=1", "https://github.com/o/r.git#x",
                    "https://example.org/x@github.com/o/r.git", "https://@/o/r.git",
                    "git@github.com@example.org:o/r.git", "git@example.org?@github.com:o/r.git",
                    "git@github.com:o/r.git#x", "https://github.com:bad/o/r.git"):
            tw.git(self.root, "remote", "set-url", "origin", url)
            code, out = self.release()
            self.assertEqual(code, wf.REFUSED, (url, out))

    def test_the_usual_github_remote_forms_qualify(self):
        for url in ("https://github.com/o/r.git", "https://github.com/o/r", "git@github.com:o/r.git",
                    "ssh://git@github.com/o/r.git", "git@legacy.github.com:O/R.git",
                    "https://user@github.com:443/o/r/"):
            tw.git(self.root, "remote", "set-url", "origin", url)
            code, out = self.release()
            self.assertEqual(code, wf.OK, (url, out))

    def test_the_prompt_says_the_handoff_was_attested_not_read(self):
        self.assertEqual(self.release()[0], wf.OK)
        code, out = self.switch()
        self.assertEqual(code, wf.OK, out)
        prompt = self.last_prompt()
        self.assertIn(self.URL, prompt)
        self.assertIn("did not read", prompt)
        self.assertNotIn("Skip the state comparison", prompt)
        self.assertNotIn("aw checked the handoff", prompt)
        self.assertIn("comment on issue #42", prompt)
        self.assertIn("read the actual `git rev-parse --short HEAD`", prompt)
        # #101 review 4: reading that exact comment is required before confirming
        self.assertIn(f"Before you edit anything or confirm, read the handoff {self.URL}.", prompt)
        self.assertIn("and `git status --short` now", prompt)  # a GitHub release excludes nothing


def printed_command(out, prefix, nth=0):
    """The argv of the nth command in `out` that starts with `prefix`, read the way a shell reads
    it, up to and including its --apply."""
    start = -1
    for _ in range(nth + 1):
        start = out.index(prefix, start + 1)
    lex = shlex.shlex(out[start:], posix=True)
    lex.whitespace_split = True
    argv = []
    for tok in lex:
        argv.append(tok)
        if tok == "--apply":
            return argv
    raise AssertionError(f"no --apply after {prefix!r} in {out!r}")


class RecoveryCommandTests(tf.FenceBase):
    """Finding 13: every printed recovery command quotes its arguments, keeps a selector as it
    was given and names the checkout the launch was really about."""

    person = tf.ForceTests.person

    def setUp(self):
        super().setUp()
        self.weird = self.tmp / "we ird $(touch pwned) ;&'x"
        self.weird.mkdir()
        tw.git(self.weird, "init", "-q", "-b", "main")
        os.chdir(self.weird)
        self.root = self.weird
        self.commit("init")

    def real_orca(self):  # the linked worktrees live in a directory with spaces and a `$(`
        super().real_orca()
        self.wts = self.tmp / "w ts $(touch pwned)"
        self.wts.mkdir()
        self.env["WTS"] = str(self.wts)

    def run_printed(self, argv):
        self.assertEqual(argv[0], "aw")
        code, out = self.cli(*argv[1:])
        self.assertEqual(code, wf.OK, out)
        self.assertFalse((self.weird / "pwned").exists() or Path("pwned").exists())

    def test_a_failed_takeover_recovers_with_a_handoff_path_that_has_spaces(self):
        self.started()
        hf = self.weird / "space here.md"
        hf.write_text("branch: main\nHEAD: " + wf.git(self.weird, "rev-parse", "HEAD")[:9] + "\n")
        self.ok("release", "t1", "--worktree", f"path:{self.weird}", "--handoff", str(hf),
                "--apply")
        code, out = self.cli("switch", "t1", "claude", "--worktree", f"path:{self.weird}",
                             env=dict(self.env, ORCA_EXIT="1"))
        self.assertEqual(code, wf.REFUSED, out)
        argv = printed_command(out, "aw release")
        self.assertIn(os.path.realpath(hf), argv)
        self.assertIn("path:" + os.path.realpath(self.weird), argv)
        self.run_printed(argv)
        self.assertEqual(self.record()["current"]["status"], "released")

    def test_a_failed_forced_switch_into_a_linked_worktree_says_to_rerun_it_not_to_release(self):
        wt = self.started_new("t1")
        self.person("t1")
        code, out = self.cli("switch", "t1", "claude", "--worktree", f"path:{wt}", "--force",
                             env=dict(self.env, LAUNCH_EXIT="1"))
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("rerun the same aw switch command with --force", out)
        self.assertNotIn("aw release", out)  # a forced lease has no handoff: releasing strands it
        launches = self.launches()
        self.person("t1")  # the retry the message asks for goes through to a launch
        code, out = self.cli("switch", "t1", "claude", "--worktree", f"path:{wt}", "--force")
        self.assertEqual(code, wf.OK, out)
        self.assertEqual(self.launches(), launches + 1)

    def test_a_failed_start_prints_a_recovery_that_runs_as_printed(self):
        self.real_orca()
        self.env["PRE_FAIL"] = "1"
        code, out = self.cli("start", "t1", "codex", "do", "it")
        self.assertEqual(code, wf.REFUSED, out)
        argv = printed_command(out, "aw release t1 --unbound")
        self.assertEqual(argv[argv.index("--worktree") + 1], "path:" + os.path.realpath(self.weird))
        self.run_printed(argv)  # the path has spaces and a `$(`: quoted, nothing runs
        self.assertEqual(self.record("t1")["current"]["status"], "released")

    def test_an_unreleased_start_says_how_to_release_it(self):
        self.real_orca()
        self.ok("start", "t1", "codex", "do", "it")
        code, out = self.cli("start", "t1", "codex", "again")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertNotIn("path:name:", out)
        self.assertIn("aw release t1 --handoff", out)  # the writer's, run in its worktree
        argv = printed_command(out, "aw release t1 --unbound")
        self.assertEqual(argv[argv.index("--worktree") + 1], "path:" + os.path.realpath(self.weird))

    def test_an_active_writers_hints_quote_the_path(self):
        top = os.path.realpath(self.started_new("t1"))
        code, out = self.cli("start", "t1", "codex", "again")
        self.assertEqual(code, wf.REFUSED, out)
        argv = printed_command(out, "aw release t1 --worktree")
        self.assertEqual(argv[argv.index("--worktree") + 1], "path:" + top)
        self.assertIn(shlex.quote(top), out)
        self.assertNotIn(f"git -C {top} ", out)

    def test_the_unbound_start_hints_quote_their_paths(self):
        self.real_orca()
        self.ok("start", "t1", "codex", "do", "it")
        new = self.wts / "t1"
        out = self.refused("switch", "t2", "claude", "--worktree", f"path:{new}")
        argv = printed_command(out, "aw release t1 --unbound")
        self.assertEqual(argv[argv.index("--worktree") + 1], "path:" + os.path.realpath(self.weird))
        code, refusal = self.cli(*argv[1:])  # a worktree was made: refused, and nothing ran
        self.assertEqual(code, wf.REFUSED, refusal)
        self.assertIn(os.path.realpath(new), refusal)
        self.assertFalse((self.weird / "pwned").exists() or Path("pwned").exists())


class RecordInvariantTests(tf.FenceBase):
    """Finding 14: the one reader enforces the invariants of a record (handoff kind against its
    fields, worktree against key, timestamps in range and in order), so no command trusts or
    crashes on a record that breaks them; whatever the writer produces passes the same reader."""

    person = tf.ForceTests.person

    def setUp(self):
        super().setUp()
        self.wt = self.started_new("t1")
        self.handed_off_in(self.wt, "t1")
        self.doc = self.record("t1")
        self.before = self.launches()

    def corrupt(self, change):
        doc = json.loads(json.dumps(self.doc))
        change(doc["current"])
        self.path("t1").write_text(json.dumps(doc))

    def every_command_refuses_cleanly(self):
        for argv in (("status", "t1", "--worktree", f"path:{self.wt}"),
                     ("status", "t1", "--worktree", f"path:{self.wt}", "--json"),
                     ("sessions",), ("sessions", "--json"),
                     ("switch", "t1", "claude", "--worktree", f"path:{self.wt}"),
                     ("release", "t1", "--worktree", f"path:{self.wt}", "--apply")):
            code, out = self.cli(*argv)  # an uncaught exception fails the test here
            self.assertNotEqual(code, wf.OK, (argv, out))
            self.assertNotIn("Traceback", out)
        self.assertEqual(self.launches(), self.before)

    def test_a_github_handoff_that_is_not_a_comment_url(self):
        def bad(c):
            c["handoff"] = {"kind": "github", "ref": "this is not a URL", "sha256": None,
                            "checked": True, "at": 5}
        self.corrupt(bad)
        self.every_command_refuses_cleanly()

    def test_a_local_handoff_without_a_digest(self):
        self.corrupt(lambda c: c["handoff"].update(sha256=None))
        self.every_command_refuses_cleanly()

    def test_a_local_handoff_that_was_not_checked_or_is_relative(self):
        self.corrupt(lambda c: c["handoff"].update(checked=False))
        self.every_command_refuses_cleanly()
        self.corrupt(lambda c: c["handoff"].update(ref="HANDOFF.md"))
        self.every_command_refuses_cleanly()

    def test_a_timestamp_beyond_the_calendar(self):
        self.corrupt(lambda c: c.update(acquired_at=10**12))
        self.every_command_refuses_cleanly()

    def test_a_release_before_the_acquisition(self):
        self.corrupt(lambda c: c.update(released_at=c["acquired_at"] - 1))
        self.every_command_refuses_cleanly()

    def test_a_worktree_without_a_key(self):
        self.corrupt(lambda c: c.update(key=None))
        self.every_command_refuses_cleanly()

    def test_every_record_the_writer_produces_passes_the_reader(self):
        tw.git(self.root, "remote", "add", "origin", "https://github.com/o/r.git")
        seen = []

        def read_all():
            for f in sorted(self.owners().glob("*.json")):
                seen.append(wf._read_owner(f))  # raises Refused when the reader rejects it

        read_all()                                           # released after a start
        self.ok("switch", "t1", "claude", "--worktree", f"path:{self.wt}")
        read_all()                                           # active, started
        h = self.wt / "docs/agent/tasks/t1/HANDOFF.md"
        h.write_text(h.read_text() + "more notes\n")
        self.ok("release", "t1", "--worktree", f"path:{self.wt}", "--handoff", str(h), "--apply")
        read_all()                                           # released again, a newer handoff
        code, _ = self.cli("switch", "t1", "claude", "--worktree", f"path:{self.wt}",
                           env=dict(self.env, LAUNCH_EXIT="1"))
        self.assertEqual(code, wf.REFUSED)
        read_all()                                           # active, launch unknown
        self.person("t1")
        self.ok("switch", "t1", "claude", "--worktree", f"path:{self.wt}", "--force")
        read_all()                                           # forced, with history
        self.env["SHOW_FAIL"] = "1"
        self.ok("start", "t2", "codex", "do", "it")
        read_all()                                           # active, not bound (existing set)
        self.env.pop("SHOW_FAIL")
        self.ok("start", "42", "codex")
        url = "https://github.com/o/r/issues/42#issuecomment-9"
        self.ok("release", "42", "--worktree", f"path:{self.wts / 'issue-42'}", "--handoff", url,
                "--apply")
        read_all()                                           # a github handoff
        self.ok("release", "t1", "--worktree", f"path:{self.wt}", "--handoff", str(h), "--apply")
        self.ok("release", "t9", "--worktree", f"path:{self.wt}", "--apply")
        read_all()                                           # a legacy task entering released, no handoff
        self.assertGreaterEqual(len(seen), 8)


class PreviewEscapeTests(tf.FenceBase):
    """Finding 15: the printed command preview shows control characters escaped; the argument
    sent to orca is the real one."""

    def test_a_handoff_name_with_a_control_character_is_refused_not_previewed(self):
        """Round 2 (15a): a handoff path that is not printable cannot reach a preview or a
        printed command at all; release refuses it, whatever the character."""
        wt = self.root
        self.started()
        d = wt / "notes"
        d.mkdir()
        for name in ("H\x1b[31m\x07\rred.md", "a\nb.md"):
            h = d / name
            h.write_text(f"branch: main\nHEAD: {wf.git(wt, 'rev-parse', 'HEAD')[:9]}\n")
            out = self.refused("release", "t1", "--worktree", f"path:{wt}", "--handoff", str(h),
                               "--apply")
            for ch in ("\x1b", "\x07", "\r"):
                self.assertNotIn(ch, out, repr(ch))
        self.assertEqual(self.launches(), 1)


class StatusAndReleaseViewTests(tf.FenceBase):
    """Finding 16: status and release give the verdict switch would; a launch that never
    happened is not described as an interrupted one; a re-release that changes nothing but the
    clock is a no-op; the lease's branch follows the stamp."""

    def status(self, *extra, wt=None):
        code, out = self.cli("status", "t1", "--worktree", f"path:{wt or self.root}", "--json",
                             *extra)
        return code, json.loads(out)["handoff"]

    def test_status_from_another_worktree_does_not_match(self):
        # a GitHub handoff, so only the worktree identity can tell the checkouts apart
        tw.git(self.root, "remote", "add", "origin", "https://github.com/o/r.git")
        self.ok("start", "42", "codex")
        url = "https://github.com/o/r/issues/42#issuecomment-123"
        self.ok("release", "42", "--worktree", f"path:{self.root}", "--handoff", url, "--apply")
        other = self.tmp / "other"
        tw.git(self.root, "worktree", "add", "-q", "-f", str(other),
               wf.git(self.root, "branch", "--show-current"))
        code, out = self.cli("status", "42", "--worktree", f"path:{self.root}", "--json")
        self.assertEqual(json.loads(out)["handoff"]["matches"], "yes", out)
        code, out = self.cli("status", "42", "--worktree", f"path:{other}", "--json")
        h = json.loads(out)["handoff"]
        self.assertEqual((code, h["matches"]), (wf.CHANGES, "no"), out)
        self.assertIn("worktree", h["reason"])
        code, text = self.cli("status", "42", "--worktree", f"path:{other}")
        self.assertIn("matches the worktree: no", text)
        # and switch refuses the same state
        self.refused("switch", "42", "claude", "--worktree", f"path:{other}")

    def test_status_and_release_see_another_task_holding_the_checkout(self):
        self.started()
        self.handed_off_in(self.root, "t1")
        self.put("t2")
        code, h = self.status()
        self.assertEqual((code, h["matches"]), (wf.CHANGES, "no"), h)
        self.assertIn("t2", h["reason"])
        out = self.refused("release", "t1", "--worktree", f"path:{self.root}", "--apply")
        self.assertIn("held by task t2", out)

    def test_a_legacy_release_is_not_an_interrupted_launch(self):
        self.ok("release", "t9", "--worktree", f"path:{self.root}", "--apply")
        code, out = self.cli("status", "t9", "--worktree", f"path:{self.root}")
        self.assertIn("released", out)
        for text in (out, self.ok("sessions")):
            self.assertNotIn("stopped during the launch", text)
            self.assertNotIn("launch pending", text)
            self.assertIn("launch none", text)

    def test_an_interrupted_start_or_switch_still_says_so(self):
        for via in ("start", "switch"):
            with self.subTest(via=via):
                self.put("t1", launch="pending", via=via)
                self.assertIn("stopped during the launch", self.ok("sessions"))
                self.assertIn("stopped during the launch", self.ok("status", "t1"))
                self.assertIn("launch pending", self.ok("sessions"))
                self.path("t1").unlink()

    def test_a_re_release_a_second_later_changes_nothing(self):
        self.started()
        self.handed_off_in(self.root, "t1")
        h = self.root / "docs/agent/tasks/t1/HANDOFF.md"
        before = self.path("t1").read_bytes()
        with mock.patch.object(wf.time, "time", lambda: 4_000_000_000):
            for extra in ((), ("--apply",)):
                code, out = self.cli("release", "t1", "--worktree", f"path:{self.root}",
                                     "--handoff", str(h), *extra)
                self.assertEqual(code, wf.OK, out)
                self.assertIn("already released", out)
        self.assertEqual(self.path("t1").read_bytes(), before)

    def test_releasing_after_a_branch_change_updates_the_lease_branch(self):
        self.put("t1")
        self.assertEqual(self.record("t1")["current"]["branch"], "main")
        tw.git(self.root, "switch", "-q", "-c", "topic")
        h = self.root / "docs/agent/tasks/t1/HANDOFF.md"
        h.parent.mkdir(parents=True)
        h.write_text(f"branch: topic\nHEAD: {wf.git(self.root, 'rev-parse', 'HEAD')[:9]}\n")
        self.ok("release", "t1", "--worktree", f"path:{self.root}", "--handoff", str(h),
                "--apply")
        cur = self.record("t1")["current"]
        self.assertEqual((cur["stamp"]["branch"], cur["branch"]), ("topic", "topic"))


if __name__ == "__main__":
    unittest.main()
