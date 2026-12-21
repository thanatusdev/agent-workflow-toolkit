"""Tests for scripts/wfreview. The reviewer is a scripted mock: no model is ever called."""
from __future__ import annotations

import ast
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import wfreview as rv  # noqa: E402


def finding(sev="P1", file="a.py", desc="damage applied twice", evidence="test_damage fails", **kw):
    return {"severity": sev, "file": file, "description": desc, "evidence": evidence, **kw}


class MockReviewer:
    """Returns one scripted `{findings, verdicts}` per call; records how often it was called."""

    def __init__(self, rounds):
        self.rounds, self.calls = list(rounds), 0

    def __call__(self):
        self.calls += 1
        return self.rounds.pop(0) if self.rounds else {"findings": [], "verdicts": []}


def drive(review, reviewer, fix=True, gates=True, criteria=True, budget=False, limit=20):
    """The orchestrator loop: ask the state machine, call the reviewer or the implementer."""
    for _ in range(limit):
        d = review.decide(gates, criteria, budget)
        if d.action == "review":
            r = reviewer()
            review.report(r.get("findings", []), r.get("sha"), r.get("verdicts"))
        elif d.action == "fix":
            for f in review.blockers():
                if f["status"] == "open":
                    review.resolve(f["id"], "abc123") if fix else None
            if not fix:
                break
        else:
            return d
    raise AssertionError("loop did not terminate")


def verdict_all(review, ok=True):
    return [{"id": f["id"], "ok": ok, "result": "unit test"} for f in review.findings
            if f["status"] == "resolved"]


class PolicyTests(unittest.TestCase):
    def test_defaults_by_complexity(self):
        rounds = {c: rv.make_policy(c)["max_rounds"] for c in rv.DEFAULT_POLICY}
        self.assertEqual(rounds, {"simple": 0, "medium": 2, "complex": 3, "critical": 4})

    def test_overrides_and_require_independent(self):
        self.assertEqual(rv.make_policy("medium", {"medium": {"followups": 3}})["max_rounds"], 4)
        self.assertEqual(rv.make_policy("simple", require_independent=True)["max_rounds"], 1)

    def test_bad_policy_refused(self):
        with self.assertRaises(rv.ReviewError):
            rv.make_policy("huge")
        with self.assertRaises(rv.ReviewError):
            rv.make_policy("simple", {"simple": {"followups": 1}})
        with self.assertRaises(rv.ReviewError):
            rv.make_policy("medium", {"medium": {"initial": -1}})


class SeverityTests(unittest.TestCase):
    def test_gate(self):
        self.assertTrue(rv.is_blocking("P0") and rv.is_blocking("P1"))
        self.assertFalse(rv.is_blocking("P2"))
        self.assertTrue(rv.is_blocking("P2", violates_gate=True))
        self.assertFalse(rv.is_blocking("P3", violates_gate=True))

    def test_blocking_needs_evidence(self):
        r = rv.Review()
        with self.assertRaises(rv.ReviewError):
            r.report([finding(evidence="")])
        self.assertEqual(r.round, 0)  # nothing changed

    def test_bad_severity_refused(self):
        with self.assertRaises(rv.ReviewError):
            rv.Review().report([finding(sev="P9")])


