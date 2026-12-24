"""`aw sessions` and `aw status` (issue #59): read-only views of the ownership records. Temp dirs,
a fake HOME and a fake orca only."""
from __future__ import annotations

import json
import os
import shutil
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402
from test_fence import FenceBase  # noqa: E402

wf = tw.wf
SECRET = "SECRET-WORD-123"


def tree(path: Path):
    """Every file and directory below path, with sizes and mtimes: the read-only check."""
    return sorted((str(p.relative_to(path)), p.stat().st_mtime_ns, p.stat().st_size)
                  for p in path.rglob("*")) if path.exists() else None


class SessionsTests(FenceBase):
    def test_nothing_recorded_creates_nothing(self):
        out = self.ok("sessions")
        self.assertIn("no sessions recorded", out)
        self.assertFalse(self.owners().exists())
        self.assertEqual(json.loads(self.ok("sessions", "--json")),
                         {"version": 1, "sessions": [], "unreadable": []})
        self.assertFalse(self.owners().exists())

    def test_active_and_released_text_and_json(self):
        self.started("t1")
        self.free("t1")
        self.started("t2", "claude")
        out = self.ok("sessions")
        lines = out.splitlines()
        self.assertEqual(len(lines), 2, out)
        self.assertRegex(lines[0], r"^t1 [0-9a-f]{8}: released codex default effort default, lease "
                                   r"[0-9a-f]{8} since \d{4}-\d\d-\d\dT\d\d:\d\dZ \(aw start\), "
                                   r"launch started, worktree .+, handoff none; stale: no$")
        self.assertIn("t2 ", lines[1])
        self.assertIn(": active claude ", lines[1])
        doc = json.loads(self.ok("sessions", "--json"))
        self.assertEqual([s["task"] for s in doc["sessions"]], ["t1", "t2"])
        keys = {"task", "scope", "repo", "status", "launch", "via", "role", "agent", "model",
                "effort", "lease", "acquired_at", "released_at", "worktree", "branch", "stamp",
                "handoff", "stale", "retries", "forced", "launching"}
        self.assertEqual(set(doc["sessions"][0]), keys)
        self.assertEqual(doc["sessions"][1]["status"], "active")
        self.assertEqual(doc["unreadable"], [])

    def test_history_lists_earlier_leases(self):
        self.started("t1")
        self.handed_off("t1")
        self.ok("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertNotIn("earlier", self.ok("sessions"))
        out = self.ok("sessions", "--history")
        self.assertIn("earlier: codex lease ", out)
        self.assertIn("ended released", out)
        hist = json.loads(self.ok("sessions", "--history", "--json"))["sessions"][0]["history"]
        self.assertEqual(hist[0]["ended"], "released")

    def test_only_this_repository_unless_all(self):
        self.started("t1")
        other = self.tmp / "other"
        other.mkdir()
        tw.git(other, "init", "-q", "-b", "main")
        tw.git(other, "-c", "user.email=t@e.invalid", "-c", "user.name=t", "commit", "-q",
               "--allow-empty", "-m", "i")
        os.chdir(other)
        self.assertIn("no sessions recorded for this repository", self.ok("sessions"))
        self.assertIn("t1 ", self.ok("sessions", "--all"))

    def test_outside_a_repository_needs_all(self):
        os.chdir(self.tmp)
        self.assertIn("--all", self.refused("sessions"))
        self.ok("sessions", "--all")

    def test_unreadable_record_is_listed_and_exits_1(self):
        self.started("t1")
        (self.owners() / "bad@12345678.json").write_text("{truncated")
        (self.owners() / "junk.json.tmp").write_text("{")
        (self.owners() / "dup@1.json").write_text('{"version": 1, "version": 1}')
        code, out = self.cli("sessions")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("t1 ", out)
        self.assertIn("bad@12345678.json: unreadable (", out)
        self.assertIn("dup@1.json: unreadable (", out)
        self.assertNotIn("junk", out)
        code, out = self.cli("sessions", "--json")
        self.assertEqual(code, wf.CHANGES)
        doc = json.loads(out)
        self.assertEqual(sorted(u["file"] for u in doc["unreadable"]),
                         ["bad@12345678.json", "dup@1.json"])
        self.assertEqual(len(doc["sessions"]), 1)

    def test_version_2_and_symlinked_records_are_unreadable(self):
        self.started("t1")
        good = self.path("t1")
        doc = json.loads(good.read_text())
        doc["version"] = 2
        (self.owners() / "v2@1.json").write_text(json.dumps(doc))
        (self.owners() / "link@1.json").symlink_to(good)
        out = json.loads(self.cli("sessions", "--json")[1])
        self.assertEqual(sorted(u["file"] for u in out["unreadable"]),
                         ["link@1.json", "v2@1.json"])

    def test_leftover_lock_and_tmp_change_nothing(self):
        self.started("t1")
        (self.owners() / ".t1.abc.tmp").write_text("x")
        out = self.ok("sessions")
        self.assertEqual(len(out.splitlines()), 1)

    def test_worktree_deleted_is_stale_but_switch_still_refused_until_release(self):
        wt = self.tmp / "gone"
        wt.mkdir()
        tw.git(self.root, "worktree", "add", "-q", "-b", "side", str(wt))
        self.put("t1", worktree=False)
        doc = self.record("t1")
        top, key = wf._checkout(wt)[:2]
        doc["current"]["worktree"], doc["current"]["key"] = top, key
        wf._write_owner(self.path("t1"), doc)
        shutil.rmtree(wt)
        out = self.ok("sessions")
        self.assertIn("stale: worktree missing", out)
        self.assertEqual(json.loads(self.ok("sessions", "--json"))["sessions"][0]["stale"],
                         ["worktree missing"])
        out = self.refused("switch", "t1", "claude", "--worktree", f"path:{self.root}")
        self.assertIn("active writer", out)

    def test_old_active_lease_is_labelled_idle(self):
        self.put("t1")
        doc = self.record("t1")
        doc["current"]["acquired_at"] = int(time.time()) - 3 * 86400
        wf._write_owner(self.path("t1"), doc)
        self.assertIn("stale: idle over 24h", self.ok("sessions"))

    def test_escapes_control_characters_in_text_and_json(self):
        self.put("t1")
        doc = self.record("t1")
        doc["current"]["worktree"] = "/x/\x1b[31mred\nforged: line"
        wf._write_owner(self.path("t1"), doc)
        out = self.ok("sessions")
        self.assertNotIn("\x1b", out)
        self.assertEqual(len(out.splitlines()), 1)
        self.assertIn("\\x1b[31mred\\x0aforged: line", out)
        raw = self.ok("sessions", "--json")
        self.assertNotIn("\x1b", raw)
        self.assertEqual(json.loads(raw)["sessions"][0]["worktree"],
                         "/x/\x1b[31mred\nforged: line")

    def test_read_only_even_with_a_stale_pending_record(self):
        self.put("t1", launch="pending")
        before = tree(self.owners())
        self.assertIn("launch pending", self.ok("sessions"))
        self.assertIn("launch outcome", self.ok("status", "t1"))
        self.assertEqual(tree(self.owners()), before)

    def test_privacy_no_request_words_or_env_values(self):
        self.env["ORCA_PAIRING_CODE"] = "PAIRSECRET"
        self.ok("start", "t1", "codex", SECRET, "--model", "gpt-6.3-astra")
        texts = [self.ok("sessions"), self.ok("sessions", "--json", "--history"),
                 self.ok("status", "t1"), self.ok("status", "t1", "--json")]
        for p in self.owners().iterdir():
            texts.append(p.read_text())
        for t in texts:
            self.assertNotIn(SECRET, t)
            self.assertNotIn("PAIRSECRET", t)


class StatusTests(FenceBase):
    def test_no_task_is_refused(self):
        out = self.refused("status")
        self.assertIn("no task: give an ID or run it on an issue/<n> or task/<id> branch", out)

    def test_task_comes_from_the_branch_by_the_hooks_rules(self):
        for branch, task in (("issue/59", "59"), ("task/fix-1", "fix-1"), ("task/7", "7")):
            tw.git(self.root, "checkout", "-q", "-B", branch)
            self.assertIn(f"task: {task}\n", self.ok("status"))
        for branch in ("issue/abc", "task/#42", "issue/0", "issue/05", "main"):
            tw.git(self.root, "checkout", "-q", "-B", branch)
            self.assertIn("no task", self.refused("status"))

    def test_an_explicit_id_wins_and_a_hash_is_an_issue(self):
        out = self.ok("status", "#12")
        self.assertIn("task: 12\n", out)
        self.assertIn("owner: none", out)

    def test_owner_none_creates_nothing(self):
        out = self.ok("status", "t1")
        self.assertIn("owner: none", out)
        self.assertIn("handoff: none; matches the worktree: unknown", out)
        self.assertFalse(self.owners().exists())
        self.ok("status", "t1", "--json")
        self.assertFalse(self.owners().exists())

    def test_no_record_and_a_valid_local_handoff_names_it(self):
        path = self.root / "docs/agent/tasks/t9/HANDOFF.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"branch: main\nHEAD: {wf.git(self.root, 'rev-parse', 'HEAD')[:9]}\n")
        out = self.ok("status", "t9")
        self.assertIn(f"handoff: local {os.path.realpath(path)} (sha256 ", out)
        self.assertIn("verified by content, no release record; matches the worktree: yes", out)
        self.assertNotIn("handoff: none", out)
        self.assertIn("owner: none", out)
        h = json.loads(self.ok("status", "t9", "--json"))["handoff"]
        self.assertEqual((h["kind"], h["matches"], h["release_record"]), ("local", "yes", False))
        self.assertEqual(h["ref"], os.path.realpath(path))
        self.assertTrue(h["checked"])
        self.assertFalse(self.owners().exists())

    def test_no_record_and_no_valid_handoff_stays_none(self):
        data = json.loads(self.ok("status", "t9", "--json"))["handoff"]
        self.assertEqual(data["kind"], None)
        self.assertNotIn("release_record", data)
        self.assertIn("handoff: none; matches the worktree: unknown", self.ok("status", "t9"))

    def test_active_owner_shows_the_lease_and_the_levels(self):
        self.started("t1")
        out = self.ok("status", "t1")
        self.assertIn("owner: active codex ", out)
        self.assertIn("session reference: not recorded", out)
        self.assertIn("worktree: ", out)
        self.assertIn("clean)", out)
        self.assertIn("supported", out)
        self.assertIn("advisory", out)
        self.assertIn("unavailable", out)
        self.assertIn("manual", out)
        self.assertIn("other agents: not visible to aw; orca agent list --worktree", out)
        self.assertIn("cache: unavailable here; aw prompt-cache --transcript PATH", out)
        self.assertIn("matches the worktree: unknown (the lease is still active", out)

    def test_released_handoff_matches_until_the_worktree_moves(self):
        self.started("t1")
        self.handed_off("t1")
        out = self.ok("status", "t1")
        self.assertIn("matches the worktree: yes", out)
        self.assertIn("owner: released ", out)
        self.commit("later")
        code, out = self.cli("status", "t1")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("matches the worktree: no (the worktree changed since task t1 was released at ", out)
        self.assertIn(": HEAD moved from ", out)
        doc = json.loads(self.cli("status", "t1", "--json")[1])
        self.assertEqual(doc["handoff"]["matches"], "no")

    def test_handoff_file_changed_or_deleted_does_not_match(self):
        self.started("t1")
        self.handed_off("t1")
        h = self.root / "docs" / "agent" / "tasks" / "t1" / "HANDOFF.md"
        h.write_text(h.read_text() + "edited\n")
        code, out = self.cli("status", "t1")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("no (the handoff ", out)
        self.assertIn("changed, is missing or is no longer a regular file", out)
        h.unlink()
        code, out = self.cli("status", "t1")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("is missing or is no longer a regular file", out)

    def test_uncommitted_edit_after_release_does_not_match(self):
        self.started("t1")
        self.handed_off("t1")
        (self.root / "new.txt").write_text("x")
        code, out = self.cli("status", "t1")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("uncommitted changes differ", out)

    def test_unreadable_record_exits_1(self):
        self.started("t1")
        self.path("t1").write_text("{")
        code, out = self.cli("status", "t1")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("owner: unreadable (", out)
        doc = json.loads(self.cli("status", "t1", "--json")[1])
        self.assertEqual(doc["owner"]["state"], "unreadable")

    def test_context_budget_and_json_keys(self):
        self.started("t1")
        self.ok("context", "--provider", "codex", "--tokens", "50000", "--session", "k1",
                "--apply")
        out = self.ok("status", "t1", "--session", "k1")
        self.assertRegex(out, r"context: tokens 50000, strategy \w+, compactions \d+, observed "
                              r"\d{4}-")
        self.assertIn("context: not recorded (pass --session K)", self.ok("status", "t1"))
        self.assertIn("no observation recorded for session nope",
                      self.ok("status", "t1", "--session", "nope"))
        self.assertRegex(out, r"budget: profile \w+, mode normal; this task: 1 launches")
        doc = json.loads(self.ok("status", "t1", "--session", "k1", "--json"))
        self.assertEqual(set(doc), {"version", "task", "worktree", "state", "owner", "handoff",
                                    "context", "budget", "cache", "other_agents"})
        self.assertEqual(doc["version"], 1)
        self.assertEqual(doc["budget"]["launches"], 1)
        self.assertEqual(doc["context"]["tokens"], 50000)
        self.assertEqual(doc["owner"]["state"], "active")

    def test_bad_session_key_and_bad_budget_file(self):
        self.assertIn("--session", self.refused("status", "t1", "--session", "a/b"))
        self.started("t1")
        bdir = self.tmp / "state" / "budget"
        (bdir / "usage.json").write_text("{nope")
        out = self.ok("status", "t1")
        self.assertIn("budget: unreadable (", out)

    def test_worktree_selector_and_escaping(self):
        self.started("t1")
        out = self.ok("status", "t1", "--worktree", f"path:{self.root}")
        self.assertIn("owner: active", out)
        self.put("t2")
        doc = self.record("t2")
        doc["current"]["worktree"] = "/x/\x1b[31mred\nforged: line"
        wf._write_owner(self.path("t2"), doc)
        out = self.ok("status", "t2")
        self.assertNotIn("\x1b", out)
        self.assertIn("\\x1b[31mred\\x0aforged: line", out)
        self.assertNotIn("\nforged: line", out)
        self.assertNotIn("\x1b", self.ok("status", "t2", "--json"))

    def test_read_only(self):
        self.started("t1")
        self.handed_off("t1")
        before = (tree(self.owners()), tree(self.tmp / "state"))
        index = (self.root / ".git" / "index").stat().st_mtime_ns
        self.ok("status", "t1")
        self.ok("sessions")
        self.assertEqual((tree(self.owners()), tree(self.tmp / "state")), before)
        self.assertEqual((self.root / ".git" / "index").stat().st_mtime_ns, index)
        self.assertFalse((self.root / ".git" / "index.lock").exists())


class FencingLabelTests(unittest.TestCase):
    def test_task_from_branch_rules_match_the_hook(self):
        f = wf._task_from_branch
        self.assertEqual((f("issue/59"), f("task/a.b-1"), f("task/42")), ("59", "a.b-1", "42"))
        for bad in (None, "", "issue/", "issue/0", "issue/012", "issue/12345678901", "task/-x",
                    "task/#42", "feature/x"):
            self.assertIsNone(f(bad), bad)


if __name__ == "__main__":
    unittest.main()
