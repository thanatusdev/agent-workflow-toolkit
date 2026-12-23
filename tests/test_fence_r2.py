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
    """RC4 (F3): a start binds to the checkout the name lookup gave only when git shows it is the
    one the start made; the lease records the branch and HEAD observed there."""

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

    def test_a_suffixed_branch_binds_as_observed_when_the_requested_one_existed(self):
        tw.git(self.root, "branch", "task/t1")
        self.other_orca(True)
        self.env.pop("SHOW_PATH", None)
        self.ok("start", "t1", "codex", "do", "it")
        cur = self.record("t1")["current"]
        self.assertEqual(cur["branch"], "task/t1-2")
        self.assertEqual(cur["key"], wf._checkout(self.wts / "t1").key)
        self.assertIsNone(cur["existing"])
        self.assertEqual(cur["base"], wf.git(self.wts / "t1", "rev-parse", "HEAD"))
        self.assertRegex(cur["base"], r"^[0-9a-f]{40}$")

    def test_a_suffixed_branch_does_not_bind_when_the_requested_one_did_not_exist(self):
        self.other_orca(True)
        out = self.ok("start", "t1", "codex", "do", "it")
        cur = self.record("t1")["current"]
        self.assertIsNone(cur["key"])
        self.assertIn("its branch is task/t1-2, not the requested task/t1", out)

    def test_the_exact_branch_binds_and_records_the_base(self):
        self.ok("start", "t1", "codex", "do", "it")
        cur = self.record("t1")["current"]
        self.assertEqual((cur["branch"], cur["key"]),
                         ("task/t1", wf._checkout(self.wts / "t1").key))
        self.assertEqual(cur["base"], wf.git(self.wts / "t1", "rev-parse", "HEAD"))


if __name__ == "__main__":
    unittest.main()
