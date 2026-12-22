"""Tests for scripts/wfcontext.py (pure)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import wfcontext as wc  # noqa: E402

TH = {"warn": 150_000, "compact": 180_000, "handoff": 200_000, "step": 50_000,
      "idle_minutes": 240, "base_drift": 20, "max_compactions": 1}
NOQ = {"exhausted": False, "alternative": None}


def sel(tokens, th=None, signals=None, state=None, level="manual", quota=NOQ):
    return wc.select(tokens, th or TH, signals or {}, state, level, quota, "codex")


class SelectTests(unittest.TestCase):
    def test_strategies_are_the_four_outcomes(self):
        self.assertEqual(wc.STRATEGIES,
                         ("continue", "compact", "checkpoint_fresh", "provider_transfer"))

    def test_healthy_and_warn_continue(self):
        s, why = sel(10_000)
        self.assertEqual(s, "continue")
        self.assertIn("healthy", why[0])
        s, why = sel(160_000)
        self.assertEqual(s, "continue")
        self.assertIn("finish the current step", why[0])
        self.assertIn("160000", why[0])

    def test_compact_between_compact_and_handoff(self):
        s, why = sel(185_000)
        self.assertEqual(s, "compact")
        self.assertIn("185000", why[0])
        self.assertEqual(sel(179_999)[0], "continue")  # never below the compact line
        self.assertEqual(sel(180_000)[0], "compact")

    def test_handoff_line_means_fresh(self):
        s, why = sel(200_000)
        self.assertEqual(s, "checkpoint_fresh")
        self.assertIn("handoff 200000", why[0])

    def test_unordered_thresholds_are_deterministic(self):
        th = dict(TH, warn=300_000, compact=100_000, handoff=50_000)
        self.assertEqual(sel(60_000, th)[0], "checkpoint_fresh")  # handoff first
        self.assertEqual(sel(40_000, th)[0], "continue")
        th = dict(TH, warn=300_000, compact=100_000, handoff=500_000)
        self.assertEqual(sel(120_000, th)[0], "compact")

    def test_compact_disabled_by_zero(self):
        self.assertEqual(sel(190_000, dict(TH, compact=0))[0], "continue")

    def test_compact_becomes_fresh_when_unavailable_capped_or_pending(self):
        s, why = sel(185_000, level="unavailable")
        self.assertEqual((s, "no compaction command" in why[0]), ("checkpoint_fresh", True))
        s, why = sel(185_000, state={"compactions": 1})
        self.assertEqual(s, "checkpoint_fresh")
        self.assertIn("max_compactions 1", why[0])
        s, why = sel(185_000, state={"compactions": 0, "compact_pending": True})
        self.assertEqual(s, "checkpoint_fresh")
        self.assertIn("not repeating compaction", why[0])
        self.assertEqual(sel(185_000, dict(TH, max_compactions=0))[0], "checkpoint_fresh")
        self.assertEqual(sel(185_000, dict(TH, max_compactions=2), state={"compactions": 1})[0],
                         "compact")

    def test_tokens_unavailable_continues_with_a_reason(self):
        s, why = sel(None)
        self.assertEqual(s, "continue")
        self.assertIn("unavailable for codex", why[0])
        self.assertIn("--tokens", why[0])

    def test_stale_signals_beat_tokens_and_are_named(self):
        for sig in ("head_drift", "base_drift", "idle"):
            s, why = sel(1_000, signals={sig: True})
            self.assertEqual((s, why[0].startswith(sig)), ("checkpoint_fresh", True), sig)
        s, why = sel(1_000, signals={"head_drift": True, "idle": True})
        self.assertEqual(len(why), 2)
        self.assertIn("20", sel(1_000, signals={"base_drift": True})[1][0])

    def test_none_signals_count_as_not_fired(self):
        sig = {"task_switch": None, "head_drift": None, "base_drift": None, "idle": None}
        self.assertEqual(sel(1_000, signals=sig)[0], "continue")

    def test_priority_task_switch_then_quota_then_stale_then_tokens(self):
        quota = {"exhausted": True, "alternative": "claude"}
        every = {"task_switch": True, "head_drift": True, "idle": True}
        s, why = sel(250_000, signals=every, quota=quota)
        self.assertEqual((s, why[0].startswith("task_switch")), ("checkpoint_fresh", True))
        s, why = sel(250_000, signals={"head_drift": True, "idle": True}, quota=quota)
        self.assertEqual(s, "provider_transfer")
        self.assertIn("claude", why[0])
        s, why = sel(250_000, signals={"head_drift": True}, quota=NOQ)
        self.assertTrue(why[0].startswith("head_drift"))

    def test_exhausted_quota_without_alternative_is_fresh(self):
        s, why = sel(1_000, quota={"exhausted": True, "alternative": None})
        self.assertEqual(s, "checkpoint_fresh")
        self.assertIn("after the reset", why[0])


class HysteresisTests(unittest.TestCase):
    def climb(self, state, tokens, strategy=None):
        st = wc.settle(state, tokens, TH)
        strat, _ = sel(tokens, state=st)
        return strat, wc.advance(state, tokens, TH, strat, 1000.0, "h", "b", "codex", None)

    def test_compact_once_per_climb_then_fresh(self):
        s, st = self.climb(None, 185_000)
        self.assertEqual(s, "compact")
        self.assertTrue(st["compact_pending"])
        s, st = self.climb(st, 186_000)  # still above warn: do not repeat
        self.assertEqual(s, "checkpoint_fresh")

    def test_counted_compaction_clears_pending_and_caps(self):
        _, st = self.climb(None, 185_000)
        s, st = self.climb(st, 40_000)  # compacted: fell from >= warn to < warn
        self.assertEqual((s, st["compactions"], st["compact_pending"]), ("continue", 1, False))
        s, st = self.climb(st, 185_000)  # a second climb, but max_compactions is 1
        self.assertEqual(s, "checkpoint_fresh")

    def test_second_climb_compacts_when_cap_allows(self):
        th = dict(TH, max_compactions=2)
        st = wc.advance(None, 185_000, th, "compact", 1.0, None, None)
        st = wc.advance(st, 40_000, th, "continue", 2.0, None, None)
        self.assertEqual(st["compactions"], 1)
        self.assertEqual(wc.select(185_000, th, {}, wc.settle(st, 185_000, th), "manual", NOQ)[0],
                         "compact")

    def test_dip_above_warn_is_not_a_compaction(self):
        _, st = self.climb(None, 185_000)
        st = wc.settle(st, 155_000, TH)
        self.assertEqual((st["compactions"], st["compact_pending"]), (0, True))

    def test_advance_records_the_observation(self):
        st = wc.advance(None, 1234, TH, "continue", 99.9, "abc", "issue/1", "claude", "m")
        self.assertEqual({k: st[k] for k in ("version", "provider", "model", "branch", "head",
                                             "tokens", "strategy", "observed_at")},
                         {"version": 1, "provider": "claude", "model": "m", "branch": "issue/1",
                          "head": "abc", "tokens": 1234, "strategy": "continue",
                          "observed_at": 99})
        # unavailable tokens keep the previous reading
        self.assertEqual(wc.advance(st, None, TH, "continue", 100, "abc", "issue/1")["tokens"],
                         1234)


if __name__ == "__main__":
    unittest.main()


class BaselineTests(unittest.TestCase):
    def test_rules(self):
        both = {"branch": "main", "head": "A"}
        b = wc.baseline
        self.assertEqual(b(both, "x", "B", False, False), ("x", "B"))
        for ts, hd in ((True, False), (False, True), (None, False), (False, None)):
            self.assertEqual(b(both, "x", "B", ts, hd), ("main", "A"))
        self.assertEqual(b(both, None, "B", False, False), ("main", "A"))  # incomplete current
        self.assertEqual(b(None, "x", None, None, None), ("x", None))
        self.assertEqual(b({"branch": None, "head": None}, "x", "B", None, None), ("x", "B"))
        self.assertEqual(b({"branch": None, "head": "A"}, "x", "B", None, False), ("x", "B"))
        self.assertEqual(b({"branch": None, "head": "A"}, "x", "B", None, True), (None, "A"))
        self.assertEqual(b({"branch": None, "head": "A"}, None, "B", None, False), (None, "A"))
        self.assertEqual(b({"branch": "main", "head": None}, "main", "B", False, None), ("main", "B"))
        self.assertEqual(b({"branch": "main", "head": None}, "o", "B", True, None), ("main", None))

