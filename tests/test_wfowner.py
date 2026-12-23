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

    def test_took_over_is_fixed_for_the_life_of_the_lease(self):
        ho = handoff()
        t = wfowner.handoff_identity(ho)
        self.assertEqual(t, {"kind": "local", "id": "c" * 64})
        d = wfowner.acquire(None, new(via="switch", handoff=ho, took_over=t), "59",
                            "issue-59@abcd1234", "/repo")
        wfowner.check(d)
        d = wfowner.mark(d, "0123456789abcdef", "started")
        d = wfowner.release(d, "0123456789abcdef", stamp(), None, 2000)
        d = wfowner.release(d, "0123456789abcdef", stamp(), handoff(), 3000)
        d = wfowner.bind(d, "0123456789abcdef", "/wt", "5:6", "issue/59")
        self.assertEqual(wfowner.check(d)["current"]["took_over"], t)

    def test_a_github_identity_is_the_comment_number_alone(self):
        for ref in ("https://github.com/o/r/issues/42#issuecomment-123",
                    "https://github.com/O/R/issues/7#issuecomment-0123"):
            h = {"kind": "github", "ref": ref, "sha256": None, "checked": False, "at": 1}
            self.assertEqual(wfowner.handoff_identity(h), {"kind": "github", "id": "123"})
        h["ref"] = "https://github.com/o/r/issues/42#issuecomment-0"
        self.assertEqual(wfowner.handoff_identity(h)["id"], "0")
        d = wfowner.acquire(None, new(via="switch", took_over=wfowner.handoff_identity(h)), "59",
                            "issue-59@abcd1234", "/repo")
        wfowner.check(d)  # what the tool writes it can read back

    def test_took_over_is_valid_only_on_a_switch_lease_with_a_well_formed_identity(self):
        good = {"kind": "local", "id": "c" * 64}
        for bad, via in ((good, "start"), ("x", "switch"), ({"kind": "local"}, "switch"),
                         ({"kind": "other", "id": "1"}, "switch"),
                         ({"kind": "local", "id": "C" * 64}, "switch"),
                         ({"kind": "local", "id": "1"}, "switch"),
                         ({"kind": "github", "id": "0123"}, "switch"),
                         ({"kind": "github", "id": "1" * 21}, "switch"),
                         ({"kind": "github", "id": 5}, "switch"),
                         ({"kind": "github", "id": "1", "x": 1}, "switch")):
            d = wfowner.acquire(None, new(via=via), "59", "issue-59@abcd1234", "/repo")
            d["current"]["took_over"] = bad
            with self.assertRaises(wfowner.Invalid, msg=(bad, via)):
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

    def test_release_again_records_the_time_of_the_last_release(self):
        d = wfowner.release(self.doc(), "0123456789abcdef", stamp(), handoff(), 2000)
        d = wfowner.release(d, "0123456789abcdef", stamp(H2), handoff(), 3000)
        self.assertEqual((d["current"]["released_at"], d["current"]["stamp"]["head"]), (3000, H2))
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
                          d["current"]["branch"]), ("unknown", "/w", "x"))  # the observed one
        self.assertIsNone(wfowner.rollback(d, "0123456789abcdef", None))

    def test_bind_records_the_observed_branch_and_base(self):
        d = self.doc()
        self.assertIsNone(d["current"]["base"])
        bound = wfowner.bind(d, "0123456789abcdef", "/w", "1:2", "issue/59-2", H2)
        wfowner.check(bound)
        self.assertEqual((bound["current"]["branch"], bound["current"]["base"]),
                         ("issue/59-2", H2))
        kept = wfowner.bind(bound, "0123456789abcdef", "/w", "1:2", None)  # no base given: kept
        self.assertEqual((kept["current"]["branch"], kept["current"]["base"]), (None, H2))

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

    TEMPLATE = (Path(__file__).resolve().parent.parent / "templates/HANDOFF.md").read_text()

    def filled_template(self, head_value, branch="main"):
        text = self.TEMPLATE.replace("{{BASE}}", H2[:9]).replace("{{BRANCH}}", branch)
        text = text.replace("TODO(agent-workflow) / " + branch, "wt / " + branch)
        return text.replace('TODO(agent-workflow): commit SHA, then " dirty: <files not '
                            'committed>" if any', head_value)

    def test_names_state(self):
        text = f"branch: issue/59\nHEAD: {H1[:9]} dirty: a.py\n"
        self.assertEqual(wfowner.names_state(text, "issue/59", [H1], True), [])
        self.assertEqual(wfowner.names_state("nothing", "issue/59", [H1], True),
                         ["no HEAD field", "no branch field"])
        self.assertEqual(wfowner.names_state(f"HEAD: {H1[:6]}", None, [H1], False),
                         ["the HEAD field does not start with a commit SHA"])
        self.assertEqual(wfowner.names_state(f"HEAD: x{H1[:9]}", None, [H1], False),
                         ["the HEAD field does not start with a commit SHA"])
        self.assertEqual(wfowner.names_state(f"HEAD: {H2[:9]}", None, [H1, H2], False), [])
        self.assertEqual(wfowner.names_state(f"HEAD: {H1[:9]}", None, [H1], False), [])

    # review 2, finding 7: the HEAD field decides, as taught, and only the field
    def test_a_head_field_that_does_not_name_a_commit_fails_whatever_else_the_text_has(self):
        for value in ("0000000", "unknown", "dirty: a.py", "TODO(agent-workflow)", "`0000000`",
                      "**0000000**", ""):
            for label in ("HEAD:", "**HEAD:**", "`HEAD:`", "__HEAD__:", "head:"):
                with self.subTest(label=label, value=value):
                    text = (f"Branch: main\nBase: {H1[:9]}\n{label} {value}\nDirty: false\n"
                            f"Dirty: no\n{H1[:9]} dirty: a.py\n")
                    self.assertTrue(wfowner.names_state(text, "main", [H1], True))
                    self.assertTrue(wfowner.names_state(text, "main", [H1], False))

    def test_the_label_may_be_emphasised_and_a_list_item_but_must_start_the_line(self):
        for line in (f"HEAD: {H1[:9]}", f"**HEAD:** {H1[:9]}", f"**HEAD**: {H1[:9]}",
                     f"`HEAD:` `{H1[:9]}`", f"_HEAD_: {H1[:9]}", f"- head: {H1[:9]}",
                     f"* **HEAD:** **{H1[:9]}**", f"HEAD: {H1[:9]}  "):
            with self.subTest(line=line):
                self.assertEqual(wfowner.names_state(f"branch: main\n{line}\n", "main", [H1],
                                                     False), [])
        for line in (f"Base: {H2[:9]}  HEAD: {H1[:9]}", f"HEAD: {H1[:9]} HEAD: {H2[:9]}",
                     f"HEAD: {H1[:9]} (clean)", f"HEAD: ({H1[:9]})", f"HEAD: {H1[:9]}, {H2[:9]}",
                     f"**HEAD:** {H1[:9]}**", f"HEAD:{H1[:9]}", f"HEAD:"):
            with self.subTest(line=line):
                self.assertTrue(wfowner.names_state(f"branch: main\n{line}\n", "main", [H1],
                                                    False))

    def test_exactly_one_head_field_and_one_branch_field(self):
        two = f"branch: main\nHEAD: {H1[:9]}\n- **HEAD:** {H1[:9]}\n"
        self.assertEqual(wfowner.names_state(two, "main", [H1], False), ["2 HEAD fields"])
        two = f"branch: main\nWorktree / branch: wt / main\nHEAD: {H1[:9]}\n"
        self.assertEqual(wfowner.names_state(two, "main", [H1], False), ["2 branch fields"])
        conflicting = f"branch: main\nHEAD: {H1[:9]}\nHEAD: {H2[:9]}\n"
        self.assertEqual(wfowner.names_state(conflicting, "main", [H1], False), ["2 HEAD fields"])
        # a line that does not start with a label is not a field
        for other in ("Note HEAD: 0000000", f"FETCH_HEAD: {H2[:9]}", "| `git show HEAD:a.txt` | pass |",
                      "git show HEAD:a.txt", "> HEAD: 0000000", "Tested on branch: other"):
            with self.subTest(other=other):
                self.assertEqual(wfowner.names_state(f"{other}\nbranch: main\nHEAD: {H1[:9]}\n",
                                                     "main", [H1], False), [])

    def test_a_head_field_naming_another_commit_fails_even_if_base_matches(self):
        text = f"Worktree / branch: wt / main\nBase: {H1[:9]}\nHEAD: 0000000 dirty: a\n"
        self.assertEqual(wfowner.names_state(text, "main", [H1], True),
                         ["HEAD field names 0000000, not HEAD " + H1[:7]])

    def test_the_template_head_line_is_accepted(self):
        text = f"Worktree / branch: wt / main\nBase: {H2[:9]}\nHEAD: {H1[:9]} dirty: a.py\n"
        self.assertEqual(wfowner.names_state(text, "main", [H1], True), [])

    def test_the_filled_template_passes_clean_and_dirty_with_base_behind_head(self):
        self.assertEqual(wfowner.names_state(self.filled_template(H1[:9]), "main", [H1], False),
                         [])
        self.assertEqual(wfowner.names_state(self.filled_template(f"{H1[:9]} dirty: a.py, b.py"),
                                             "main", [H1], True), [])
        # the template as shipped, filled in the wrong way, does not pass
        left = self.TEMPLATE.replace("{{BASE}}", H2[:9]).replace("{{BRANCH}}", "main")
        self.assertTrue(wfowner.names_state(left, "main", [H1], False))
        self.assertTrue(wfowner.names_state(self.filled_template("dirty: a.py"), "main", [H1],
                                            True))

    def test_dirty_is_declared_only_as_dirty_colon_in_the_head_field(self):
        base = f"branch: main\nHEAD: {H1[:9]}"
        says_clean = ['says clean but the worktree has uncommitted changes (add "dirty: <files>")']
        for text, dirty, want in (
                (base, True, says_clean),
                (base + "\nDirty: yes\ndirty: a.py", True, says_clean),
                (base + " dirty: a.py", True, []),
                (base + " **dirty:** a.py, b.py", True, []),
                (base + " Dirty: a.py", True, []),
                (base + " dirty: a.py", False, ["says dirty: but the worktree is clean"]),
                (base + "\nDirty: false", False, [])):
            with self.subTest(text=text, dirty=dirty):
                self.assertEqual(wfowner.names_state(text, "main", [H1], dirty), want)

    def test_a_dirty_claim_must_list_files_on_the_same_line_and_nothing_else(self):
        for tail in (" dirty", " dirty:", " dirty: ", " dirty: no", " dirty: None", " dirty: false",
                     " dirty: n/a", " dirty: **no**", " not dirty: a.py", " (dirty: a.py)",
                     " dirty a.py", " dirty: a.py HEAD: " + H2[:9], " dirty: a.py branch: x",
                     " dirty: a.py dirty: b.py", " clean", " dirty:a.py"):
            for dirty in (True, False):
                with self.subTest(tail=tail, dirty=dirty):
                    text = f"branch: main\nHEAD: {H1[:9]}{tail}\n"
                    self.assertTrue(wfowner.names_state(text, "main", [H1], dirty), text)

    def test_the_branch_field_names_the_whole_branch_after_the_last_slash_separator(self):
        for text, want in ((f"Branch: mainline\nHEAD: {H1[:9]}", ["branch field names "
                                                                     "mainline, not main"]),
                           (f"Branch: main_\nHEAD: {H1[:9]}", ["branch field names main_, not "
                                                                  "main"]),
                           (f"Worktree / branch: wt / main_\nHEAD: {H1[:9]}",
                            ["branch field names main_, not main"]),
                           (f"Worktree / branch: wt / _main\nHEAD: {H1[:9]}",
                            ["branch field names _main, not main"]),
                           (f"Worktree / branch: wt / main\nHEAD: {H1[:9]}", []),
                           (f"Worktree / branch: wt / **main**\nHEAD: {H1[:9]}", []),
                           (f"Worktree / branch: wt / _main_\nHEAD: {H1[:9]}", []),
                           (f"- **Worktree / branch:** a / b / `main`\nHEAD: {H1[:9]}", []),
                           (f"on main\nHEAD: {H1[:9]}", ["no branch field"])):
            with self.subTest(text=text):
                self.assertEqual(wfowner.names_state(text, "main", [H1], False), want)
        for tail in ("main (pushed)", "main HEAD: " + H2[:9], "main, other", "**main", "main**"):
            with self.subTest(tail=tail):
                self.assertTrue(wfowner.names_state(f"Worktree / branch: wt / {tail}\nHEAD: "
                                                    f"{H1[:9]}", "main", [H1], False))
        self.assertEqual(wfowner.names_state(f"Worktree / branch: wt / issue/59\nHEAD: "
                                             f"{H1[:9]}", "issue/59", [H1], False), [])
        self.assertEqual(wfowner.names_state(f"HEAD: {H1[:9]}", None, [H1], False), [])  # detached

    def test_head_sha_is_the_one_field_s_commit(self):
        self.assertEqual(wfowner.head_sha(f"Base: {H2[:9]}\nHEAD: `{H1[:9]}` dirty: a"), H1[:9])
        self.assertIsNone(wfowner.head_sha(f"Base: {H2[:9]}  HEAD: {H1[:9]}"))
        self.assertIsNone(wfowner.head_sha(f"HEAD: {H1[:9]} HEAD: {H2[:9]}"))
        self.assertIsNone(wfowner.head_sha(f"HEAD: {H1[:9]}\nHEAD: {H1[:9]}"))
        self.assertIsNone(wfowner.head_sha(f"HEAD: dirty: a {H1[:9]}"))
        self.assertIsNone(wfowner.head_sha(f"{H1[:9]}"))


if __name__ == "__main__":
    unittest.main()
