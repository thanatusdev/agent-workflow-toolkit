"""Review round 1 of issue #59: regression tests, one class per finding group. Temp dirs, a fake
HOME and a fake orca only."""
from __future__ import annotations

import os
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


class GitProgramTests(tf.FenceBase):
    """Finding 1: ownership code never runs programs a checkout's own config names."""

    def setUp(self):
        super().setUp()
        self.marker = self.tmp / "ran"
        self.tool = self.tmp / "tool.sh"  # `tool.sh <ignored>`: marks, then behaves like cat
        self.tool.write_text(f'#!/bin/sh\ntouch "{self.marker}"\n[ "$1" = x ] && exit 1\ncat\n')
        self.tool.chmod(0o755)
        (self.root / "a.txt").write_text("one\n")
        (self.root / ".gitattributes").write_text("a.txt filter=mk\n")
        tw.git(self.root, "add", "-A")
        self.commit("a")

    def dirty(self):
        (self.root / "a.txt").write_text("two\n")

    def hook(self, kind, where="local", cfg=None):
        """Configure the program `kind` (fsmonitor or filter) in `where`."""
        cmd = str(self.tool)
        keys = {"fsmonitor": [("core.fsmonitor", cmd)],
                "filter": [("filter.mk.clean", cmd), ("filter.mk.smudge", cmd),
                           ("filter.mk.required", "true")],
                "process": [("filter.mk.process", f"{cmd} x")]}[kind]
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

    def test_status_release_and_switch_run_no_configured_program(self):
        for kind in ("fsmonitor", "filter", "process"):
            for where in ("local", "include", "worktree"):
                with self.subTest(kind=kind, where=where):
                    self.hook(kind, where)
                    self.dirty()
                    self.marker.unlink() if self.marker.exists() else None
                    code, out = self.cli("status", "t1", "--worktree", f"path:{self.root}",
                                         "--json")
                    self.assertFalse(self.marker.exists(), (kind, where, out))
                    code, out = self.cli("release", "t1", "--worktree", f"path:{self.root}",
                                         "--apply")
                    self.assertFalse(self.marker.exists(), (kind, where, out))
                    self.reset_config()

    def reset_config(self):
        for sec in ("core.fsmonitor", "filter.mk.clean", "filter.mk.smudge",
                    "filter.mk.required", "filter.mk.process", "include.path",
                    "extensions.worktreeConfig"):
            subprocess.run(["git", "-C", str(self.root), "config", "--unset-all", sec],
                           capture_output=True)
        wt = self.root / ".git" / "config.worktree"
        if wt.exists():
            wt.unlink()
        (self.root / "a.txt").write_text("one\n")
        self.marker.unlink() if self.marker.exists() else None

    def test_a_filter_in_global_config_is_the_users_own_and_still_runs(self):
        cfg = self.tmp / "globalcfg"
        subprocess.run(["git", "config", "--file", str(cfg), "filter.mk.clean", str(self.tool)],
                       check=True)
        self.dirty()
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(cfg)}):
            self.cli("status", "t1", "--worktree", f"path:{self.root}", "--json")
        self.assertTrue(self.marker.exists())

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

    def test_release_and_switch_agree_on_the_stamp_with_a_local_filter(self):
        # neutralised at release and at switch alike, so the stamp stays deterministic
        self.hook("filter", "local")
        self.started()
        self.dirty()
        self.handed_off("t1", text=f"main HEAD "
                        f"{wf.git(self.root, 'rev-parse', 'HEAD')[:9]} dirty\n")
        self.ok("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertFalse(self.marker.exists())


if __name__ == "__main__":
    unittest.main()
