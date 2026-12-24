"""Tests for scripts/wfspecialist.py and the roles/ files (P1 of #64)."""
import contextlib
import copy
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import wfroles  # noqa: E402
import wfspecialist as ws  # noqa: E402
from wfgraph import providers  # noqa: E402
import workflow as wf  # noqa: E402


def sample(spec):
    """A valid value for an output spec."""
    if spec == "string":
        return "x"
    if spec == "int":
        return 1
    if spec == "bool":
        return True
    if spec == "strings":
        return ["x"]
    if isinstance(spec, list):
        return spec[0]
    return [{k: sample(v) for k, v in spec["items"].items()}]


def payload(contract):
    return {k: sample(v) for k, v in contract["output"].items()}


class Mutate(unittest.TestCase):
    def setUp(self):
        self.c, self.body = ws.load("scout")
        self.where = "roles/scout.md"

    def errs(self, c=None, body=None):
        return ws._problems(c if c is not None else self.c,
                            self.body if body is None else body, self.where)

    def test_valid_has_no_problems(self):
        self.assertEqual(self.errs(), [])

    def test_missing_and_unknown_keys(self):
        for key in ws.KEYS:
            c = copy.deepcopy(self.c)
            del c[key]
            self.assertIn(f"{self.where}: {key}: missing", self.errs(c))
        c = dict(self.c, extra=1)
        self.assertIn(f"{self.where}: extra: unknown key", self.errs(c))

    def test_wrong_values(self):
        cases = {
            "name": "other", "version": 2, "purpose": "x" * 201, "model_role": "nope",
            "budget_role": "retry", "effort": "max", "permissions": "rw",
            "scope": {"read": "repo", "write": "everything"},
            "budget": {"context_tokens": 0, "launches": 0},
            "output": {}, "done_when": [],
        }
        for key, bad in cases.items():
            c = dict(self.c, **{key: bad})
            self.assertTrue(any(f": {key}" in e for e in self.errs(c)), key)

    def test_version_bool_and_budget_bool_refused(self):
        self.assertTrue(self.errs(dict(self.c, version=True)))
        self.assertTrue(self.errs(dict(self.c, budget={"context_tokens": True, "launches": 0})))

    def test_permissions_must_match_read_only_set(self):
        self.assertTrue(any("permissions" in e for e in self.errs(dict(self.c, permissions="write"))))
        c, body = ws.load("implementer")
        errs = ws._problems(dict(c, permissions="read-only"), body, "roles/implementer.md")
        self.assertTrue(any("permissions" in e for e in errs))

    def test_read_only_cannot_write_owned(self):
        c = dict(self.c, scope={"read": "repo", "write": "owned"})
        self.assertTrue(any("scope.write" in e for e in self.errs(c)))

    def test_body_rules(self):
        self.assertTrue(any("empty" in e for e in self.errs(body="")))
        self.assertTrue(any("over" in e for e in self.errs(body="w " * 151)))
        for ph in ws.PLACEHOLDERS:
            self.assertTrue(any(ph in e for e in self.errs(body=f"do {ph}")))

    def test_bad_output_specs(self):
        for bad in ("blob", [], {"items": {}}, {"x": 1}, 3,
                    {"items": {"a": {"items": {"b": "string"}}}}):
            c = dict(self.c, output={"f": bad})
            self.assertTrue(any("output.f" in e for e in self.errs(c)), bad)

    def test_validate_raises_with_where(self):
        with self.assertRaises(ws.SpecialistError) as cm:
            ws.validate(dict(self.c, effort="max"), self.body, self.where)
        self.assertIn("roles/scout.md: effort", str(cm.exception))