class LifecycleTests(unittest.TestCase):
    def test_clean_approval(self):
        r = rv.Review("medium")
        self.assertEqual(r.decide().action, "review")
        d = drive(r, MockReviewer([{"findings": [], "sha": "s1"}]))
        self.assertEqual(d.action, "approved")
        self.assertEqual(r.last_sha, "s1")

    def test_simple_needs_no_review(self):
        reviewer = MockReviewer([])
        d = drive(rv.Review("simple"), reviewer)
        self.assertEqual((d.action, reviewer.calls), ("approved", 0))

    def test_blocking_finding_fix_verify_approve(self):
        r = rv.Review("medium")
        # round 1 reports, the loop fixes, then round 2 must verify
        reviewer = MockReviewer([
            {"findings": [finding()]},
            {"findings": [], "verdicts": [{"id": "F-001", "ok": True, "result": "test passed"}]}])
        d = drive(r, reviewer)
        self.assertEqual(d.action, "approved")
        self.assertEqual(reviewer.calls, 2)
        f = r.get("F-001")
        self.assertEqual((f["status"], f["fix_commit"], f["verification"]), ("verified", "abc123", "test passed"))

    def test_non_blocking_deferred_without_extra_round(self):
        r = rv.Review("medium")
        out = r.report([finding("P3", desc="rename x", evidence=""), finding("P2", desc="slow loop", evidence="")])
        self.assertEqual(len(out["deferred"]), 2)
        self.assertEqual({f["status"] for f in r.findings}, {"deferred"})
        self.assertEqual(r.decide().action, "approved")

    def test_p2_blocks_when_gate_violated(self):
        r = rv.Review()
        r.report([finding("P2", violates_gate=True, evidence="p95 over the 200ms requirement")])
        self.assertEqual(r.decide().action, "fix")

    def test_unmet_criteria_prevent_approval(self):
        r = rv.Review("medium")
        r.report([])
        self.assertEqual(r.decide(criteria_met=False).action, "fix")


class DedupeTests(unittest.TestCase):
    def test_fingerprint_ignores_digits_case_and_punctuation(self):
        a = rv.fingerprint("./src/a.py", "logic", "Damage applied twice at line 42!")
        b = rv.fingerprint("src/a.py", "logic", "damage applied twice at line 57")
        self.assertEqual(a, b)
        self.assertNotEqual(a, rv.fingerprint("src/b.py", "logic", "damage applied twice"))

    def test_duplicate_not_added_again(self):
        r = rv.Review("complex")
        r.report([finding()])
        out = r.report([finding(desc="Damage applied twice")])
        self.assertEqual((out["new"], out["duplicates"], len(r.findings)), ([], ["F-001"], 1))

    def test_rejected_finding_not_reopened_without_new_evidence(self):
        r = rv.Review("complex")
        r.report([finding()])
        r.reject("F-001", "double hit is intended: see spec section 3")
        r.settle("F-001", "accept")
        out = r.report([finding()])
        self.assertEqual((out["duplicates"], r.get("F-001")["status"]), (["F-001"], "rejected"))
        out = r.report([finding(evidence="spec says single hit, see line 9")])
        self.assertEqual((out["reopened"], r.get("F-001")["status"]), (["F-001"], "open"))


