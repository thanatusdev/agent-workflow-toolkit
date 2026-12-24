"""Specialist roles on the shortcut launch paths: prompt, start --role, review (P3 of #64)."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402
from test_budget_depth import DepthCliTests  # noqa: E402

wf, ws = tw.wf, tw.wf.wfspecialist
NEW = tuple(n for n in ws.BUILTIN if n not in ("planner", "implementer", "reviewer"))


class PromptTests(tw.Base):
    def test_every_specialist_prompt_ends_with_its_brief(self):
        for name in ws.BUILTIN:
            code, out = self.cli("prompt", name, "T-1")
            self.assertEqual(code, wf.OK, out)
            c, body = ws.load(name)
            self.assertTrue(out.rstrip("\n").endswith(ws.brief(c, body)), name)
            self.assertNotRegex(out, r"<(ID|TASK|REPORT)>")

    def test_new_roles_get_the_one_line_head(self):
        for name in NEW:
            out = self.cli("prompt", name, "42")[1]
            self.assertTrue(out.startswith("Task #42. Read AGENTS.md and the task record, "
                                           "GitHub issue #42"), name)

    def test_multi_agent_prompts_keep_their_text_before_the_brief(self):
        for name in ("planner", "implementer", "reviewer"):
            out = self.cli("prompt", name, "T-1")[1]
            plain = wf.fill_prompt(wf.launch_prompts()[name], "T-1")
            self.assertTrue(out.startswith(plain + "\n\nRole: " + name), name)

    def test_takeover_is_unchanged_and_unknown_role_lists_names(self):
        out = self.cli("prompt", "takeover", "T-1")[1]
        self.assertNotIn("Role: ", out)
        code, out = self.cli("prompt", "nope", "T-1")
        self.assertEqual(code, wf.REFUSED)
        for name in ("takeover", "scout", "security-reviewer"):
            self.assertIn(name, out)

    def test_exactly_one_role_file_is_loaded(self):
        calls = []
        real = ws.load
        ws.load = lambda name, *a, **k: (calls.append(name), real(name, *a, **k))[1]
        self.addCleanup(setattr, ws, "load", real)
        self.cli("prompt", "scout", "T-1")
        self.assertEqual(calls, ["scout"])
        del calls[:]
        self.cli("prompt", "takeover", "T-1")
        self.assertEqual(calls, [])

    def test_a_broken_role_file_refuses(self):
        real = ws.load
        empty = Path(self.tmp) / "roles"
        empty.mkdir()
        ws.load = lambda name, root=empty: real(name, root)
        self.addCleanup(setattr, ws, "load", real)
        code, out = self.cli("prompt", "scout", "T-1")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("roles/scout.md", out)


class LaunchTests(DepthCliTests):
    @staticmethod
    def orca_line(out):  # the printed orca command, which must carry no permission flag
        return out[out.index("$ orca"):].split("--prompt")[0]

    def test_start_scout_dry_run_is_advisory_with_no_permission_flag(self):
        code, out = self.cli("start", "42", "--role", "scout", "--agent", "claude", "--dry-run")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("note: scout is read-only: advisory (orca passes no CLI permission flag); "
                      "to enforce, start claude yourself with --permission-mode plan", out)
        self.assertIn("Role: scout.", out)
        self.assertNotIn("--permission-mode", self.orca_line(out))

    def test_start_routes_by_model_role_and_gemini_is_unavailable(self):
        code, out = self.cli("start", "42", "--role", "security-reviewer", "--dry-run")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("Route role reviewer ", out)
        code, out = self.cli("start", "42", "--role", "integration", "--dry-run")
        self.assertIn("Route role reconciler ", out)
        self.assertNotIn("note: integration", out)  # a write role has no note
        code, out = self.cli("start", "42", "--role", "verifier", "--agent", "gemini",
                             "--dry-run")
        self.assertIn("verifier is read-only: unavailable for gemini", out)

    def test_start_without_a_specialist_role_is_unchanged(self):
        out = self.cli("start", "42", "--role", "smol", "--dry-run")[1]
        self.assertNotIn("Role: ", out)
        out = self.cli("start", "42", "codex", "--dry-run")[1]
        self.assertNotIn("Role: ", out)
        code, out = self.cli("start", "42", "--kind", "plan", "--dry-run")
        self.assertEqual(code, wf.OK, out)
        self.assertNotIn("Role: ", out)

    def test_review_dry_run_appends_the_reviewer_brief_and_note(self):
        self.handed_off("22")
        code, out = self.cli("review", "22", "codex", "--dry-run")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("Role: reviewer.", out)
        self.assertIn("note: reviewer is read-only: advisory", out)
        self.assertNotIn("--sandbox", self.orca_line(out))

    def test_start_at_the_cap_is_refused_and_launches_nothing(self):
        self.index(**{"s-1": 3})
        self.env["ORCA_AGENT_SESSION_ID"] = "s-1"
        code, out = self.cli("start", "42", "--role", "security-reviewer", "--agent", "codex")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_depth 3 reached", out)
        self.assertEqual(self.launches(), 0)

    def test_review_at_the_cap_is_refused_and_launches_nothing(self):
        self.handed_off("22")
        self.index(**{"s-1": 3})
        self.env["ORCA_AGENT_SESSION_ID"] = "s-1"
        code, out = self.cli("review", "22", "codex")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_depth 3 reached", out)
        self.assertEqual(self.launches(), 0)
        led = self.state / "ledgers"
        self.assertFalse(list(led.glob("*.json")) if led.exists() else [])

    def test_a_broken_role_file_launches_and_charges_nothing(self):
        real = ws.load
        empty = Path(self.tmp) / "roles"
        empty.mkdir()
        ws.load = lambda name, root=empty: real(name, root)
        self.addCleanup(setattr, ws, "load", real)
        self.handed_off("22")
        for argv in (("start", "42", "--role", "scout", "--agent", "codex"),
                     ("review", "22", "codex")):
            code, out = self.cli(*argv)
            self.assertEqual(code, wf.REFUSED, argv)
            self.assertIn("roles/", out)
        self.assertEqual(self.launches(), 0)
        led = self.state / "ledgers"
        self.assertFalse(list(led.glob("*.json")) if led.exists() else [])


# the inherited depth tests run once, in DepthCliTests itself
for _n in [n for n in dir(DepthCliTests) if n.startswith("test_")]:
    setattr(LaunchTests, _n, None)
del _n

if __name__ == "__main__":
    unittest.main()