class Catalog(unittest.TestCase):
    def test_builtin_equals_directory(self):
        names = sorted(p.stem for p in ws.ROLES_DIR.glob("*.md"))
        self.assertEqual(names, sorted(ws.BUILTIN))
        self.assertEqual(len(ws.BUILTIN), 7)

    def test_every_role_loads_and_is_consistent(self):
        for name in ws.BUILTIN:
            c, body = ws.load(name)
            self.assertEqual(c["name"], name)
            self.assertEqual(c["permissions"] == "read-only", name in ws.READ_ONLY)
            # the contract effort matches the balanced preset for its model role
            balanced = wfroles.BUILTIN["balanced"][c["model_role"]]
            self.assertEqual(c["effort"], balanced[2], name)

    def test_brief_is_short_and_carries_the_contract(self):
        for name in ws.BUILTIN:
            c, body = ws.load(name)
            text = ws.brief(c, body)
            self.assertLessEqual(len(text.split()), ws.MAX_BRIEF_WORDS, name)
            self.assertIn("one fenced json block", text)
            self.assertIn(body, text)
            self.assertEqual("change no repository file" in text, name in ws.READ_ONLY)

    def test_bodies_not_in_always_loaded_text(self):
        always = [ROOT / "global" / "AGENT_RULES.md"] + sorted(ROOT.glob("skills/*/SKILL.md"))
        blob = "\n".join(p.read_text(encoding="utf-8") for p in always)
        for name in ws.BUILTIN:
            _, body = ws.load(name)
            first = re.split(r"(?<=[.!?])\s", body, maxsplit=1)[0]
            self.assertNotIn(first, blob, name)

    def test_load_unknown_and_missing_and_mismatch(self):
        with self.assertRaises(ws.SpecialistError) as cm:
            ws.load("nope")
        self.assertIn("scout", str(cm.exception))
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ws.SpecialistError):
                ws.load("scout", Path(d))
            text = (ws.ROLES_DIR / "planner.md").read_text(encoding="utf-8")
            (Path(d) / "scout.md").write_text(text, encoding="utf-8")
            with self.assertRaises(ws.SpecialistError) as cm:
                ws.load("scout", Path(d))
            self.assertIn("roles/scout.md: name", str(cm.exception))

    def test_load_reads_only_the_one_file(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "scout.md").write_text(
                (ws.ROLES_DIR / "scout.md").read_text(encoding="utf-8"), encoding="utf-8")
            for other in ws.BUILTIN:
                if other != "scout":
                    (Path(d) / f"{other}.md").write_text("garbage", encoding="utf-8")
            self.assertEqual(ws.load("scout", Path(d))[0]["name"], "scout")

    def test_parse_refuses_bad_files(self):
        for text in ("no block", "```json\n[1]\n```\nbody", "```json\n{\"a\":1,\"a\":2}\n```\nb",
                     "```json\n{\"a\": NaN}\n```\nb", "```json\n{bad\n```\nb"):
            with self.assertRaises(ws.SpecialistError):
                ws.parse(text, "roles/x.md")

    def test_import_reads_no_role_file(self):
        src = (ROOT / "scripts" / "wfspecialist.py").read_text(encoding="utf-8")
        top = src.split("\ndef ")[0]
        self.assertNotIn("read_text", top)


class Results(unittest.TestCase):
    def test_valid_payload_per_role(self):
        for name in ws.BUILTIN:
            c, _ = ws.load(name)
            self.assertEqual(ws.check_result(c, payload(c)), [], name)

    def test_violations(self):
        c, _ = ws.load("reviewer")
        good = payload(c)
        bad = dict(good)
        del bad["verdict"]
        self.assertIn("verdict: missing", ws.check_result(c, bad))
        self.assertIn("extra: unknown field", ws.check_result(c, dict(good, extra=1)))
        self.assertTrue(ws.check_result(c, dict(good, verdict="maybe")))
        self.assertTrue(ws.check_result(c, dict(good, findings="x")))
        f = copy.deepcopy(good["findings"][0])
        self.assertTrue(any("line" in e for e in
                            ws.check_result(c, dict(good, findings=[dict(f, line=True)]))))
        self.assertTrue(any("line" in e for e in
                            ws.check_result(c, dict(good, findings=[dict(f, line=-1)]))))
        self.assertTrue(any("severity" in e for e in
                            ws.check_result(c, dict(good, findings=[dict(f, severity="P9")]))))
        g = dict(f)
        del g["file"]
        self.assertTrue(any("findings[0].file: missing" == e for e in
                            ws.check_result(c, dict(good, findings=[g]))))
        self.assertTrue(any("unknown field" in e for e in
                            ws.check_result(c, dict(good, findings=[dict(f, x=1)]))))
        self.assertEqual(ws.check_result(c, []), ["result: must be a JSON object"])
        self.assertTrue(ws.check_result(c, dict(good, findings=["s"])))

    def test_scalars(self):
        c, _ = ws.load("scout")
        good = payload(c)
        for key, bad in (("summary", ""), ("summary", 3), ("open_questions", ["", "a"]),
                         ("open_questions", "a")):
            self.assertTrue(ws.check_result(c, dict(good, **{key: bad})), (key, bad))
        v, _ = ws.load("verifier")
        g = payload(v)
        self.assertTrue(ws.check_result(
            v, dict(g, checks=[dict(g["checks"][0], exit_code=True)])))

    def test_every_problem_is_listed(self):
        c, _ = ws.load("scout")
        self.assertGreaterEqual(len(ws.check_result(c, {"x": 1})), 4)

    def test_load_result_refusals(self):
        for text in ('{"a":1,"a":2}', '{"a": NaN}', '{"a": Infinity}', "[1]", "not json",
                     '{"a":"' + "x" * (1 << 20) + '"}'):
            with self.assertRaises(ws.SpecialistError):
                ws.load_result(text)
        self.assertEqual(ws.load_result('{"a": 1}'), {"a": 1})


