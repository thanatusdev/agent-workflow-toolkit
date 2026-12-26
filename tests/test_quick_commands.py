"""Orca Quick Command templates (issue #70): schema, parse against the real `aw` parser, safety."""
from __future__ import annotations

import json
import re
import shlex
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import workflow as wf  # noqa: E402

FILE = ROOT / "templates" / "orca-quick-commands.json"
KEYS = {"id", "label", "action", "command", "appendEnter", "scope"}
EXPECTED = {("status", None), ("sessions", None), ("route", None), ("usage", None),
            ("report", None), ("workflow", "plan"), ("workflow", "run"), ("workflow", "resume")}


class QuickCommandTests(unittest.TestCase):
    def setUp(self):
        self.cmds = json.loads(FILE.read_text(encoding="utf-8"))

    def test_schema(self):
        self.assertIsInstance(self.cmds, list)
        for c in self.cmds:
            self.assertEqual(set(c), KEYS)
            self.assertEqual(c["action"], "terminal-command")
            self.assertIs(type(c["appendEnter"]), bool)
            self.assertEqual(c["scope"], {"type": "global"})
            self.assertRegex(c["id"], r"aw-[a-z0-9-]+\Z")
            self.assertLessEqual(len(c["id"]), 80)
            self.assertLessEqual(len(c["label"]), 80)
            cmd = c["command"]
            self.assertLessEqual(len(cmd), 80)
            self.assertRegex(cmd, r"[ -~]+\Z")
            self.assertFalse(re.search(r"[;|&$`<>()]", cmd))
            self.assertEqual(cmd, cmd.strip())
        for k in ("id", "label"):
            vals = [c[k] for c in self.cmds]
            self.assertEqual(len(vals), len(set(vals)))

    def parsed(self, c):
        words = shlex.split(c["command"])
        self.assertEqual(words[0], "aw")
        words = words[1:] + ([] if c["appendEnter"] else ["workflow.json"])  # the user types it
        ns, extra = wf.build_parser().parse_known_args(words)
        self.assertEqual(extra, [], c["command"])
        return ns

    def test_parse_and_safe_by_default(self):
        for c in self.cmds:
            ns = self.parsed(c)
            for flag in ("apply", "live", "force", "check_github"):
                self.assertFalse(getattr(ns, flag, False), (c["command"], flag))

    def test_insert_only_commands_need_a_file(self):
        for c in self.cmds:
            if c["command"].startswith("aw workflow"):
                self.assertFalse(c["appendEnter"])
            else:
                self.assertTrue(c["appendEnter"])

    def test_coverage_equals_the_issue_list(self):
        got = set()
        for c in self.cmds:
            ns = self.parsed(c)
            got.add((ns.cmd, getattr(ns, "wf_cmd", None)))
            if ns.cmd == "report":
                self.assertTrue(ns.weekly)
        self.assertEqual(got, EXPECTED)
        self.assertEqual(len(self.cmds), len(EXPECTED))

    def test_every_command_is_in_the_readme_table(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for c in self.cmds:
            self.assertIn(f"| {c['label']} | `{c['command']}` |", readme)

    def test_not_copied_by_bootstrap(self):
        self.assertNotIn("orca-quick-commands", (ROOT / "scripts" / "workflow.py").read_text())


if __name__ == "__main__":
    unittest.main()