class ReviewRoundTwoTests(unittest.TestCase):
    """Regressions for the independent review of #31."""

    def test_simple_task_with_unmet_criteria_is_not_approved(self):
        self.assertEqual(rv.Review("simple").decide(criteria_met=False).action, "fix")

    def test_blocker_with_new_evidence_upgrades_a_deferred_duplicate(self):
        r = rv.Review("complex")
        r.report([finding("P3", evidence="")])
        out = r.report([finding("P1", evidence="crashes on empty input")])
        self.assertEqual((out["reopened"], r.get("F-001")["status"]), (["F-001"], "open"))
        self.assertEqual(r.decide().action, "fix")

    def test_verified_blocker_recurring_with_same_evidence_reopens(self):
        r = rv.Review("critical")
        r.report([finding()])
        r.resolve("F-001", "c1")
        r.report([], verdicts=[{"id": "F-001", "ok": True, "result": "ok"}])
        r.report([finding()])
        self.assertEqual(r.get("F-001")["status"], "open")
        self.assertNotEqual(r.decide().action, "approved")

    def test_non_blocking_report_cannot_clear_a_resolved_blocker(self):
        r = rv.Review("complex")
        r.report([finding()])
        r.resolve("F-001", "c1")
        r.report([finding("P3", evidence="style only")])
        self.assertEqual(r.get("F-001")["status"], "resolved")
        self.assertEqual(r.decide().action, "review")

    def test_verdict_ok_must_be_boolean(self):
        r = rv.Review("complex")
        r.report([finding()])
        r.resolve("F-001", "c1")
        for bad in ("false", 1, None):
            with self.assertRaises(rv.ReviewError):
                r.report([], verdicts=[{"id": "F-001", "ok": bad, "result": "x"}])
        self.assertEqual((r.round, r.get("F-001")["status"]), (1, "resolved"))

    def test_duplicate_verdicts_refused(self):
        r = rv.Review("complex")
        r.report([finding()])
        r.resolve("F-001", "c1")
        v = {"id": "F-001", "ok": True, "result": "x"}
        with self.assertRaises(rv.ReviewError):
            r.report([], verdicts=[v, v])

    def test_violates_gate_must_be_boolean(self):
        with self.assertRaises(rv.ReviewError):
            rv.Review().report([finding("P2", violates_gate="false")])

    def test_fingerprint_keeps_dot_directories_and_numbers_apart(self):
        self.assertNotEqual(rv.fingerprint(".github/rules.py", "", "x"),
                            rv.fingerprint("github/rules.py", "", "x"))
        self.assertNotEqual(rv.fingerprint("a.py", "auth", "HTTP 401 accepted"),
                            rv.fingerprint("a.py", "auth", "HTTP 403 accepted"))
        self.assertEqual(rv.fingerprint("a.py", "", "bug at line 4"),
                         rv.fingerprint("a.py", "", "bug at line 90"))

    def test_shifted_source_range_is_the_same_finding(self):
        r = rv.Review("complex")
        r.report([finding(desc="leak at a.py:42-44")])
        out = r.report([finding(desc="leak at a.py:52-54")])
        self.assertEqual((out["new"], out["duplicates"]), ([], ["F-001"]))

    def test_unrelated_colon_ranges_stay_distinct(self):
        r = rv.Review("complex")
        out = r.report([finding(desc="Rejects valid timeout:10-20", evidence="fixture low fails"),
                        finding(desc="Rejects valid timeout:30-40", evidence="fixture high fails")])
        self.assertEqual(out["new"], ["F-001", "F-002"])
        r.resolve("F-001", "c1")
        r.report([], verdicts=[{"id": "F-001", "ok": True, "result": "low fixture passes"}])
        self.assertEqual(r.decide().action, "fix")  # the high band is still a valid blocker

    def test_only_the_exact_own_path_reference_is_dropped(self):
        fp = rv.fingerprint
        self.assertEqual(fp("src/a.py", "", "leak at src/a.py:42-44"),
                         fp("src/a.py", "", "leak at src/a.py:52"))
        # a bare basename is no longer enough: a missed duplicate is the safe direction
        self.assertNotEqual(fp("src/a.py", "", "leak at a.py:42"), fp("src/a.py", "", "leak at a.py:52"))

    def test_other_paths_never_collapse(self):
        """Every collision the independent review reproduced must stay distinct."""
        fp = rv.fingerprint
        pairs = [("src/a.py", "Rejects valid source=vendor", "Rejects valid source=vendor/a.py:42-44"),
                 ("a.py", "bad vendor/ba.py:1-2", "bad vendor/ba.py:3-4"),
                 ("src/a.py", "bad vendor/a.py:1-2", "bad vendor/a.py:3-4"),
                 ("src/a.py", "bad src/A.py:1-2", "bad src/A.py:3-4"),
                 ("a.py", "bad lib/a.py:1-2", "bad lib/a.py:3-4")]
        for file, d1, d2 in pairs:
            self.assertNotEqual(fp(file, "", d1), fp(file, "", d2), (file, d1, d2))

    def test_unverified_second_blocker_still_blocks_approval(self):
        r = rv.Review("complex")
        r.report([finding(file="src/a.py", desc="Rejects valid source=vendor", evidence="dir fixture"),
                  finding(file="src/a.py", desc="Rejects valid source=vendor/a.py:42-44", evidence="line fixture")])
        self.assertEqual(len(r.findings), 2)
        r.resolve("F-001", "c1")
        r.report([], verdicts=[{"id": "F-001", "ok": True, "result": "dir fixture passes"}])
        self.assertEqual(r.decide().action, "fix")

    def test_reopened_finding_drops_stale_line_and_verification(self):
        r = rv.Review("critical")
        r.report([finding(line=10)])
        r.resolve("F-001", "c1")
        r.report([], verdicts=[{"id": "F-001", "ok": True, "result": "test passed"}])
        r.report([finding(line=90)])
        f = r.get("F-001")
        self.assertEqual((f["status"], f["line"], f["verification"], f["fix_commit"]),
                         ("open", 90, None, None))

    def test_p2_deferred_cannot_absorb_a_distinct_blocker(self):
        r = rv.Review("complex")
        r.report([finding("P3", desc="HTTP 401 accepted", evidence="")])
        out = r.report([finding("P1", desc="HTTP 403 accepted", evidence="curl returns 200")])
        self.assertEqual(out["new"], ["F-002"])