class Permissions(unittest.TestCase):
    def test_flag_map_matches_providers(self):
        self.assertEqual(set(providers.READ_ONLY_FLAGS), set(providers.PROVIDERS))

    def test_every_role_and_provider(self):
        for name in ws.BUILTIN:
            c, _ = ws.load(name)
            for prov, flags in providers.READ_ONLY_FLAGS.items():
                orca = ws.permission(prov, c)
                direct = ws.permission(prov, c, via_orca=False)
                if name not in ws.READ_ONLY:
                    for r in (orca, direct):
                        self.assertEqual(r, {"level": "supported", "flags": [], "note": ""})
                elif flags is None:
                    for r in (orca, direct):
                        self.assertEqual(r["level"], "unavailable")
                        self.assertEqual(r["flags"], [])
                else:
                    self.assertEqual(orca["level"], "advisory")
                    self.assertEqual(orca["flags"], flags)
                    self.assertIn("advisory (orca passes no CLI permission flag)", orca["note"])
                    self.assertIn(" ".join(flags), orca["note"])
                    self.assertEqual(direct["level"], "supported")
                    self.assertEqual(direct["flags"], flags)

    def test_never_enforced_through_orca(self):
        for name in ws.READ_ONLY:
            c, _ = ws.load(name)
            for prov in providers.READ_ONLY_FLAGS:
                self.assertNotEqual(ws.permission(prov, c)["level"], "supported")

    def test_unknown_provider(self):
        c, _ = ws.load("scout")
        with self.assertRaises(ws.SpecialistError):
            ws.permission("nope", c)


class RolesCommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "")}

    def cli(self, *argv, stdin=None):
        buf = io.StringIO()
        old = sys.stdin
        if stdin is not None:
            sys.stdin = io.StringIO(stdin)
        try:
            with contextlib.redirect_stdout(buf):
                code = wf.main(["roles", "--home", str(self.home), *argv], env=self.env)
        finally:
            sys.stdin = old
        return code, buf.getvalue()

    def file(self, text):
        path = Path(self.tmp.name) / "r.json"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_list_names_every_role(self):
        code, out = self.cli()
        self.assertEqual(code, 0)
        for name in ws.BUILTIN:
            self.assertIn(f"{name}: ", out)

    def test_list_reads_all_files_but_other_commands_read_none(self):
        calls = []
        real = ws.load
        ws.load = lambda name, *a, **k: (calls.append(name), real(name, *a, **k))[1]
        self.addCleanup(setattr, ws, "load", real)
        self.cli()
        self.assertEqual(sorted(calls), sorted(ws.BUILTIN))
        del calls[:]
        self.cli("show", "scout")
        self.assertEqual(calls, ["scout"])

    def test_show_has_contract_route_permissions_and_brief(self):
        for name in ws.BUILTIN:
            code, out = self.cli("show", name)
            self.assertEqual(code, 0, out)
            self.assertIn(f'"name": "{name}"', out)
            self.assertIn("route: role ", out)
            self.assertIn(f"Role: {name}.", out)
            for prov in providers.PROVIDERS:
                self.assertIn(f"permission {prov}: ", out)
        _, out = self.cli("show", "reviewer", "--agent", "codex")
        self.assertIn("through orca advisory; direct launch supported (flags: --sandbox read-only)",
                      out)
        _, out = self.cli("show", "reviewer", "--agent", "gemini")
        self.assertIn("through orca unavailable", out)
        _, out = self.cli("show", "implementer", "--agent", "claude")
        self.assertIn("through orca supported", out)
        self.assertNotIn("advisory", out.split("---")[0])

    def test_unknown_role_or_action_exits_2(self):
        for argv in (("show", "nope"), ("check", "nope", "-"), ("bogus",), ("show",),
                     ("check", "scout"), ("show", "scout", "--agent", "nope")):
            self.assertEqual(self.cli(*argv, stdin="{}")[0], 2, argv)

    def test_check_valid_invalid_and_strict(self):
        c, _ = ws.load("verifier")
        good = json.dumps(payload(c))
        self.assertEqual(self.cli("check", "verifier", self.file(good))[0], 0)
        code, out = self.cli("check", "verifier", self.file('{"verdict": "maybe"}'))
        self.assertEqual(code, 1)
        self.assertIn("invalid: verdict: must be one of pass, fail", out)
        self.assertIn("invalid: checks: missing", out)
        code, _ = self.cli("check", "verifier", self.file('{"verdict": "maybe"}'), "--strict")
        self.assertEqual(code, 2)
        self.assertEqual(self.cli("check", "verifier", "-", "--strict", stdin=good)[0], 0)
        self.assertEqual(self.cli("check", "verifier", "-", stdin=good)[0], 0)

    def test_check_refuses_unreadable_payloads(self):
        bad = ('{"a": 1, "a": 2}', '{"a": NaN}', "[1]", "not json", "x" * (1 << 20 + 1))
        for text in bad:
            self.assertEqual(self.cli("check", "scout", self.file(text))[0], 2, text[:20])
        self.assertEqual(self.cli("check", "scout", "/nonexistent/r.json")[0], 2)

    def test_broken_role_file_refuses(self):
        orig = ws.ROLES_DIR
        empty = Path(self.tmp.name) / "roles"
        empty.mkdir()
        real = ws.load
        ws.load = lambda name, root=empty: real(name, root)
        self.addCleanup(setattr, ws, "load", real)
        code, out = self.cli("show", "scout")
        self.assertEqual(code, 2)
        self.assertIn("roles/scout.md", out)


if __name__ == "__main__":
    unittest.main()
