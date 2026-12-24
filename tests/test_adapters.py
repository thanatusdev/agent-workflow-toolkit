"""Tests for the adapter contract in scripts/wfgraph/providers.py (built-in registration)."""
import itertools
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
from wfgraph import providers as p  # noqa: E402
sys.path.insert(0, os.path.dirname(__file__))
import test_workflow as tw  # noqa: E402

wf = tw.wf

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


GOOD = {"version": 1, "adapters": {"qwen": {
    "executable": "qwen", "orca_agent": "qwen",
    "capabilities": {"launch": "supported", "model": "unavailable", "resume": "manual"},
    "result": "orca-json"}}}


def adapters(**over):
    spec = json.loads(json.dumps(GOOD["adapters"]["qwen"]))
    spec.update(over)
    return {"version": 1, "adapters": {"qwen": spec}}


class ValidateTests(unittest.TestCase):
    def bad(self, doc, text=None):
        with self.assertRaises(ValueError) as cm:
            p.validate_adapters(doc, "/x/adapters.json")
        self.assertIn("/x/adapters.json", str(cm.exception))
        if text:
            self.assertIn(text, str(cm.exception))

    def test_valid(self):
        self.assertEqual(list(p.validate_adapters(GOOD, "f")), ["qwen"])

    def test_refusals(self):
        self.bad({"version": 2, "adapters": {}}, "version")
        self.bad({"version": 1, "adapters": {}, "x": 1}, "unknown key")
        self.bad({"version": 1, "adapters": {f"a{i}": GOOD["adapters"]["qwen"]
                                             for i in range(17)}}, "at most 16")
        for name in ("claude", "Bad", "1a", "a b", "x" * 33):
            self.bad({"version": 1, "adapters": {name: GOOD["adapters"]["qwen"]}})
        for exe in ("a/b", "a b", "a\nb", "", "x" * 65, 3):
            self.bad(adapters(executable=exe), "executable")
        self.bad(adapters(orca_agent="a/b"), "orca_agent")
        self.bad(adapters(capabilities={"resume": "supported"}), "launch, model and effort")
        self.bad(adapters(capabilities={"bogus": "manual"}), "unknown capability")
        self.bad(adapters(capabilities={"launch": "great"}), "level")
        self.bad(adapters(result="python"), "orca-json")
        self.bad(adapters(extra=1), "unknown key")
        with self.assertRaises(ValueError):
            p.validate_adapters(GOOD, "f", reserved=("qwen",))

    def test_custom_adapter_notes_are_fixed_text(self):
        a = p.custom_adapter("qwen", GOOD["adapters"]["qwen"], "global", "/c/adapters.json")
        self.assertEqual(a.capabilities["launch"], ("supported", "declared in /c/adapters.json"))
        self.assertEqual(a.capabilities["usage"],
                         ("unavailable", "not declared in /c/adapters.json"))
        self.assertEqual(set(a.capabilities), set(p.CAPABILITIES))
        self.assertNotIn("qwen", p.PROVIDERS)

    def test_invalid_name_is_not_repeated_and_newline_refused(self):
        for name in ("Bad-sk-secret0123456789", "qwen\n"):
            doc = {"version": 1, "adapters": {name: {"executable": "q", "orca_agent": "q"}}}
            with self.assertRaises(ValueError) as cm:
                p.validate_adapters(doc, "f")
            self.assertNotIn("secret0123", str(cm.exception))
        doc = {"version": 1, "adapters": {"qwen": {"executable": "q\n", "orca_agent": "q"}}}
        with self.assertRaises(ValueError):
            p.validate_adapters(doc, "f")


