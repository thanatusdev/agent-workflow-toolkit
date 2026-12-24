"""Tests for the adapter contract in scripts/wfgraph/providers.py (built-in registration)."""
import itertools
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
from wfgraph import providers as p  # noqa: E402

with open(os.path.join(os.path.dirname(__file__), "adapters_golden.json")) as _f:
    GOLDEN = json.load(_f)  # generated once from main's code (cf6cccf)


class BuiltinTests(unittest.TestCase):
    def test_builtins_exact(self):
        self.assertEqual(list(p.BUILTINS), ["claude", "codex", "antigravity", "gemini"])
        for name, a in p.BUILTINS.items():
            self.assertEqual((a.name, a.source, a.result), (name, "built-in", "orca-json"))
            self.assertIn(a.result, p.PARSERS)
            self.assertEqual(set(a.capabilities), set(p.CAPABILITIES))

    def test_derived_views_match_golden(self):
        self.assertEqual({k: list(v) for k, v in p.PROVIDERS.items()}, GOLDEN["PROVIDERS"])
        self.assertEqual(list(p.MODEL_PROVIDERS), GOLDEN["MODEL"])
        self.assertEqual(list(p.EFFORT_PROVIDERS), GOLDEN["EFFORT"])
        for name, a in p.BUILTINS.items():
            self.assertEqual((a.executable, a.orca_id), tuple(p.PROVIDERS[name]))
            self.assertIs(a.capabilities, p.TABLE[name])

    def test_describe_matches_golden(self):
        for name, cli, listed in itertools.product(p.PROVIDERS, (True, False), (True, False, None)):
            with self.subTest(name=name, cli=cli, listed=listed):
                self.assertEqual(p.describe(name, cli, listed),
                                 GOLDEN["describe"][f"{name}|{cli}|{listed}"])

    def test_describe_unknown(self):
        with self.assertRaises(ValueError):
            p.describe("nope", True, True)

    def test_launch_options(self):
        self.assertEqual(p.launch_options("codex", "m", "high"), ("m", "high", []))
        m, e, notes = p.launch_options("gemini", "m", "high")
        self.assertEqual((m, e, len(notes)), (None, None, 2))
        self.assertIn("model m not passed", notes[0])
        self.assertIn("effort high not passed", notes[1])
        self.assertEqual(p.launch_options("qwen", "m", "high"), ("m", "high", []))
        self.assertEqual(p.BUILTINS["gemini"].launch_options("m", None)[:2], (None, None))


if __name__ == "__main__":
    unittest.main()