class RegressionTests(unittest.TestCase):
    def test_fix_that_fails_verification_reopens(self):
        r = rv.Review("complex")
        r.report([finding()])
        r.resolve("F-001", "c1")
        r.report([], verdicts=[{"id": "F-001", "ok": False, "result": "test still fails"}])
        self.assertEqual(r.get("F-001")["status"], "open")
        self.assertEqual(r.decide().action, "fix")

    def test_regression_introduced_by_correction(self):
        r = rv.Review("complex")
        r.report([finding()])
        r.resolve("F-001", "c1")
        out = r.report([finding("P0", file="b.py", desc="fix leaks a file handle", regression_of="F-001")],
                       verdicts=[{"id": "F-001", "ok": True, "result": "unit test"}])
        self.assertEqual(out["new"], ["F-002"])
        self.assertEqual(r.get("F-002")["regression_of"], "F-001")
        self.assertEqual(r.decide().action, "fix")

    def test_verified_finding_returning_is_a_regression(self):
        r = rv.Review("complex")
        r.report([finding()])
        r.resolve("F-001", "c1")
        r.report([], verdicts=[{"id": "F-001", "ok": True, "result": "ok"}])
        out = r.report([finding(evidence="damage doubled again after refactor")])
        self.assertEqual((out["reopened"], r.get("F-001")["reopened"]), (["F-001"], 1))

    def test_verdict_for_unresolved_finding_refused(self):
        r = rv.Review()
        r.report([finding()])
        with self.assertRaises(rv.ReviewError):
            r.report([], verdicts=[{"id": "F-001", "ok": True}])
        self.assertEqual(r.round, 1)


class LimitTests(unittest.TestCase):
    def endless(self):
        """A reviewer that finds a fresh blocker every round, and verifies nothing."""
        return MockReviewer({"findings": [finding(file=f"f{i}.py", desc=f"bug type {chr(97 + i)}")]}
                            for i in range(10))

    def test_max_rounds_blocks_not_approves(self):
        r = rv.Review("medium", stagnation=9)
        reviewer = self.endless()
        d = drive(r, reviewer)
        self.assertEqual(d.action, "blocked")
        self.assertIn("round limit 2", d.reason)
        self.assertEqual(reviewer.calls, 2)

    def test_limit_follows_complexity(self):
        for cx, calls in (("complex", 3), ("critical", 4)):
            reviewer = self.endless()
            d = drive(rv.Review(cx, stagnation=9), reviewer)
            self.assertEqual((d.action, reviewer.calls), ("blocked", calls))

    def test_stagnation_blocks_before_limit(self):
        r = rv.Review("critical", stagnation=2)
        reviewer = MockReviewer([{"findings": [finding(desc="same bug")]},
                                 {"findings": [finding(file="b.py", desc="other bug")]},
                                 {"findings": [finding(file="c.py", desc="third bug")]}])
        d = drive(r, reviewer)
        self.assertEqual(d.action, "blocked")
        self.assertIn("no progress", d.reason)
        self.assertLess(reviewer.calls, 4)

    def test_progress_is_not_stagnation(self):
        r = rv.Review("critical", stagnation=2)
        r.report([finding(), finding(file="b.py", desc="second bug")])
        r.resolve("F-001", "c1"), r.resolve("F-002", "c2")
        r.report([], verdicts=verdict_all(r))
        self.assertFalse(r.stagnant())
        self.assertEqual(r.decide().action, "approved")

    def test_budget_exhausted_never_approves(self):
        r = rv.Review("medium")
        self.assertEqual(r.decide(budget_exhausted=True).action, "blocked")
        r.report([finding()])
        self.assertEqual(r.decide(budget_exhausted=True).action, "blocked")

    def test_budget_exhausted_after_clean_review_is_blocked(self):
        r = rv.Review("medium")
        r.report([])
        self.assertEqual(r.decide(budget_exhausted=True).action, "blocked")

    def test_budget_exhausted_blocks_simple_task(self):
        self.assertEqual(rv.Review("simple").decide(budget_exhausted=True).action, "blocked")

    def test_unverified_fix_at_limit_is_blocked(self):
        r = rv.Review("medium")
        r.report([finding()])
        r.resolve("F-001", "c1")
        r.report([finding("P3", file="z.py", desc="nit", evidence="")])  # round 2 forgot the verdict
        self.assertEqual(r.decide().action, "blocked")


