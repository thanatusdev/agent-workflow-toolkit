"""Review round 4 of issue #59: regression tests, one class per finding. Temp dirs, a fake HOME
and a fake orca only."""
from __future__ import annotations

import contextlib
import io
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


if __name__ == "__main__":
    unittest.main()
