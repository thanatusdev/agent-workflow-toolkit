"""Regression tests for the #64 review findings (prompt contracts, implicit role, result bytes)."""
from __future__ import annotations

import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402

wf, ws = tw.wf, tw.wf.wfspecialist


class PromptContractTests(tw.Base):
    def test_integration_merges_only_with_explicit_approval_and_never_into_main(self):
        for argv in (("start", "42", "--role", "integration", "--dry-run"),
                     ("prompt", "integration", "T-1")):
            out = self.cli(*argv)[1]
            self.assertIn("the task names it and says the human approved merging it", out)
            self.assertIn("never into main", out)
            self.assertNotIn("Merge the listed branches", out)
        t = tw.wf_task("a", role="integration")
        self.assertIn("says the human approved merging it", wf._task_prompt(t))

    def test_planner_may_write_only_the_task_record_or_listed_paths(self):
        t = tw.wf_task("p", role="planner", outputs=["docs/plan.md"])
        text = wf._task_prompt(t)
        self.assertIn("Write: docs/plan.md", text)
        self.assertIn("or to the paths your task lists under Write, and nowhere else", text)
        self.assertNotIn("task record only", text)

    def test_scout_is_not_told_to_write_a_handoff_file(self):
        for task in ("T-1", "42"):
            out = self.cli("prompt", "scout", task)[1]
            self.assertNotIn("HANDOFF", out)
            self.assertNotIn("## Handoff", out)
            self.assertIn("Report in your final message; write no file.", out)
        for r in ("verifier", "integration"):  # report-writing and write roles keep REPORT
            self.assertIn("Report with ", self.cli("prompt", r, "T-1")[1])


class ImplicitRoleTests(tw.RoutingBase):
    def test_start_without_role_reads_no_role_file_even_with_a_configured_role(self):
        self.put(self.gfile, {"roles": {"implementer": {"provider": "codex"}}})
        real = ws.load
        ws.load = lambda *a, **k: self.fail("role file read")
        self.addCleanup(setattr, ws, "load", real)
        code, out = self.cli("start", "57", "--dry-run")
        self.assertEqual(code, wf.OK, out)
        self.assertNotIn("Role: implementer.", out)
        ws.load = real
        code, out = self.cli("start", "57", "--role", "implementer", "--dry-run")
        self.assertIn("Role: implementer.", out)  # an explicit role still gets its brief


class ResultBytesTests(unittest.TestCase):
    def test_version_must_be_the_integer_one(self):
        c, body = ws.load("scout")
        for bad in (1.0, True, "1"):
            with self.assertRaisesRegex(ws.SpecialistError, "version: must be 1"):
                ws.validate({**c, "version": bad}, body, "roles/scout.md")

    def test_antigravity_note_names_the_executable(self):
        c, _ = ws.load("scout")
        self.assertIn("start agy yourself", ws.permission("antigravity", c)["note"])
        self.assertEqual({p: e for p, (e, _) in wf.wfgraph.providers.PROVIDERS.items()},
                         ws.EXECUTABLES)

    def test_bytes_are_bounded_and_decoded_before_parsing(self):
        with self.assertRaises(ws.SpecialistError):
            ws.load_result(b'{"a": "\xff"}')
        with self.assertRaises(ws.SpecialistError):
            ws.load_result(b" " * ((1 << 20) + 1))
        self.assertEqual(ws.load_result(b'{"a": 1}'), {"a": 1})


class RolesCheckBytesTests(tw.Base):
    def check(self, data):
        path = self.tmp / "r.json"
        path.write_bytes(data)
        return self.cli("roles", "check", "verifier", str(path))[0]

    def test_raw_invalid_utf8_and_crlf_padding_are_refused(self):
        self.assertEqual(self.check(b'{"verdict": "pass", "x": "\xff"}'), wf.REFUSED)
        self.assertEqual(self.check(b'{}' + b"\r\n" * ((1 << 20) // 2 + 1)), wf.REFUSED)


if __name__ == "__main__":
    unittest.main()
