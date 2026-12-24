"""Limit labels, metered thresholds, the reserve threshold and the reset countdown (issue #60,
T1). Temp dirs and a fake HOME only."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402

wf = tw.wf
B = wf.wfbudget
FAR = "2999-01-01T00:00:00Z"


class PureTests(unittest.TestCase):
    def merge(self, **kw):
        return B.merge_limits({"eco": kw})["eco"]

    def test_merge_limits_accepts_metered(self):
        eco = self.merge(max_requests=3, max_tokens=100, max_cost=2.5)
        self.assertEqual((eco["max_requests"], eco["max_tokens"], eco["max_cost"]), (3, 100, 2.5))
        self.assertNotIn("max_tokens", B.PROFILES["eco"])  # no defaults
        self.assertEqual(B.LIMIT_KEYS, ("max_launches", "concurrency", "retries", "duration_min",
                                         "max_depth"))
        self.assertNotIn("max_tokens", B.effective(B.merge_limits(None)["eco"], "economic"))

    def test_merge_limits_refuses_bad_metered(self):
        for kw in ({"max_requests": 0}, {"max_tokens": 1.5}, {"max_tokens": True},
                   {"max_cost": 0}, {"max_cost": -1}, {"max_cost": float("inf")},
                   {"max_cost": float("nan")}, {"max_cost": True}, {"max_cost": "5"}):
            with self.assertRaises(B.BudgetError, msg=kw):
                self.merge(**kw)

    def test_policy(self):
        self.assertEqual(B.check_policy({}), "warn")
        self.assertEqual(B.check_policy({"policy": "gate"}), "gate")
        for bad in ("block", 1, None, True):
            with self.assertRaises(B.BudgetError):
                B.check_policy({"policy": bad})

    def test_metered_status_labels(self):
        eff = {"max_requests": 5, "max_tokens": 100, "max_cost": 3}
        rows = B.metered_status(eff, {"requests": 5, "tokens": 40, "source": "reported",
                                      "at": "2026-01-01T00:00:00Z"})
        self.assertEqual(rows, [("max_requests", 5, "soft", 5, True),
                                ("max_tokens", 100, "soft", 40, False),
                                ("max_cost", 3, "unsupported", None, False)])
        est = B.metered_status(eff, {"tokens": 200, "source": "estimated", "at": "x"})
        self.assertEqual([(r[0], r[2], r[4]) for r in est],
                         [("max_requests", "unsupported", False), ("max_tokens", "estimated", True),
                          ("max_cost", "unsupported", False)])
        self.assertTrue(all(r[2] == "unsupported" and not r[4]
                            for r in B.metered_status(eff, None)))
        self.assertEqual(B.metered_status({"max_launches": 6}, None), [])  # inactive: absent

    def test_providers_are_never_summed(self):
        eff = {"max_tokens": 100}
        m = {"claude": {"tokens": 60, "source": "reported", "at": "x"},
             "codex": {"tokens": 60, "source": "reported", "at": "x"}}
        for prov in m:
            self.assertFalse(any(r[4] for r in B.metered_status(eff, m[prov])))

    def test_reserve_pct_thresholds(self):
        q = {"limit": 10, "used": 5}
        self.assertEqual(B.quota_state(q, 0, 50), "near")
        self.assertEqual(B.quota_state(q, 0, 80), "ok")
        self.assertEqual(B.quota_state({"limit": 10, "used": 8}, 0), "near")
        self.assertEqual(B.quota_state({"limit": 10, "used": 9}, 0, 100), "ok")
        self.assertEqual(B.quota_state({"limit": 10, "used": 10}, 0, 100), "near")
        # the integer edge: 80% of 3 is 2.4, so 2 is ok and 3 is near
        self.assertEqual(B.quota_state({"limit": 3, "used": 2}, 0), "ok")
        self.assertEqual(B.quota_state({"limit": 3, "used": 3}, 0), "near")
        self.assertEqual(B.quota_state({"limit": 10, "used": 9, "reserve_pct": 95}, 0), "ok")
        self.assertEqual(B.NEAR, 0.8)

    def test_prefer_provider_uses_the_threshold(self):
        quotas = {"providers": {"claude": {"limit": 10, "used": 6}}, "authorized": ["codex"]}
        names = ["claude", "codex"]
        self.assertEqual(B.prefer_provider("claude", quotas, 0, names), "claude")
        self.assertEqual(B.prefer_provider("claude", dict(quotas, reserve_pct=50), 0, names),
                         "codex")

    def test_check_usage_new_fields(self):
        good = {"reserve_pct": 90, "providers": {"codex": {"limit": 4, "used": 1,
                                                           "reserve_pct": 100}},
                "measured": {"s@x": {"claude": {"tokens": 1, "cost": 0.5, "source": "reported",
                                                "at": "2026-01-01T00:00:00Z"}}}}
        B.check_usage(good)
        for bad in ({"reserve_pct": 0}, {"reserve_pct": 101}, {"reserve_pct": True},
                    {"reserve_pct": 80.5}, {"providers": {"c": {"limit": 4, "used": 1,
                                                                "reserve_pct": 0}}},
                    {"measured": []}, {"measured": {"s": {"claude": {"source": "x", "at": "y"}}}},
                    {"measured": {"s": {"claude": {"tokens": -1, "source": "reported",
                                                   "at": "2026-01-01T00:00:00Z"}}}},
                    {"measured": {"s": {"claude": {"cost": float("inf"), "source": "reported",
                                                   "at": "2026-01-01T00:00:00Z"}}}}):
            with self.assertRaises(B.BudgetError, msg=bad):
                B.check_usage(bad)

    def test_until(self):
        now = 1_000_000.0
        self.assertEqual(B.until(now + 2 * 86400 + 3 * 3600 + 5, now), "in 2d 3h")
        self.assertEqual(B.until(now + 3 * 3600 + 12 * 60, now), "in 3h 12m")
        self.assertEqual(B.until(now + 12 * 60, now), "in 12m")
        self.assertEqual(B.until(now + 30, now), "in under 1m")
        self.assertEqual(B.until(now - 3 * 3600 - 12 * 60, now), "passed 3h 12m ago")
        self.assertEqual(B.until(now - 5, now), "passed under 1m ago")


class PolicyCliTests(tw.Base):
    def setUp(self):  # the BudgetCommandTests fixture: a repo, a stub orca that logs launches
        super().setUp()
        self.log = self.tmp / "orca.log"
        exe = self.bin / "orca"
        exe.write_text(f'#!/bin/sh\n[ "$2" = installed ] && exit 1\n{tw.SHOW_OK}\n'
                       f'echo LAUNCH >> "{self.log}"\n')
        exe.chmod(0o755)
        self.env["AGENT_WORKFLOW_STATE_DIR"] = str(self.tmp / "state")
        self.env.pop("AW_PROFILE", None)
        self.repo = self.tmp / "proj"
        self.repo.mkdir()
        tw.git(self.repo, "init", "-q", "-b", "main")
        tw.git(self.repo, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
               "commit", "-q", "--allow-empty", "-m", "init")
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)

    launches = tw.BudgetCommandTests.launches
    switch = tw.BudgetCommandTests.switch

    def config(self, **doc):
        cfg = self.tmp / "budget.json"
        cfg.write_text(json.dumps(doc))
        self.env["AW_BUDGET_CONFIG"] = str(cfg)

    def usage(self, *a):
        code, out = self.cli("usage", *a, "--apply")
        self.assertEqual(code, 0, out)
        return out

    def test_usage_shows_labels_and_countdown(self):
        self.usage("--quota", "codex", "--limit", "10", "--used", "9", "--resets-at", FAR)
        out = self.cli("usage")[1]
        self.assertIn("provider codex: quota 9/10 used (soft, reserve 80%), resets "
                      f"{FAR} (in ", out)
        self.assertTrue(out.split("(in ")[1].split(")")[0][0].isdigit(), out)
        self.assertIn("(near)", out)
        self.usage("--quota", "codex", "--limit", "10", "--used", "9",
                   "--resets-at", "2000-01-01T00:00:00Z")
        out = self.cli("usage")[1]
        self.assertIn("quota entry expired (reset time passed), ignored (reset passed ", out)

    def test_reserve_at_writes_a_backup_and_moves_the_threshold(self):
        self.usage("--quota", "codex", "--limit", "100", "--used", "85")
        self.assertIn("(near)", self.cli("usage")[1])
        out = self.usage("--reserve-at", "90")
        self.assertIn("backup:", out)
        code, listing = self.cli("backups")
        self.assertIn(out.split("backup: ")[1].split(" ")[0], listing)
        shown = self.cli("usage")[1]
        self.assertNotIn("(near)", shown)
        self.assertIn("reserve 90%", shown)
        self.assertIn("reserve threshold: 90%", shown)
        self.usage("--reserve-at", "50", "--quota", "codex", "--limit", "100", "--used", "85")
        shown = self.cli("usage")[1]
        self.assertIn("reserve 50%", shown)
        self.assertIn("reserve threshold: 90%", shown)  # the top-level value is untouched
        self.usage("--quota", "codex", "--limit", "100", "--used", "86")  # keeps its own
        self.assertIn("reserve 50%", self.cli("usage")[1])

    def test_reserve_at_out_of_range_is_refused(self):
        for bad in ("0", "101"):
            code, out = self.cli("usage", "--reserve-at", bad, "--apply")
            self.assertEqual(code, wf.REFUSED, out)

    def test_malformed_files_are_refused(self):
        state = Path(self.env["AGENT_WORKFLOW_STATE_DIR"]) / "budget"
        state.mkdir(parents=True)
        for doc in ({"reserve_pct": True}, {"reserve_pct": 101}, {"reserve_pct": 80.0},
                    {"measured": {"s": {"claude": {"source": "bad", "at": "x"}}}}):
            (state / "usage.json").write_text(json.dumps(doc))
            code, out = self.cli("usage")
            self.assertEqual(code, wf.REFUSED, (doc, out))
            self.assertIn("fix or remove it", out)
        (state / "usage.json").unlink()
        self.config(policy="block")
        code, out = self.cli("usage")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("fix or remove it", out)

    def test_far_future_and_naive_reset_times(self):
        self.usage("--quota", "codex", "--limit", "10", "--used", "1",
                   "--resets-at", "9999-12-31T00:00:00Z")
        self.assertIn("(in ", self.cli("usage")[1])
        self.usage("--quota", "codex", "--limit", "10", "--used", "1",
                   "--resets-at", "2999-01-01T00:00:00")  # naive: UTC
        self.assertIn("(in ", self.cli("usage")[1])

    def measure(self, prov="claude", task="22", *extra):
        return self.usage("--measure", prov, "--task", task, *extra)

    def test_measure_roundtrip_and_clear(self):
        self.measure("claude", "22", "--tokens", "5", "--estimated")
        self.measure("claude", "22", "--requests", "2", "--estimated")
        out = self.cli("usage")[1]
        self.assertRegex(out, r"measured issue-22 claude: requests 2, tokens 5 \(estimated, "
                              r"entered \d{4}-")
        self.usage("--clear-measure", "claude", "--task", "22")
        self.assertNotIn("measured ", self.cli("usage")[1])
        code, out = self.cli("usage", "--measure", "claude", "--task", "22", "--apply")
        self.assertEqual(code, wf.REFUSED, out)  # nothing to enter

    def test_gate_refuses_a_crossed_soft_limit_and_counts_nothing(self):
        self.config(policy="gate", profiles={"eco": {"max_tokens": 5}})
        self.measure("codex", "22", "--tokens", "5")
        code, out = self.switch()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_tokens 5 crossed for codex (soft: 5 entered; policy gate)", out)
        self.assertEqual(self.launches(), 0)
        led = Path(self.env["AGENT_WORKFLOW_STATE_DIR"]) / "budget" / "ledgers"
        self.assertFalse(list(led.glob("*.json")) if led.exists() else [])
        code, out = self.switch("--approve-escalation")  # no bypass
        self.assertEqual(code, wf.REFUSED, out)

    def test_warn_launches_and_prints_the_warning(self):
        self.config(profiles={"eco": {"max_tokens": 5}})  # policy defaults to warn
        self.measure("codex", "22", "--tokens", "9", "--estimated")
        code, out = self.switch()
        self.assertEqual(code, 0, out)
        self.assertIn("budget warning: max_tokens 5 crossed for codex (estimated: 9 entered; "
                      "policy warn)", out)
        self.assertIn("  max_tokens: 5 (estimated: codex 9 entered; policy warn)", out)
        self.assertEqual(self.launches(), 1)

    def test_other_providers_measurement_does_not_trigger(self):
        self.config(policy="gate", profiles={"eco": {"max_tokens": 5, "max_cost": 2}})
        self.measure("claude", "22", "--tokens", "500")
        code, out = self.switch()
        self.assertEqual(code, 0, out)  # an unsupported limit is never gated
        self.assertIn("  max_tokens: 5 (unsupported: no measurement for codex; never checked)",
                      out)
        self.assertIn("  max_cost: 2 (unsupported: no measurement for codex; never checked)", out)

    def test_other_tasks_measurement_does_not_trigger(self):
        self.config(policy="gate", profiles={"eco": {"max_tokens": 5}})
        self.measure("codex", "23", "--tokens", "500")
        self.assertEqual(self.switch()[0], 0)

    def test_every_header_limit_line_carries_a_label(self):
        self.config(profiles={"eco": {"max_requests": 4, "max_tokens": 9, "max_cost": 1.5}})
        self.measure("codex", "22", "--tokens", "1")
        out = self.switch("--dry-run")[1]
        lines = [l for l in out.splitlines() if l.startswith("  max_") or
                 l.startswith("  concurrency") or l.startswith("  retries")
                 or l.startswith("  duration_min")]
        self.assertGreaterEqual(len(lines), 6, out)
        for line in lines:
            self.assertRegex(line, r"\((%s)\b" % "|".join(wf.wfbudget.LABELS), line)
        quota = [l for l in out.splitlines() if l.startswith("provider codex")]
        self.assertEqual(len(quota), 1)

    def test_old_files_behave_as_before(self):
        self.config(profiles={"eco": {"max_launches": 3}})
        out = self.switch("--dry-run")[1]
        self.assertIn("  max_launches: 3 (enforced)", out)
        self.assertNotIn("max_tokens", out)
        self.assertNotIn("budget warning", out)


class WorkflowPolicyTests(tw.Base):
    """`workflow run --apply` under a metered policy (the launch path T1 left uncovered)."""
    def setUp(self):
        super().setUp()
        self.log = self.tmp / "orca.log"
        exe = self.bin / "orca"
        exe.write_text(f'#!/bin/sh\n[ "$2" = installed ] && exit 1\n{tw.SHOW_OK}\n'
                       f'echo LAUNCH >> "{self.log}"\n'
                       'case "$*" in *--json*) echo \'{"ok": true, "result": {"outcome": '
                       '{"kind": "structured", "sessionId": "s-1"}}}\';; esac\n')
        exe.chmod(0o755)
        self.env["AGENT_WORKFLOW_STATE_DIR"] = str(self.tmp / "state")
        for v in ("AW_PROFILE", "ORCA_TERMINAL_HANDLE", "ORCA_AGENT_SESSION_ID"):
            self.env.pop(v, None)
        self.repo = self.tmp / "proj"
        self.repo.mkdir()
        tw.git(self.repo, "init", "-q", "-b", "main")
        tw.git(self.repo, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
               "commit", "-q", "--allow-empty", "-m", "init")
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)
        self.path = str(self.tmp / "wf.json")
        Path(self.path).write_text(json.dumps(tw.wf_data(tw.wf_task("a", provider="codex"))))

    def setup_policy(self, policy, provider="codex"):
        cfg = self.tmp / "budget.json"
        cfg.write_text(json.dumps({"policy": policy, "profiles": {"eco": {"max_tokens": 5}}}))
        self.env["AW_BUDGET_CONFIG"] = str(cfg)
        scope = "wf-" + re.sub(r"\W", "_", Path(self.path).stem)[:30] + "-" + hashlib.sha256(
            str(Path(self.path).resolve()).encode()).hexdigest()[:8]
        code, out = self.cli("usage", "--measure", provider, "--task", scope, "--tokens", "9",
                             "--apply")
        self.assertEqual(code, 0, out)

    def run_wf(self):
        with mock.patch.object(sys, "stdin", io.StringIO("done\n")):
            return self.cli("workflow", "run", self.path, "--apply")

    def test_gate_refuses_a_workflow_launch_and_counts_nothing(self):
        self.setup_policy("gate")
        code, out = self.run_wf()
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_tokens 5 crossed for codex (soft: 9 entered; policy gate)", out)
        self.assertFalse(self.log.exists())  # nothing launched
        led = Path(self.env["AGENT_WORKFLOW_STATE_DIR"]) / "budget" / "ledgers"
        self.assertEqual(list(led.glob("*.json")) if led.exists() else [], [])

    def test_gate_ignores_another_providers_measurement(self):
        self.setup_policy("gate", provider="claude")
        code, out = self.run_wf()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.log.read_text().splitlines()), 1)

    def test_warn_launches_and_prints_the_warning(self):
        self.setup_policy("warn")
        code, out = self.run_wf()
        self.assertEqual(code, 0, out)
        self.assertIn("budget warning: max_tokens 5 crossed for codex (soft: 9 entered; "
                      "policy warn)", out)
        self.assertEqual(len(self.log.read_text().splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