class DisagreementTests(unittest.TestCase):
    def test_rejected_blocking_finding_escalates(self):
        r = rv.Review("complex")
        r.report([finding()])
        r.reject("F-001", "intended, see ADR 4")
        d = r.decide()
        self.assertEqual(d.action, "blocked")
        self.assertIn("disagreement", d.reason)

    def test_settle_accept_unblocks_and_reopen_restores(self):
        r = rv.Review("complex")
        r.report([finding()])
        r.reject("F-001", "intended")
        r.settle("F-001", "accept")
        self.assertEqual(r.decide().action, "approved")
        r2 = rv.Review("complex")
        r2.report([finding()])
        r2.reject("F-001", "intended")
        r2.settle("F-001", "reopen")
        self.assertEqual(r2.decide().action, "fix")

    def test_reject_needs_justification(self):
        r = rv.Review()
        r.report([finding()])
        with self.assertRaises(rv.ReviewError):
            r.reject("F-001", "  ")

    def test_rejecting_non_blocking_is_not_a_dispute(self):
        r = rv.Review()
        r.report([finding("P3", evidence="")])
        with self.assertRaises(rv.ReviewError):  # deferred findings need no answer
            r.reject("F-001", "no")


class GateTests(unittest.TestCase):
    def test_failed_gates_skip_reviewer(self):
        r = rv.Review("complex")
        reviewer = MockReviewer([])
        d = drive(r, reviewer, gates=False)
        self.assertEqual((d.action, reviewer.calls, r.round), ("gates_failed", 0, 0))

    def test_gates_checked_even_after_reviews(self):
        r = rv.Review("complex")
        r.report([])
        self.assertEqual(r.decide(gates_passed=False).action, "gates_failed")


class SerializationTests(unittest.TestCase):
    def test_round_trip_keeps_behaviour(self):
        r = rv.Review("complex")
        r.report([finding()], sha="s1")
        r.resolve("F-001", "c1")
        again = rv.Review.from_dict(r.to_dict())
        self.assertEqual(again.to_dict(), r.to_dict())
        self.assertEqual(again.decide(), r.decide())

    def test_unknown_version_refused(self):
        data = rv.Review().to_dict()
        data["version"] = 99
        with self.assertRaises(rv.ReviewError):
            rv.Review.from_dict(data)

    def test_core_is_pure(self):
        tree = ast.parse((Path(rv.__file__).parent / "core.py").read_text())
        imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)
                    for a in n.names}
        imported |= {n.module.split(".")[0] for n in ast.walk(tree)
                     if isinstance(n, ast.ImportFrom) and n.module}
        self.assertLessEqual(imported, {"__future__", "hashlib", "re", "typing"})
        calls = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Name)}
        self.assertFalse(calls & {"open", "exec", "eval", "print"})


if __name__ == "__main__":
    unittest.main()