class CliTests(tw.RoutingBase):
    def setUp(self):
        super().setUp()
        self.gad = self.home / ".config" / "agent-workflow" / "adapters.json"
        self.pad = self.repo / ".agent-workflow" / "adapters.json"
        self.env["XDG_CONFIG_HOME"] = str(self.home / ".config")
        for exe in ("qwen",):
            (self.bin / exe).write_text("#!/bin/sh\nexit 0\n")
            (self.bin / exe).chmod(0o755)

    def orca(self, listed):
        agents = ", ".join(f'{{"id": "{a}"}}' for a in listed)
        (self.bin / "orca").write_text(
            f"#!/bin/sh\nprintf '%s' '{{\"ok\": true, \"result\": {{\"agents\": [{agents}]}}}}'\n")
        (self.bin / "orca").chmod(0o755)

    def report(self):
        code, out = self.cli("doctor", "--json")
        return code, json.loads(out)

    def test_global_and_project_adapters_in_doctor(self):
        self.orca(["qwen", "claude", "mine"])
        self.put(self.gad, GOOD)
        self.put(self.pad, {"version": 1, "adapters": {"mine": {
            "executable": "mine", "orca_agent": "mine",
            "capabilities": {"launch": "supported"}}}})
        code, doc = self.report()
        self.assertEqual(code, 0)
        cp = doc["custom_providers"]
        self.assertEqual((cp["qwen"]["source"], cp["mine"]["source"]), ("global", "project"))
        self.assertEqual(cp["qwen"]["config"], str(self.gad))
        self.assertEqual(cp["qwen"]["capabilities"]["launch"]["level"], "supported")
        self.assertEqual(cp["qwen"]["capabilities"]["model"]["level"], "unavailable")
        self.assertEqual(cp["qwen"]["capabilities"]["resume"]["level"], "manual")
        self.assertEqual(cp["qwen"]["capabilities"]["usage"]["level"], "unavailable")
        self.assertIn("not declared", cp["qwen"]["capabilities"]["usage"]["note"])
        self.assertEqual(cp["mine"]["installed"], False)
        self.assertTrue(all(v["level"] == "unavailable" for c, v in cp["mine"]["capabilities"].items()
                            if c not in p.ORCA_BOUND))
        self.assertEqual(doc["adapter_errors"], [])
        self.assertEqual(set(doc["providers"]), set(p.PROVIDERS))
        self.assertEqual(set(doc["providers"]["claude"]),
                         {"installed", "orca_listed", "executable", "path", "orca_agent",
                          "capabilities"})
        out = self.cli("doctor")[1]
        self.assertIn("qwen (custom, global):", out)
        self.assertIn("mine (custom, project):", out)

    def test_orca_not_listing_makes_orca_bound_unavailable(self):
        self.orca(["claude"])
        self.put(self.gad, adapters(capabilities={"launch": "supported", "model": "supported",
                                                  "effort": "supported", "resume": "manual"}))
        caps = self.report()[1]["custom_providers"]["qwen"]["capabilities"]
        for c in ("launch", "model", "effort"):
            self.assertEqual(caps[c]["level"], "unavailable")
        self.assertEqual(caps["resume"]["level"], "manual")

    def test_cli_missing_without_orca_makes_everything_unavailable(self):
        self.put(self.gad, adapters(executable="absent"))
        caps = self.report()[1]["custom_providers"]["qwen"]["capabilities"]
        self.assertTrue(all(v["level"] == "unavailable" for v in caps.values()))
        self.assertEqual(caps["launch"]["note"], "absent is not on PATH")

    def test_no_adapters_file_means_empty_keys(self):
        code, doc = self.report()
        self.assertEqual((code, doc["custom_providers"], doc["adapter_errors"]), (0, {}, []))

    def test_invalid_file_exits_2_and_keeps_builtins(self):
        for raw in ('{"version": 2, "adapters": {}}', '{"version": 1, "version": 1}', "NaN",
                    "x" * 70000, '{"version": 1, "adapters": {"qwen": {"executable": "a b",'
                    '"orca_agent": "q"}}}'):
            with self.subTest(raw=raw[:30]):
                self.put(self.gad, raw)
                code, doc = self.report()
                self.assertEqual(code, wf.REFUSED)
                self.assertEqual(len(doc["adapter_errors"]), 1)
                self.assertIn(str(self.gad), doc["adapter_errors"][0])
                self.assertEqual(set(doc["providers"]), set(p.PROVIDERS))
                self.assertEqual(self.cli("doctor")[0], wf.REFUSED)

    def test_non_regular_and_dangling_symlink(self):
        self.gad.parent.mkdir(parents=True, exist_ok=True)
        self.gad.mkdir()
        self.assertEqual(self.report()[0], wf.REFUSED)
        self.gad.rmdir()
        self.gad.symlink_to(self.tmp / "missing.json")
        code, doc = self.report()
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("symlink", doc["adapter_errors"][0])

    def test_cross_layer_and_builtin_collisions(self):
        self.put(self.gad, GOOD)
        self.put(self.pad, GOOD)  # the project reuses a global name
        code, doc = self.report()
        self.assertEqual(code, wf.REFUSED)
        self.assertEqual(doc["custom_providers"]["qwen"]["source"], "global")
        self.assertIn(str(self.pad), doc["adapter_errors"][0])
        self.pad.unlink()
        self.put(self.gad, {"version": 1, "adapters": {"codex": GOOD["adapters"]["qwen"]}})
        self.assertEqual(self.report()[0], wf.REFUSED)

    def test_builtin_launch_never_opens_adapters_json(self):
        self.put(self.gad, "not json")
        code, out = self.cli("start", "t", "codex", "--dry-run", "do it")
        self.assertEqual(code, wf.OK, out)

    def test_custom_agent_drops_undeclared_model(self):
        self.put(self.gad, GOOD)
        code, out = self.cli("start", "t", "qwen", "--model", "m", "--dry-run", "do it")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("model m not passed", out)
        self.assertNotIn("--model", out.split("orca agent launch", 1)[-1])

    def test_unknown_agent_without_adapter_keeps_flags(self):
        code, out = self.cli("start", "t", "qwen", "--model", "m", "--effort", "high",
                             "--dry-run", "do it")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("--model m", out)
        self.assertNotIn("not passed", out)

    def test_custom_agent_with_broken_file_is_refused(self):
        self.put(self.gad, "not json")
        code, out = self.cli("start", "t", "qwen", "--dry-run", "do it")
        self.assertEqual(code, wf.REFUSED)


if __name__ == "__main__":
    unittest.main()
