"""Tests for scripts/wfreview/store.py. Temp directories only; never the real home or state dir."""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import wfreview as rv  # noqa: E402

FINDING = {"severity": "P1", "file": "a.py", "description": "bug", "evidence": "test fails"}


class StoreBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.store = rv.Store(self.root, "42")

    def fresh(self, base="b1", scope="s1", policy=None, complexity="complex"):
        return self.store.load(lambda: rv.Review(complexity), base, scope, policy)

    def saved_state(self):
        state, _ = self.fresh()
        state.review.report([FINDING], sha="head1")
        state.remember("k1", {"findings": [], "verdicts": []})
        self.store.save(state)
        return state


class TaskKeyTests(unittest.TestCase):
    def test_issue_numbers_and_ids(self):
        self.assertEqual(rv.task_key("42"), "issue-42")
        self.assertEqual(rv.task_key("#42"), "issue-42")
        self.assertEqual(rv.task_key("T-42"), "T-42")

    def test_unsafe_ids_refused(self):
        for bad in ("", "../x", "a/b", "a\\b", "..", "a..b", ".hidden", "-x", "x" * 65, "0", "#0", "issue-42"):
            with self.assertRaises(rv.ReviewError, msg=bad):
                rv.task_key(bad)


class PersistenceTests(StoreBase):
    def test_round_trip_keeps_review_and_cache(self):
        saved = self.saved_state()
        state, notes = self.fresh()
        self.assertEqual(notes, [])
        self.assertEqual(state.review.to_dict(), saved.review.to_dict())
        self.assertEqual(state.lookup("k1"), {"findings": [], "verdicts": []})
        self.assertEqual(state.review.last_sha, "head1")

    def test_new_review_only_built_when_no_file(self):
        self.saved_state()
        built = mock.Mock(side_effect=AssertionError("must not rebuild"))
        state, _ = self.store.load(built, "b1", "s1")
        self.assertEqual(state.review.round, 1)

    def test_file_is_private_and_leaves_no_temp_files(self):
        self.saved_state()
        self.assertEqual(stat.S_IMODE(self.store.path.stat().st_mode), 0o600)
        self.assertEqual([p.name for p in self.store.dir.iterdir()], ["issue-42.json"])

    def test_failed_write_keeps_old_state_and_cleans_up(self):
        self.saved_state()
        before = self.store.path.read_text()
        state, _ = self.fresh()
        state.review.report([], sha="head2")
        with mock.patch("wfreview.store.os.replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.store.save(state)
        self.assertEqual(self.store.path.read_text(), before)
        self.assertEqual([p.name for p in self.store.dir.iterdir()], ["issue-42.json"])

    def test_state_for_another_task_not_saved(self):
        state, _ = self.fresh()
        other = rv.Store(self.root, "43")
        with self.assertRaises(rv.ReviewError):
            other.save(state)


class RefusalTests(StoreBase):
    def write(self, data):
        self.store.dir.mkdir(parents=True)
        self.store.path.write_text(data if isinstance(data, str) else json.dumps(data))

    def mutated(self, fn):
        self.store.path.unlink(missing_ok=True)
        self.saved_state()
        data = json.loads(self.store.path.read_text())
        fn(data)
        self.store.path.write_text(json.dumps(data))

    def test_unknown_state_version_refused(self):
        self.mutated(lambda d: d.update(version=99))
        with self.assertRaises(rv.ReviewError):
            self.fresh()

    def test_unknown_review_version_refused(self):
        self.mutated(lambda d: d["review"].update(version=99))
        with self.assertRaises(rv.ReviewError):
            self.fresh()

    def test_bad_json_refused_not_reset(self):
        self.write("{not json")
        with self.assertRaises(rv.ReviewError):
            self.fresh()
        self.assertEqual(self.store.path.read_text(), "{not json")

    def test_damaged_state_refused_not_reset(self):
        cases = {"negative round": lambda d: d["review"].update(round=-1),
                 "history mismatch": lambda d: d["review"].update(history=[]),
                 "bad status": lambda d: d["review"]["findings"][0].update(status="done"),
                 "bad policy": lambda d: d["review"]["policy"].update(max_rounds=99),
                 "missing key": lambda d: d.pop("scope"),
                 "bad cache": lambda d: d.update(cache=[1]),
                 "not an object": lambda d: d.clear()}
        for name, fn in cases.items():
            with self.subTest(name):
                self.mutated(fn)
                with self.assertRaises(rv.ReviewError):
                    self.fresh()

    def test_state_of_another_task_refused(self):
        self.mutated(lambda d: d.update(task="issue-7"))
        with self.assertRaises(rv.ReviewError):
            self.fresh()

    def test_symlink_refused_on_load_and_save(self):
        self.store.dir.mkdir(parents=True)
        target = self.root / "elsewhere.json"
        target.write_text("{}")
        os.symlink(target, self.store.path)
        with self.assertRaises(rv.ReviewError):
            self.fresh()
        state = rv.ReviewState(self.store.key, rv.Review(), "b", "s")
        with self.assertRaises(rv.ReviewError):
            self.store.save(state)
        self.assertEqual(target.read_text(), "{}")


class CacheKeyTests(unittest.TestCase):
    def test_same_inputs_same_key_and_order_irrelevant(self):
        pol = rv.make_policy("medium")
        a = rv.cache_key("h", "b", "s", pol, {"x": 1, "y": 2})
        self.assertEqual(a, rv.cache_key("h", "b", "s", dict(reversed(list(pol.items()))), {"y": 2, "x": 1}))

    def test_any_change_gives_a_new_key(self):
        pol = rv.make_policy("medium")
        base = rv.cache_key("h", "b", "s", pol)
        for other in (rv.cache_key("h2", "b", "s", pol), rv.cache_key("h", "b2", "s", pol),
                      rv.cache_key("h", "b", "s2", pol), rv.cache_key("h", "b", "s", rv.make_policy("complex")),
                      rv.cache_key("h", "b", "s", pol, {"checks": ["x"]})):
            self.assertNotEqual(base, other)


class InvalidationTests(StoreBase):
    def test_hit_when_nothing_changed(self):
        self.saved_state()
        state, notes = self.fresh(policy=rv.make_policy("complex"))
        self.assertEqual((notes, state.lookup("k1") is not None), ([], True))

    def test_base_change_drops_cache_and_last_sha_but_keeps_rounds_and_findings(self):
        self.saved_state()
        state, notes = self.fresh(base="b2")
        self.assertIn("base changed", notes[0])
        self.assertEqual((state.cache, state.review.last_sha), ({}, None))
        self.assertEqual((state.review.round, len(state.review.findings)), (1, 1))
        self.assertEqual(state.base, "b2")

    def test_scope_change_drops_cache(self):
        self.saved_state()
        state, notes = self.fresh(scope="s2")
        self.assertIn("scope changed", notes[0])
        self.assertEqual((state.cache, state.review.last_sha), ({}, None))

    def test_both_changed_reports_both(self):
        self.saved_state()
        _, notes = self.fresh(base="b2", scope="s2")
        self.assertEqual(len(notes), 1)
        self.assertIn("base and scope changed", notes[0])

    def test_invalidation_persists_once_saved(self):
        self.saved_state()
        state, _ = self.fresh(base="b2")
        self.store.save(state)
        again, notes = self.fresh(base="b2")
        self.assertEqual((notes, again.cache), ([], {}))

    def test_policy_change_drops_cache_and_applies_new_limits(self):
        self.saved_state()
        new_policy = rv.make_policy("complex", {"complex": {"followups": 5}})
        state, notes = self.fresh(policy=new_policy)
        self.assertIn("policy changed", notes[0])
        self.assertEqual((state.cache, state.review.policy["max_rounds"]), ({}, 6))
        self.assertEqual(state.review.last_sha, "head1")  # code state is unchanged

    def test_a_rebase_never_buys_a_free_round(self):
        state, _ = self.fresh(complexity="medium")
        state.review.report([FINDING], sha="h1")
        state.review.report([dict(FINDING, file="b.py")], sha="h2")
        self.store.save(state)
        again, _ = self.fresh(base="rebased", complexity="medium")
        self.assertEqual(again.review.decide().action, "blocked")


class CacheLimitTests(unittest.TestCase):
    def test_oldest_results_dropped(self):
        state = rv.ReviewState("t", rv.Review(), "b", "s")
        for i in range(rv.CACHE_LIMIT + 3):
            state.remember(f"k{i}", {"n": i})
        self.assertEqual(len(state.cache), rv.CACHE_LIMIT)
        self.assertIsNone(state.lookup("k0"))
        self.assertEqual(state.lookup(f"k{rv.CACHE_LIMIT + 2}"), {"n": rv.CACHE_LIMIT + 2})

    def test_remembering_again_refreshes_position(self):
        state = rv.ReviewState("t", rv.Review(), "b", "s")
        for i in range(rv.CACHE_LIMIT):
            state.remember(f"k{i}", {})
        state.remember("k0", {"again": True})
        state.remember("new", {})
        self.assertIsNotNone(state.lookup("k0"))
        self.assertIsNone(state.lookup("k1"))




class ReviewFixTests(StoreBase):
    mutated = RefusalTests.mutated

    def test_symlinked_reviews_dir_refused(self):
        outside = self.root / "outside"
        outside.mkdir()
        os.symlink(outside, self.store.dir)
        with self.assertRaises(rv.ReviewError):
            self.fresh()
        with self.assertRaises(rv.ReviewError):
            self.store.save(rv.ReviewState(self.store.key, rv.Review(), "b", "s"))
        self.assertEqual(list(outside.iterdir()), [])

    def test_save_never_overwrites_newer_or_foreign_file(self):
        state = self.saved_state()
        for name, fn in (("newer", lambda d: d.update(version=2)), ("foreign", lambda d: d.update(task="x"))):
            with self.subTest(name):
                data = json.loads(self.store.path.read_text())
                fn(data)
                text = json.dumps(data)
                self.store.path.write_text(text)
                with self.assertRaises(rv.ReviewError):
                    self.store.save(state)
                self.assertEqual(self.store.path.read_text(), text)
                self.store.path.unlink()
                self.store.save(state)

    def test_cache_order_survives_round_trip(self):
        state, _ = self.fresh()
        keys = [f"k{i:02d}" for i in range(16)][::-1]
        for k in keys:
            state.remember(k, {"k": k})
        self.store.save(state)
        state, _ = self.fresh()
        state.remember("new", {})
        self.assertNotIn("k15", state.cache)  # k15 was inserted first, so it is the oldest
        self.assertIn("k00", state.cache)

    def test_new_state_uses_supplied_policy(self):
        state, _ = self.fresh(policy=rv.Review("simple").policy, complexity="complex")
        self.assertEqual(state.review.policy, rv.Review("simple").policy)

    def test_malformed_versions_refused(self):
        for v in (True, 1.0):
            with self.subTest(v=v):
                self.mutated(lambda d: d.update(version=v))
                with self.assertRaises(rv.ReviewError):
                    self.fresh()
                self.mutated(lambda d: d["review"].update(version=v))
                with self.assertRaises(rv.ReviewError):
                    self.fresh()

    def test_finding_without_reopened_refused(self):
        self.mutated(lambda d: d["review"]["findings"][0].pop("reopened"))
        with self.assertRaises(rv.ReviewError):
            self.fresh()

    def test_save_refuses_damaged_current_version_file(self):
        state = self.saved_state()
        self.store.path.write_text(json.dumps({"version": 1, "task": "issue-42"}))
        with self.assertRaises(rv.ReviewError):
            self.store.save(state)
        self.assertEqual(json.loads(self.store.path.read_text()), {"version": 1, "task": "issue-42"})

    def test_reserved_ids_only_collide_with_real_issue_keys(self):
        self.assertEqual(rv.task_key("issue-00042"), "issue-00042")
        with self.assertRaises(rv.ReviewError):
            rv.task_key("ISSUE-42")

    def test_blocking_finding_without_evidence_refused(self):
        self.mutated(lambda d: d["review"]["findings"][0].update(evidence=" "))
        with self.assertRaises(rv.ReviewError):
            self.fresh()


    def test_severity_blocking_mismatch_refused(self):
        for sev, blocking in (("P1", False), ("P3", True)):
            with self.subTest(sev=sev):
                self.mutated(lambda d: d["review"]["findings"][0].update(
                    severity=sev, blocking=blocking, evidence="e"))
                with self.assertRaises(rv.ReviewError):
                    self.fresh()


if __name__ == "__main__":
    unittest.main()
