import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import wfgraph  # noqa: E402
from wfgraph import verify  # noqa: E402


def task(i, deps=(), **kw):
    return {"id": i, "objective": "o", "depends_on": list(deps), **kw}


def data(*tasks):
    return {"version": 1, "tasks": list(tasks)}


def fake(codes):
    calls = []

    def run(argv, cwd=None):
        calls.append(argv)
        return {"argv": argv, "exit_code": codes.get(argv[1], 0), "output": "out"}
    run.calls = calls
    return run


def finding(file="a.py", line=3, sev="P1", scenario="crashes on empty input", ev="trace"):
    return {"file": file, "line": line, "severity": sev, "evidence": ev,
            "failure_scenario": scenario}


class CompleteTests(unittest.TestCase):
    T = task("a", validation=[["python3", "ok"], ["python3", "bad"]])

    def test_passes_only_when_all_validation_passes_and_results_are_recorded(self):
        r = verify.complete(task("a", validation=[["python3", "ok"]]),
                            {"success": True, "commit": "abcdef1"}, "abcdef1234", fake({}))
        self.assertTrue(r["ok"])
        self.assertEqual(r["results"][0]["exit_code"], 0)

    def test_failed_validation_fails_the_task_despite_a_success_report(self):
        r = verify.complete(self.T, {"success": True, "commit": "abcdef1"}, "abcdef1", fake({"bad": 1}))
        self.assertFalse(r["ok"])
        self.assertEqual([x["exit_code"] for x in r["results"]], [0, 1])
        self.assertIn("validation failed", r["reasons"][0])

    def test_wrong_commit_is_failed_without_running_checks(self):
        run = fake({})
        r = verify.complete(self.T, {"success": True, "commit": "1111111"}, "2222222", run)
        self.assertFalse(r["ok"])
        self.assertEqual(run.calls, [])
        self.assertIn("not the branch head", r["reasons"][0])

    def test_missing_or_short_commit_fails(self):
        for c in (None, "", "abc"):
            t = task("a", files=["x.py"])  # a task that owns files must report its commit
            self.assertFalse(verify.complete(t, {"success": True, "commit": c}, "abcdef1")["ok"])

    def test_run_command_real_exit_code_bounded_output_and_allowlist(self):
        r = verify.run_command(["python3", "-c", "import sys;print('x'*9000);sys.exit(3)"])
        self.assertEqual(r["exit_code"], 3)
        self.assertLessEqual(len(r["output"]), verify.MAX_OUTPUT)
        with self.assertRaises(ValueError):
            verify.run_command(["sh", "-c", "true"])


class ReviewRound1Tests(unittest.TestCase):
    def test_a_malformed_longer_commit_is_not_the_head(self):
        head = "a" * 40
        self.assertIsNotNone(verify.check_commit(head + "0", head))
        self.assertIsNone(verify.check_commit(head[:9], head))
        self.assertIsNotNone(verify.check_commit("zzzzzzz", head))

    def test_findings_in_other_scripts_do_not_collapse(self):
        m = verify.merge_findings({"r": [finding(scenario="空输入时崩溃"),
                                         finding(scenario="无法打开只读文件")]})
        self.assertEqual(len(m), 2)

    def test_invalidate_refuses_a_held_task(self):
        s = wfgraph.Scheduler(data(task("a"), task("b", ["a"])), 1)
        s.start("a"); s.finish("a", True); s.start("b")
        s.held.add("b"); s.finish("b", False, retry=False)
        with self.assertRaises(ValueError):
            s.invalidate(["a"])
        self.assertEqual(s.status["b"], "failed")

    def test_output_is_streamed_and_bounded_and_a_timeout_is_not_a_pass(self):
        r = verify.run_command(["python3", "-c", "print('y'*5_000_000)"])
        self.assertEqual(r["exit_code"], 0)
        self.assertLessEqual(len(r["output"]), verify.MAX_OUTPUT)
        r = verify.run_command(["python3", "-c", "import time;time.sleep(30)"], timeout=1)
        self.assertIsNone(r["exit_code"])
        self.assertIn("timed out", r["output"])


