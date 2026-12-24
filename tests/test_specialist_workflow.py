"""Specialist roles in workflow graphs: validation, prompt, launch note, depth (P4 of #64)."""
from __future__ import annotations

import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402
import test_budget_depth as tbd  # noqa: E402

_Depth = tbd.WorkflowDepthTests  # noqa: E305

wf, ws = tw.wf, tw.wf.wfspecialist
graph = wf.wfgraph.graph
NEW = ("scout", "verifier", "security-reviewer", "integration")


def errors(*tasks):
    return graph.validate(tw.wf_data(*tasks))


class GraphTests(unittest.TestCase):
    def test_read_only_roles_match_the_catalog_and_new_roles_are_known(self):
        self.assertEqual(tuple(graph.READ_ONLY_ROLES), tuple(ws.READ_ONLY))
        for r in ws.BUILTIN:
            self.assertIn(r, graph.ROLES)

    def test_read_only_roles_cannot_own_files(self):
        for r in ws.READ_ONLY:
            errs = errors(tw.wf_task("a", role=r, files=["a.py"]))
            self.assertTrue(any(f"role {r} is read-only and cannot own files" in e
                                for e in errs), (r, errs))
            self.assertEqual(errors(tw.wf_task("a", role=r, outputs=["r.md"])), [], r)

    def test_write_roles_may_own_files(self):
        for r in ("implementer", "integration"):
            self.assertEqual(errors(tw.wf_task("a", role=r, files=["a.py"])), [], r)


class DispatchTests(tw.Base):
    def test_kind_and_budget_tables(self):
        want = {"scout": ("docs", "planner"), "verifier": ("review", "reviewer"),
                "security-reviewer": ("review", "reviewer"),
                "integration": ("feature", "reconciler")}
        for r, (kind, budget) in want.items():
            self.assertEqual(wf.ROLE_KINDS[r], kind)
            self.assertEqual(wf.TASK_BUDGET_ROLES[r], budget)

    def test_prompt_ends_with_the_brief_and_keeps_the_task_only_rule(self):
        a = tw.wf_task("a", outputs=["a.out"], objective="SECRET-A")
        for r in ws.BUILTIN:
            t = tw.wf_task("b", ["a"], role=r, objective="do b")
            text = wf._task_prompt(t, {"a": a, "b": t})
            c, body = ws.load(r)
            self.assertTrue(text.startswith(wf.WORKER_HEAD + "\n"), r)
            self.assertTrue(text.endswith(ws.brief(c, body)), r)
            self.assertNotIn("SECRET-A", text)

    def test_non_specialist_roles_read_no_role_file(self):
        real = ws.load
        ws.load = lambda *a, **k: self.fail("role file read")
        self.addCleanup(setattr, ws, "load", real)
        for r in ("reconciler", "docs", "auditor", None):
            t = tw.wf_task("a", **({"role": r} if r else {}))
            wf._task_prompt(t)
            wf._task_launch(t, None)

    def test_launch_notes_read_only_as_advisory(self):
        t = tw.wf_task("a", role="verifier", provider="claude")
        launch = wf._task_launch(t, None)
        self.assertTrue(any("verifier is read-only: advisory" in n for n in launch["notes"]),
                        launch["notes"])
        self.assertNotIn("--permission-mode", " ".join(launch["cmd"]).split("--prompt")[0])
        self.assertEqual(launch["role"], "reviewer")
        t = tw.wf_task("a", role="integration", provider="claude")
        self.assertFalse(any("read-only" in n for n in wf._task_launch(t, None)["notes"]))

    def test_a_broken_role_file_refuses(self):
        real = ws.load
        empty = Path(self.tmp) / "roles"
        empty.mkdir()
        ws.load = lambda name, root=empty: real(name, root)
        self.addCleanup(setattr, ws, "load", real)
        with self.assertRaises(wf.Refused):
            wf._task_prompt(tw.wf_task("a", role="scout"))


class WorkflowDepth(_Depth):
    def _cap(self):
        state = Path(self.env["AGENT_WORKFLOW_STATE_DIR"]) / "budget"
        state.mkdir(parents=True)
        (state / "sessions.json").write_text(json.dumps({"version": 1, "sessions": {
            "s-1": {"depth": 3, "at": time.time()}}}))
        self.env["ORCA_AGENT_SESSION_ID"] = "s-1"
        p = self.tmp / "wf.json"
        p.write_text(json.dumps(tw.wf_data(tw.wf_task("a", role="verifier", provider="codex"))))
        code, out = self.run_wf(str(p))
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_depth 3 reached", out)
        self.assertFalse(self.log.exists())


# the inherited depth tests run once, in WorkflowDepthTests itself
for _n in [n for n in dir(_Depth) if n.startswith("test_")]:
    setattr(WorkflowDepth, _n, None)
del _n, _Depth
WorkflowDepth.test_a_specialist_task_at_the_cap_launches_nothing = \
    WorkflowDepth.__dict__["_cap"]

if __name__ == "__main__":
    unittest.main()
