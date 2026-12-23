"""`aw switch` / `aw status --check-github` (issue #83): a GitHub handoff comment is read through
gh and checked like a HANDOFF.md. Temp dirs, a fake HOME, a fake orca and a fake gh only: the real
gh is never run."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_fence as tf  # noqa: E402
import test_workflow as tw  # noqa: E402

wf = tw.wf

FAKE_GH = ('#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$GH_LOG"\n'
           '[ -n "$GH_STDERR" ] && echo "$GH_STDERR" >&2\n'
           '/bin/cat "$GH_REPLY"\nexit "${GH_EXIT:-0}"\n')


class GitHubHandoffReadTests(tf.FenceBase):
    URL = "https://github.com/o/r/issues/42#issuecomment-123"

    def setUp(self):
        super().setUp()
        tw.git(self.root, "remote", "add", "origin", "https://github.com/o/r.git")
        self.ok("start", "42", "codex")
        self.ok("release", "42", "--worktree", f"path:{self.root}", "--handoff", self.URL,
                "--apply")
        gh = self.bin / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(0o755)
        self.gh_log, self.gh_reply = self.tmp / "gh.log", self.tmp / "gh-reply.json"
        self.env.update(GH_LOG=str(self.gh_log), GH_REPLY=str(self.gh_reply))
        self.reply()
        self.before = self.launches()

    def head(self):
        return wf.git(self.root, "rev-parse", "HEAD")

    def body(self, head=None, branch="main", extra=""):
        return (f"## Handoff\n\n- Worktree / branch: x / {branch}\n"
                f"- HEAD: {(head or self.head())[:9]}\n{extra}")

    def reply(self, **over):
        doc = {"id": 123, "issue_url": "https://api.github.com/repos/o/r/issues/42",
               "author_association": "OWNER", "user": {"login": "me"},
               "created_at": "2000-01-01T00:00:00Z", "updated_at": "2000-01-01T00:00:00Z",
               "body": self.body()}
        doc.update(over)
        self.gh_reply.write_text(json.dumps(doc))

    def switch(self, *extra):
        return self.cli("switch", "42", "claude", "--worktree", f"path:{self.root}", *extra)

    def status(self, *extra):
        return self.cli("status", "42", "--worktree", f"path:{self.root}", *extra)

    def refuses(self, phrase, *extra):
        code, out = self.switch("--check-github", *extra)
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn(phrase, out)
        self.assertEqual(self.launches(), self.before)
        return out

    def test_a_matching_comment_is_read_and_verified(self):
        code, out = self.switch("--check-github")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("read on GitHub", out)
        self.assertIn("verified by reading the comment on GitHub", out)
        prompt = self.last_prompt()
        self.assertIn("aw read the handoff", prompt)
        self.assertIn("don't redo work", prompt)
        log = self.gh_log.read_text()
        self.assertIn("api --hostname github.com", log)
        self.assertIn("repos/o/r/issues/comments/123", log)

    def test_the_flag_parses_after_the_agent_and_before_it(self):
        for argv in (("switch", "42", "--check-github", "claude"),
                     ("switch", "42", "claude", "--check-github")):
            code, out = self.cli(*argv, "--dry-run", "--worktree", f"path:{self.root}")
            self.assertEqual(code, wf.OK, out)
            self.assertIn("verified by reading", out)

    def test_without_the_flag_gh_is_never_run(self):
        code, out = self.status()
        self.assertEqual(code, wf.OK, out)
        self.assertIn("GitHub comment not read", out)
        self.assertIn("attested", self.switch("--dry-run")[1])
        self.assertEqual(self.switch()[0], wf.OK)
        self.assertFalse(self.gh_log.exists())

    def test_a_local_handoff_never_runs_gh_even_with_the_flag(self):
        self.started("t1")
        self.handed_off("t1")
        self.assertEqual(self.cli("status", "t1", "--worktree", f"path:{self.root}",
                                  "--check-github")[0], wf.OK)
        self.assertEqual(self.cli("switch", "t1", "claude", "--worktree", f"path:{self.root}",
                                  "--check-github")[0], wf.OK)
        self.assertFalse(self.gh_log.exists())

    def test_a_body_that_does_not_match_the_worktree_is_refused(self):
        bad = {"another sha": self.body(head="1" * 40),
               "another branch": self.body(branch="develop"),
               "two HEAD lines": self.body(extra=f"- HEAD: {self.head()[:9]}\n"),
               "uncommitted changes unstated": self.body()}
        for name, body in bad.items():
            self.reply(body=body)
            if name == "uncommitted changes unstated":
                (self.root / "new.txt").write_text("x\n")
                self.ok("release", "42", "--worktree", f"path:{self.root}", "--handoff", self.URL,
                        "--apply")
            self.refuses("does not follow the handoff format")
        # an ancestor commit does not count: the ancestor rule is for files committed in the repo
        (self.root / "new.txt").unlink()
        parent = self.head()
        self.commit("next")
        self.ok("release", "42", "--worktree", f"path:{self.root}", "--handoff", self.URL,
                "--apply")
        self.reply(body=self.body(head=parent))
        self.refuses("does not follow the handoff format")

    def test_a_comment_on_another_issue_repository_or_id_is_refused(self):
        for over in ({"issue_url": "https://api.github.com/repos/o/r/issues/43"},
                     {"issue_url": "https://api.github.com/repos/x/y/issues/42"},
                     {"id": 124}):
            self.reply(**over)
            self.refuses("cannot verify the handoff comment")

    def test_only_writers_may_author_it(self):
        for assoc in ("CONTRIBUTOR", "NONE", "FIRST_TIME_CONTRIBUTOR", None, 5):
            self.reply(author_association=assoc)
            self.refuses("cannot verify the handoff comment")
        self.reply(author_association="CONTRIBUTOR")
        self.refuses("no write access")
        for assoc in ("COLLABORATOR", "MEMBER", "OWNER"):
            self.reply(author_association=assoc)
            self.assertEqual(self.switch("--check-github", "--dry-run")[0], wf.OK)

    def test_a_comment_edited_after_the_release_is_refused(self):
        self.reply(updated_at="2999-01-01T00:00:00Z")
        self.refuses("edited")
        self.reply(updated_at="yesterday")
        self.refuses("cannot verify")

    def test_a_comment_without_the_handoff_heading_is_refused(self):
        self.reply(body="## Plan\n\n" + self.body().split("\n", 2)[2])
        self.refuses("## Handoff heading")
        self.reply(body="\ufeff \n## Handoff\n" + self.body().split("\n", 1)[1])
        self.assertEqual(self.switch("--check-github", "--dry-run")[0], wf.OK)

    def test_every_gh_failure_is_a_refusal(self):
        self.env["GH_EXIT"], self.env["GH_STDERR"] = "1", "gh: Not Found (HTTP 404)"
        self.refuses("Not Found (HTTP 404)")
        del self.env["GH_EXIT"], self.env["GH_STDERR"]
        (self.bin / "gh").unlink()
        self.refuses("--check-github needs it")
        (self.bin / "gh").write_text(FAKE_GH)
        (self.bin / "gh").chmod(0o755)
        real = subprocess.run

        def stalled(cmd, *a, **k):
            if os.path.basename(cmd[0]) == "gh":
                raise subprocess.TimeoutExpired("gh", 30)
            return real(cmd, *a, **k)
        with mock.patch.object(wf.subprocess, "run", side_effect=stalled):
            self.refuses("did not answer within 30s")
        self.gh_reply.write_text("not json")
        self.refuses("not a JSON object")
        self.gh_reply.write_text("[]")
        self.refuses("not a JSON object")
        for over in ({"id": "123"}, {"id": True}, {"body": None}):
            self.reply(**over)
            self.refuses("cannot verify the handoff comment")

    def test_a_large_body_or_reply_is_refused(self):
        self.reply(body="## Handoff\n" + "x" * wf.HANDOFF_MAX)
        self.refuses("KiB")
        self.reply()
        with mock.patch.object(wf, "GITHUB_REPLY_MAX", 10):
            self.refuses("too large")

    def test_status_reports_the_verdict(self):
        code, out = self.status("--check-github")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("GitHub comment read and matches", out)
        self.assertTrue(json.loads(self.status("--check-github", "--json")[1])
                        ["handoff"]["github_verified"])
        self.assertFalse(json.loads(self.status("--json")[1])["handoff"]["github_verified"])
        self.reply(body=self.body(head="1" * 40))
        code, out = self.status("--check-github")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("matches the worktree: no", out)
        self.assertIn("GitHub comment not verified", out)
        code, out = self.status("--check-github", "--json")
        self.assertEqual(code, wf.CHANGES)
        self.assertFalse(json.loads(out)["handoff"]["github_verified"])
        self.env["GH_EXIT"] = "1"
        code, out = self.status("--check-github")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("not verified", out)

    def test_a_dry_run_reads_the_comment_and_launches_nothing(self):
        self.reply(body=self.body(head="1" * 40))
        self.refuses("does not follow the handoff format", "--dry-run")
        self.reply()
        code, out = self.switch("--check-github", "--dry-run")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("verified by reading", out)
        self.assertEqual(self.launches(), self.before)

    def test_the_comment_is_read_once_and_never_under_the_lock(self):
        real = wf._read_github_handoff
        with mock.patch.object(wf, "_read_github_handoff", side_effect=real) as read:
            self.assertEqual(self.switch("--check-github")[0], wf.OK)
        self.assertEqual(read.call_count, 1)