class ReviewRound2Tests(unittest.TestCase):
    def test_dedupe_keeps_dotted_and_plain_paths_apart(self):
        m = verify.merge_findings({"r1": [finding(file=".github/config.yml")],
                                   "r2": [finding(file="github/config.yml")]})
        self.assertEqual(len(m), 2)
        self.assertEqual(len(verify.merge_findings({"r1": [finding(file="./a.py")],
                                                     "r2": [finding(file="a.py")]})), 1)

    def test_a_child_holding_the_pipe_cannot_outlive_the_timeout(self):
        import time
        code = "import subprocess,sys;subprocess.Popen([sys.executable,'-c','import time;time.sleep(5)']);" \
               "import time;time.sleep(5)"
        t = time.time()
        r = verify.run_command(["python3", "-c", code], timeout=1)
        self.assertLess(time.time() - t, 3)
        self.assertIsNone(r["exit_code"])

    def test_an_auditor_without_outputs_is_refused(self):
        self.assertTrue(wfgraph.validate(data(task("a", role="auditor"))))


class FindingTests(unittest.TestCase):
    def test_equivalent_findings_merge_with_highest_severity(self):
        m = verify.merge_findings({"r1": [finding(sev="P2", line=3)],
                                   "r2": [finding(sev="P0", line=9, scenario="Crashes on empty input!")]})
        self.assertEqual(len(m), 1)
        self.assertEqual((m[0]["severity"], m[0]["reported_by"], m[0]["status"]),
                         ("P0", ["r1", "r2"], "unverified"))

    def test_different_scenarios_stay_separate_and_bad_findings_are_refused(self):
        self.assertEqual(len(verify.merge_findings({"r": [finding(), finding(scenario="leaks a handle")]})), 2)
        with self.assertRaises(ValueError):
            verify.merge_findings({"r": [finding(ev="")]})

    def test_confirmed_needs_a_verifier_result(self):
        f = verify.merge_findings({"r1": [finding()]})[0]
        self.assertEqual(verify.reconcile(f, {})["status"], "unverified")
        self.assertEqual(verify.reconcile(f, {"v": "confirmed"})["status"], "confirmed")
        self.assertEqual(verify.reconcile(f, {"v": "refuted"})["status"], "refuted")
        self.assertEqual(verify.reconcile(f, {"r1": "confirmed"})["status"], "unverified")  # self-verdict

    def test_conflicting_verdicts_stay_unverified_and_flagged(self):
        f = verify.merge_findings({"r1": [finding()]})[0]
        r = verify.reconcile(f, {"v1": "confirmed", "v2": "refuted"})
        self.assertEqual((r["status"], r["conflict"]), ("unverified", True))
        with self.assertRaises(ValueError):
            verify.reconcile(f, {"v1": "maybe"})


class ReExecutionTests(unittest.TestCase):
    def finished(self):
        s = wfgraph.Scheduler(data(task("a"), task("b", ["a"]), task("c", ["b"]), task("x")), 4)
        for _ in range(3):
            for t in s.ready():
                s.start(t)
                s.finish(t, True)
        return s

    def test_changed_upstream_reruns_only_its_dependents(self):
        s = self.finished()
        self.assertEqual(s.invalidate(["a"]), ["b", "c"])
        self.assertEqual((s.status["a"], s.status["x"]), ("done", "done"))
        self.assertEqual(s.ready(), ["b"])
        s.start("b"); s.finish("b", True)
        self.assertEqual(s.ready(), ["c"])

    def test_invalidate_refuses_running_and_unknown(self):
        s = wfgraph.Scheduler(data(task("a"), task("b", ["a"])), 2)
        s.start("a"); s.finish("a", True); s.start("b")
        with self.assertRaises(ValueError):
            s.invalidate(["a"])
        with self.assertRaises(ValueError):
            s.invalidate(["zz"])

    def test_review_only_for_high_risk_and_schema_accepts_risk_and_auditor(self):
        self.assertFalse(verify.review_required(task("a")))
        self.assertFalse(verify.review_required(task("a", risk="low")))
        self.assertTrue(verify.review_required(task("a", risk="high")))
        self.assertEqual(wfgraph.validate(data(task("a", risk="high", role="auditor", outputs=["f.json"]))), [])
        self.assertTrue(wfgraph.validate(data(task("a", risk="huge"))))


if __name__ == "__main__":
    unittest.main()
