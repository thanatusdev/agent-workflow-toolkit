"""Review round 2 of issue #59: regression tests, one class per root cause. Temp dirs, a fake
HOME and a fake orca only."""
from __future__ import annotations

import json
import os
import sys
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


class CanonicalCheckoutTests(tf.FenceBase):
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

    def files(self):
        return sorted(p.name for p in self.owners().iterdir() if p.suffix == ".json") \
            if self.owners().exists() else []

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


if __name__ == "__main__":
    unittest.main()
