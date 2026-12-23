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
               "html_url": "https://github.com/o/r/issues/42#issuecomment-123",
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

    # -- review round 1: refusals print no raw escapes, no exception escapes, a pull request
    # comment is refused, and the boundaries are pinned

    def released_at(self):
        return self.record("42")["current"]["released_at"]

    def at(self, delta):
        t = self.released_at() + delta
        return wf.dt.datetime.fromtimestamp(t, wf.dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def both_refuse(self, phrase=None):
        """switch refuses (2, nothing launched) and status reports not verified (1)."""
        out = self.refuses(phrase or "cannot verify")
        code, text = self.status("--check-github")
        self.assertEqual(code, wf.CHANGES, text)
        self.assertIn("not verified", text)
        self.assertFalse(json.loads(self.status("--check-github", "--json")[1])
                         ["handoff"]["github_verified"])
        return out

    # -- P0
    def test_refusals_print_no_raw_terminal_escapes(self):
        self.reply(body=self.body(branch="evil\x1b[31mRED\x1b[0m"))
        for out in (self.refuses("does not follow the handoff format"),
                    self.status("--check-github")[1]):
            self.assertNotIn("\x1b", out)
        # the local handoff's own refusal (release) escapes the same text
        self.started("t1")
        path = self.root / "docs/agent/tasks/t1/HANDOFF.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"Worktree / branch: x / evil\x1b[31mRED\nHEAD: {self.head()[:9]}\n")
        code, out = self.cli("release", "t1", "--worktree", f"path:{self.root}", "--handoff",
                             str(path), "--apply")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("does not follow the handoff format", out)
        self.assertNotIn("\x1b", out)

    # -- P1: exceptions from gh
    def test_a_gh_that_cannot_run_or_speaks_bytes_or_nests_deeply_is_refused(self):
        gh = self.bin / "gh"
        gh.write_text("#!/nonexistent/interpreter\n")
        gh.chmod(0o755)
        self.both_refuse("could not be run")
        gh.write_text('#!/bin/sh\nprintf \'\\377\\n\'\n')
        self.both_refuse("not UTF-8")
        gh.write_text(FAKE_GH)
        self.gh_reply.write_text("[" * 1500 + "]" * 1500)
        self.both_refuse("not a JSON object")

    def test_a_login_that_is_not_text_is_not_rendered(self):
        for login in ([[[1]]], {"a": 1}, 7, None):
            self.reply(author_association="NONE", user={"login": login})
            out = self.both_refuse("no write access")
            self.assertIn("(unknown, NONE)", out)
        self.reply(author_association="NONE", user={"login": "x" * 500})
        out = self.refuses("no write access")
        self.assertIn(f"({'x' * 40}, NONE)", out)
        self.assertNotIn("x" * 41, out)

    # -- P1: a pull request comment
    def test_a_pull_request_comment_is_refused(self):
        for url in ("https://github.com/o/r/pull/42#issuecomment-123",
                    "https://github.com/o/r/issues/42#issuecomment-124"):
            self.reply(html_url=url)
            self.both_refuse("not a comment on issue #42")
        for url in (None, 5):
            self.reply(html_url=url)
            self.both_refuse("no valid html_url")
        self.reply(html_url="https://github.com/O/R/issues/42#issuecomment-123")
        self.assertEqual(self.switch("--check-github", "--dry-run")[0], wf.OK)

    # -- P1: the prompt names exactly the verified comment
    def test_the_prompt_takes_over_from_exactly_the_recorded_comment(self):
        self.assertEqual(self.switch("--check-github")[0], wf.OK)
        prompt = self.last_prompt()
        self.assertIn(f"Take over from exactly that comment ({self.URL}), not from a later "
                      "## Handoff comment", prompt)
        self.assertGreater(prompt.index("Take over from exactly"), prompt.index("latest handoff"))

    # -- P2: values JSON allows but a handoff cannot hold
    def test_nan_and_a_lone_surrogate_are_refused(self):
        good = json.dumps({"id": 123, "issue_url": "https://api.github.com/repos/o/r/issues/42",
                           "html_url": self.URL, "author_association": "OWNER",
                           "updated_at": "2000-01-01T00:00:00Z", "body": self.body()})
        for name, text in (("NaN", good[:-1] + ', "x": NaN}'),
                           ("Infinity", good[:-1] + ', "x": [-Infinity]}'),
                           ("surrogate", good.replace("## Handoff", "## Handoff \\ud800", 1))):
            self.gh_reply.write_text(text)
            self.both_refuse()
        self.gh_reply.write_text(good)
        self.assertEqual(self.switch("--check-github", "--dry-run")[0], wf.OK)

    # -- P2: a dry run that checked nothing
    def test_a_dry_run_with_the_flag_on_a_missing_worktree_does_not_succeed(self):
        gone = self.tmp / "gone"
        argv = ("switch", "42", "claude", "--dry-run", "--worktree", f"path:{gone}")
        code, out = self.cli(*argv)  # without the flag: main's behaviour, unchanged
        self.assertEqual(code, wf.OK, out)
        self.assertIn("not checked", out)
        code, out = self.cli(*argv, "--check-github")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("cannot resolve the worktree", out)
        self.assertFalse(self.gh_log.exists())

    # -- P2: the status label after a read
    def test_status_does_not_say_not_read_after_a_read(self):
        self.reply(body=self.body(branch="develop"))
        code, out = self.status("--check-github")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertNotIn("not read", out)
        self.assertIn("not verified", out)
        self.assertIn("not read", self.status()[1])

    # -- gaps: the boundaries
    def test_the_release_second_is_the_edge_of_an_edit(self):
        self.reply(updated_at=self.at(0))
        self.assertEqual(self.switch("--check-github", "--dry-run")[0], wf.OK)
        self.reply(updated_at=self.at(1))
        self.refuses("edited")

    def test_an_id_that_is_true_is_refused_as_an_id(self):
        url = "https://github.com/o/r/issues/42#issuecomment-1"
        self.ok("release", "42", "--worktree", f"path:{self.root}", "--handoff", url, "--apply")
        self.reply(id=1, html_url=url)
        self.assertEqual(self.switch("--check-github", "--dry-run")[0], wf.OK)  # 1 == True
        self.reply(id=True, html_url=url)
        self.refuses("no valid id")

    def test_the_size_limit_counts_bytes(self):
        half = wf.HANDOFF_MAX // 2  # 2-byte characters: under the limit as text, over as bytes
        self.reply(body="## Handoff\n" + "\u00e9" * half)
        self.refuses("KiB")

    def test_the_read_does_not_hold_the_owner_lock(self):
        depth = []
        real_lock, real_read = wf._owner_lock, wf._read_github_handoff

        def lock(*a, **k):
            cm = real_lock(*a, **k)

            class Counted:
                def __enter__(self_):
                    depth.append(1)
                    return cm.__enter__()

                def __exit__(self_, *exc):
                    depth.pop()
                    return cm.__exit__(*exc)
            return Counted()
        seen = []

        def read(*a, **k):
            seen.append(len(depth))
            return real_read(*a, **k)
        with mock.patch.object(wf, "_owner_lock", lock), \
                mock.patch.object(wf, "_read_github_handoff", read):
            self.assertEqual(self.switch("--check-github")[0], wf.OK)
        self.assertEqual(seen, [0])
        self.assertTrue(depth == [])
