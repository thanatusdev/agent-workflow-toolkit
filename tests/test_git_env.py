"""Issue #84: every git call aw makes ignores programs a repo's config names. Temp dirs and a fake
HOME only."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402

wf = tw.wf
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "hooks"))
import context_guard  # noqa: E402


def plain(cwd, *argv):
    """Plain git for fixtures (the production helper is the thing under test)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}  # never the caller's repo
    return subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@e.invalid",
                           *argv], check=True, capture_output=True, text=True, env=env).stdout.strip()


EXPECTED = {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "", "GIT_TERMINAL_PROMPT": "0",
            "GIT_OPTIONAL_LOCKS": "0", "GIT_CONFIG_COUNT": "3",
            "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "false",
            "GIT_CONFIG_KEY_1": "core.hooksPath", "GIT_CONFIG_VALUE_1": os.devnull,
            "GIT_CONFIG_KEY_2": "submodule.recurse", "GIT_CONFIG_VALUE_2": "false"}


def expect_env(test, env):
    """The GIT_* keys are exactly aw's own, with its values. Only names are ever reported: the
    environment may hold secrets."""
    got = {k: v for k, v in env.items() if k.startswith("GIT_")}
    test.assertEqual(sorted(set(got) ^ set(EXPECTED)), [], "unexpected or missing GIT_* names")
    test.assertEqual(sorted(k for k in EXPECTED if got[k] != EXPECTED[k]), [],
                     "GIT_* variables with an unexpected value")


class GitEnvTests(tw.Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.dict(os.environ, {"HOME": str(self.home), "XDG_CONFIG_HOME": str(self.tmp / "x")})
        p.start()
        self.addCleanup(p.stop)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        plain(self.repo, "init", "-q", "-b", "main")
        plain(self.repo, "commit", "-q", "--allow-empty", "-m", "a")
        self.marker = self.tmp / "ran"
        self.tool = self.tmp / "tool.sh"
        self.tool.write_text(f'#!/bin/sh\ntouch "{self.marker}"\nexec git-upload-pack "$@"\n')
        self.tool.chmod(0o755)

    def test_every_runner_uses_the_neutral_env(self):
        seen = []
        real = subprocess.run

        def spy(argv, *a, **kw):
            seen.append(kw["env"])
            return real(argv, *a, **kw)
        poison = {"GIT_DIR": "/nonexistent", "GIT_WORK_TREE": "/x", "GIT_CONFIG_COUNT": "1",
                  "GIT_CONFIG_KEY_0": "core.fsmonitor", "GIT_CONFIG_VALUE_0": "true"}
        with mock.patch.object(subprocess, "run", spy), mock.patch.dict(os.environ, poison):
            wf.git(self.repo, "rev-parse", "HEAD")
            wf.git_toplevel(self.repo)
            wf._git_signal(self.repo, "rev-parse", "HEAD")
            wf._git_common_dir(self.repo)
            wf._repo_checkout(self.repo)
            wf._commit_in("HEAD", self.repo)
            context_guard.git_out(str(self.repo), "rev-parse", "HEAD")
        self.assertEqual(len(seen), 7)
        for env in seen:
            expect_env(self, env)

    def test_no_git_call_site_skips_the_env(self):
        for path in [*(ROOT / "scripts").glob("*.py"), *(ROOT / "scripts").glob("*/*.py"),
                     *(ROOT / "hooks").glob("*.py")]:
            text = path.read_text()
            for m in re.finditer(r'\["git", "-C"', text):
                call = text[m.start():m.start() + 400].split("\n\n")[0]
                call = call[:call.find("except")] if "except" in call else call
                self.assertRegex(call, r"env=(_local_git_env\(\)|git_env\(\)|env\))",
                                 f"{path.name}: {call[:120]}")

    def test_a_second_repository_named_by_git_dir_is_left_alone(self):
        other = self.tmp / "other"
        other.mkdir()
        plain(other, "init", "-q", "-b", "main")
        plain(other, "commit", "-q", "--allow-empty", "-m", "a")
        (other / "staged").write_text("s\n")
        plain(other, "add", "staged")
        snap = lambda: (plain(other, "rev-parse", "HEAD"), plain(other, "ls-files", "--stage"),
                        (other / ".git" / "config").read_bytes())
        before = snap()
        with mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}):
            self.assertEqual(wf.git_toplevel(self.repo), str(self.repo))
            self.assertEqual(plain(self.repo, "rev-parse", "--show-toplevel"), str(self.repo))
            plain(self.repo, "commit", "-q", "--allow-empty", "-m", "b")
            plain(self.repo, "config", "x.y", "z")
        self.assertEqual(snap(), before)

    def test_fsmonitor_program_does_not_run_in_check_project(self):
        (self.repo / "AGENTS.override.md").write_text("x\n")
        plain(self.repo, "config", "core.fsmonitor", str(self.tool))
        out = wf.git(self.repo, "ls-files", "--cached", "--others", "--exclude-standard")
        self.assertEqual(out, "AGENTS.override.md")
        self.assertFalse(self.marker.exists())

    def test_partial_clone_does_not_lazy_fetch_a_missing_commit(self):
        src = self.tmp / "src"
        src.mkdir()
        plain(src, "init", "-q", "-b", "main")
        plain(src, "commit", "-q", "--allow-empty", "-m", "a")
        clone = self.tmp / "clone"
        plain(self.tmp, "clone", "-q", "--filter=blob:none", f"file://{src}", str(clone))
        plain(src, "commit", "-q", "--allow-empty", "-m", "b")
        missing = plain(src, "rev-parse", "HEAD")
        plain(clone, "config", "remote.origin.uploadpack", str(self.tool))
        self.assertIsNone(wf.git(clone, "rev-parse", "--verify", f"{missing}^{{commit}}"))
        self.assertFalse(wf._commit_in(missing, clone))
        self.assertFalse(self.marker.exists())

    def test_hooks_and_filters_do_not_run_or_refuse_outside_ownership(self):
        plain(self.repo, "config", "core.fsmonitor", str(self.tool))
        plain(self.repo, "config", "filter.x.clean", str(self.tool))
        plain(self.repo, "config", "diff.external", str(self.tool))
        (self.repo / ".gitattributes").write_text("*.txt filter=x\n")
        (self.repo / "a.txt").write_text("a\n")
        self.assertEqual(wf.git(self.repo, "ls-files", "--others"), ".gitattributes\na.txt")
        self.assertEqual(wf.git_toplevel(self.repo), str(self.repo))
        self.assertFalse(self.marker.exists())


if __name__ == "__main__":
    unittest.main()
