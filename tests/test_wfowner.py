"""Tests for scripts/wfowner.py (pure ownership leases)."""
import copy
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import wfowner  # noqa: E402

H1, H2 = "a" * 40, "b" * 40


def new(lid="0123456789abcdef", **kw):
    args = dict(via="start", role="implementer", agent="claude", model=None, effort=None,
                selector="name:issue-59", worktree=None, key=None, branch="issue/59", base=None,
                now=1000)
    args.update(kw)
    return wfowner.lease(lid, **args)


def stamp(head=H1, branch="issue/59", dirty=False):
    return {"branch": branch, "head": head, "dirty": dirty,
            "fingerprint": "0" * 16 if dirty else None}


def handoff():
    return {"kind": "local", "ref": "/repo/HANDOFF.md", "sha256": "c" * 64, "checked": True, "at": 5}


class OwnerTests(unittest.TestCase):
    def doc(self):
        return wfowner.acquire(None, new(), "59", "issue-59@abcd1234", "/repo")

    def test_fresh_record_is_valid_and_active(self):
        d = self.doc()
        self.assertIs(wfowner.check(d), d)
        self.assertEqual((d["current"]["status"], d["retries"]), ("active", 0))

    def test_existing_worktrees_are_a_bounded_list_on_start_leases_only(self):
        d = self.doc()
        for ok in (None, [], ["1:2", "3:4"]):
            d["current"]["existing"] = ok
            wfowner.check(d)
        for bad in ("1:2", ["x"], ["1:2", "1:2"], [f"{i}:1" for i in range(wfowner.EXISTING_MAX + 1)]):
            d["current"]["existing"] = bad
            with self.assertRaises(wfowner.Invalid, msg=bad):
                wfowner.check(d)
        d["current"].update(existing=["1:2"], via="switch")
        with self.assertRaises(wfowner.Invalid):
            wfowner.check(d)

    def test_binding_clears_the_existing_list(self):
        d = wfowner.acquire(None, new(existing=["1:2"]), "59", "issue-59@abcd1234", "/repo")
        wfowner.check(d)
        d = wfowner.bind(d, "0123456789abcdef", "/wt", "5:6", "issue/59")
        self.assertIsNone(d["current"]["existing"])

    def test_second_acquire_conflicts_until_release(self):
        d = self.doc()
        with self.assertRaises(wfowner.Conflict):
            wfowner.acquire(d, new("1" * 16), "59", d["scope"], "/repo")
        d = wfowner.release(d, "0123456789abcdef", stamp(), handoff(), 2000)
        d2 = wfowner.acquire(d, new("1" * 16, via="switch"), "59", d["scope"], "/repo")
        wfowner.check(d2)
        self.assertEqual((d2["retries"], len(d2["history"]), d2["history"][0]["ended"]),
                         (1, 1, "released"))

    def test_release_is_idempotent_and_keeps_first_time(self):
        d = wfowner.release(self.doc(), "0123456789abcdef", stamp(), handoff(), 2000)
        d = wfowner.release(d, "0123456789abcdef", stamp(H2), handoff(), 3000)
        self.assertEqual((d["current"]["released_at"], d["current"]["stamp"]["head"]), (2000, H2))
        wfowner.check(d)

    def test_wrong_lease_conflicts(self):
        d = self.doc()
        for call in (lambda: wfowner.release(d, "f" * 16, stamp(), None, 1),
                     lambda: wfowner.mark(d, "f" * 16, "started"),
                     lambda: wfowner.bind(d, "f" * 16, "/w", "1:2", None),
                     lambda: wfowner.rollback(d, "f" * 16, None)):
            with self.assertRaises(wfowner.Conflict):
                call()

    def test_mark_bind_rollback(self):
        d = self.doc()
        d = wfowner.bind(wfowner.mark(d, "0123456789abcdef", "unknown"),
                         "0123456789abcdef", "/w", "1:2", "x")
        wfowner.check(d)
        self.assertEqual((d["current"]["launch"], d["current"]["worktree"],
                          d["current"]["branch"]), ("unknown", "/w", "issue/59"))
        self.assertIsNone(wfowner.rollback(d, "0123456789abcdef", None))

    def test_force_moves_active_to_history(self):
        d = self.doc()
        d = wfowner.force(d, new("2" * 16, via="switch"))
        wfowner.check(d)
        self.assertEqual((d["history"][0]["ended"], d["current"]["forced"]), ("forced", True))

    def test_history_is_capped(self):
        d = self.doc()
        for i in range(30):
            d = wfowner.release(d, d["current"]["lease"], stamp(), None, 2000)
            d = wfowner.acquire(d, new(f"{i:016x}"), "59", d["scope"], None)
        self.assertEqual(len(d["history"]), wfowner.HISTORY_MAX)
        wfowner.check(d)

    def test_check_rejects_bad_records(self):
        base = wfowner.release(self.doc(), "0123456789abcdef", stamp(dirty=True), handoff(), 2000)
        wfowner.check(base)
        bad = []
        for mutate in (lambda d: d.update(version=2), lambda d: d.update(extra=1),
                       lambda d: d.update(version=True),
                       lambda d: d["current"].update(lease="xyz"),
                       lambda d: d["current"].update(stamp=None),
                       lambda d: d["current"]["stamp"].update(fingerprint=None),
                       lambda d: d["current"]["stamp"].update(head="abc"),
                       lambda d: d["current"].update(session="x"),
                       lambda d: d["current"].update(selector="a\nb"),
                       lambda d: d["current"].update(key="x:y"),
                       lambda d: d["current"]["handoff"].update(sha256="zz"),
                       lambda d: d.update(history=[{}]),
                       lambda d: d["current"].update(launch="maybe")):
            d = copy.deepcopy(base)
            mutate(d)
            bad.append(d)
        for d in bad:
            with self.assertRaises(wfowner.Invalid, msg=str(d)):
                wfowner.check(d)

    def test_edge_values_validate(self):
        d = wfowner.acquire(None, new(branch=None, model=None, selector="path:/tmp/a\u00e9 b",
                                      worktree="/tmp/line\nbreak\u00e9", key="1:2",
                                      base="d" * 64), "59", "s", None)
        wfowner.check(d)
        d = wfowner.release(d, d["current"]["lease"], stamp(head="e" * 64, branch=None), None, 2000)
        wfowner.check(d)

    def test_stale_labels(self):
        cur = self.doc()["current"]
        self.assertEqual(wfowner.stale(cur, 1100, True), [])
        self.assertEqual(wfowner.stale(cur, 1100, False), ["worktree missing"])
        self.assertEqual(wfowner.stale(cur, 1000 + 25 * 3600, True), ["idle over 24h"])
        self.assertEqual(wfowner.stale(dict(cur, status="released"), 10**9, False), [])

    def test_stamp_diff(self):
        self.assertIsNone(wfowner.stamp_diff(stamp(), stamp()))
        self.assertIn("HEAD moved", wfowner.stamp_diff(stamp(), stamp(H2)))
        self.assertIn("branch changed", wfowner.stamp_diff(stamp(), stamp(branch="x")))
        self.assertIn("uncommitted", wfowner.stamp_diff(stamp(), stamp(dirty=True)))

    def test_names_state(self):
        ok = wfowner.names_state(f"on issue/59 at {H1[:9]}, dirty", "issue/59", [H1], True)
        self.assertEqual(ok, [])
        self.assertEqual(len(wfowner.names_state("nothing", "issue/59", [H1], True)), 3)
        self.assertEqual(wfowner.names_state(f"{H1[:6]}", None, [H1], False), [f"HEAD {H1[:9]}"])
        self.assertEqual(wfowner.names_state(f"x{H1[:9]}", None, [H1], False), [f"HEAD {H1[:9]}"])
        self.assertEqual(wfowner.names_state(H2[:9], None, [H1, H2], False), [])

    # review 1, finding 9: explicit fields decide, as the task-handoff template writes them
    def test_an_explicit_head_field_that_contradicts_fails_even_if_base_matches(self):
        text = f"Worktree / branch: wt / main\nBase: {H1[:9]}  HEAD: 0000000\ndirty\n"
        self.assertEqual(wfowner.names_state(text, "main", [H1], True), [f"HEAD {H1[:9]}"])

    def test_the_template_head_line_is_accepted(self):
        text = f"Worktree / branch: wt / main\nBase: {H2[:9]}  HEAD: {H1[:9]} dirty: a.py\n"
        self.assertEqual(wfowner.names_state(text, "main", [H1], True), [])

    def test_a_branch_must_match_as_a_whole_name(self):
        self.assertEqual(wfowner.names_state(f"Branch: mainline\n{H1[:9]}\ndirty", "main",
                                             [H1], True), ["branch main"])
        self.assertEqual(wfowner.names_state(f"on mainline at {H1[:9]}, dirty", "main", [H1],
                                             True), ["branch main"])
        self.assertEqual(wfowner.names_state(f"on main at {H1[:9]}, dirty", "main", [H1], True),
                         [])
        self.assertEqual(wfowner.names_state(f"Worktree / branch: wt / issue/59\n{H1[:9]} "
                                             "dirty", "issue/59", [H1], True), [])

    def test_a_negated_or_optional_dirty_does_not_declare_dirty(self):
        for said in ("clean, not dirty", "not dirty", "no dirty files", "non-dirty",
                     "HEAD: {h} (or dirty)", "either clean or dirty"):
            text = f"main {H1[:9]} " + said.replace("{h}", H1[:9])
            self.assertEqual(len(wfowner.names_state(text, "main", [H1], True)), 1, said)

    def test_a_head_field_that_says_clean_or_dirty_against_the_state_fails(self):
        self.assertEqual(len(wfowner.names_state(f"main\nHEAD: {H1[:9]} clean, dirty", "main",
                                                 [H1], True)), 1)
        self.assertEqual(len(wfowner.names_state(f"main\nHEAD: dirty: a.py {H1[:9]}", "main",
                                                 [H1], False)), 1)
        self.assertEqual(wfowner.names_state(f"main\nHEAD: {H1[:9]}", "main", [H1], False), [])


if __name__ == "__main__":
    unittest.main()
