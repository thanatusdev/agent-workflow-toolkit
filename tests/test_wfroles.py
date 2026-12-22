"""Pure tests for scripts/wfroles.py (no files, no CLI)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import wfroles as wr  # noqa: E402
import workflow as wf  # noqa: E402


class TableTests(unittest.TestCase):
    def test_every_preset_has_all_roles_and_known_providers(self):
        for preset in wr.PRESETS:
            self.assertEqual(set(wr.BUILTIN[preset]), set(wr.ROLES), preset)
            for role, (prov, model, effort) in wr.BUILTIN[preset].items():
                self.assertIn(prov, wf.CLIS, (preset, role))
                self.assertTrue(model and effort)
        self.assertEqual(set(wr.PROVIDER_NAMES), set(wf.CLIS))

    def test_balanced_matches_routes_tier_zero(self):
        for role, kind in (("smol", "fix"), ("planner", "plan"), ("implementer", "feature"),
                           ("default", "feature"), ("reviewer", "review"),
                           ("documentation", "docs")):
            self.assertEqual(wr.BUILTIN["balanced"][role], wf.ROUTES[kind][0][:3], role)

    def test_effort_never_decreases_up_the_ladder(self):
        rank = {"low": 0, "medium": 1, "high": 2}
        for role in wr.ROLES:
            e = [rank[wr.BUILTIN[p][role][2]] for p in wr.LADDER]
            self.assertEqual(e, sorted(e), role)

    def test_custom_is_a_copy_of_balanced(self):
        self.assertEqual(wr.BUILTIN["custom"], wr.BUILTIN["balanced"])


class ValidateTests(unittest.TestCase):
    def bad(self, doc, text):
        with self.assertRaises(wr.RolesError) as cm:
            wr.validate(doc, "f.json")
        self.assertIn("f.json", str(cm.exception))
        self.assertIn(text, str(cm.exception))

    def test_valid(self):
        doc = {"version": 1, "preset": "deep", "presets": {
            "custom": {"reviewer": {"provider": "claude", "model": None, "effort": "high"}}}}
        self.assertIs(wr.validate(doc, "f.json"), doc)
        wr.validate({}, "f.json")

    def test_roles_block(self):
        wr.validate({"roles": {"reviewer": {"provider": "claude", "effort": None}}}, "f.json")
        self.bad({"roles": []}, "roles must be an object")
        self.bad({"roles": {"nope": {"model": "x"}}}, "roles.nope: unknown role")
        self.bad({"roles": {"reviewer": {}}}, "roles.reviewer must be a non-empty object")
        self.bad({"roles": {"reviewer": {"foo": 1}}}, "unknown key")
        self.bad({"roles": {"reviewer": {"provider": "x"}}}, "roles.reviewer.provider")
        self.bad({"roles": {"reviewer": {"model": "a b"}}}, "roles.reviewer.model")

    def test_rules(self):
        self.bad([], "JSON object")
        self.bad({"x": 1}, "unknown key")
        self.bad({"version": True}, "version")
        self.bad({"version": 2}, "version")
        self.bad({"preset": "fast"}, "preset must be")
        self.bad({"presets": []}, "presets must be an object")
        self.bad({"presets": {"fast": {}}}, "presets.fast")
        self.bad({"presets": {"eco": []}}, "presets.eco")
        self.bad({"presets": {"eco": {"boss": {"effort": "low"}}}}, "presets.eco.boss")
        self.bad({"presets": {"eco": {"smol": {}}}}, "presets.eco.smol")
        self.bad({"presets": {"eco": {"smol": {"speed": 1}}}}, "presets.eco.smol")
        self.bad({"presets": {"eco": {"smol": {"provider": "gpt"}}}}, "presets.eco.smol.provider")
        self.bad({"presets": {"eco": {"smol": {"provider": None}}}}, "presets.eco.smol.provider")
        self.bad({"presets": {"eco": {"smol": {"model": "a b"}}}}, "presets.eco.smol.model")
        self.bad({"presets": {"eco": {"smol": {"effort": ""}}}}, "presets.eco.smol.effort")
        self.bad({"presets": {"eco": {"smol": {"effort": 3}}}}, "presets.eco.smol.effort")


class ResolveTests(unittest.TestCase):
    def test_builtin_only(self):
        r = wr.resolve("reviewer", "deep", [])
        self.assertEqual((r["agent"], r["model"], r["effort"]), ("claude", "claude-opus-5-5", "high"))
        self.assertEqual(r["sources"], {"agent": "preset", "model": "preset", "effort": "preset"})
        self.assertEqual(r["overridden"], [])

    def test_layers_and_flags_in_order(self):
        g = {"presets": {"balanced": {"reviewer": {"effort": "low"}}}}
        p = {"presets": {"balanced": {"reviewer": {"effort": "medium", "model": "m-p"}}}}
        r = wr.resolve("reviewer", "balanced", [("global", g), ("project", p)])
        self.assertEqual((r["model"], r["effort"]), ("m-p", "medium"))
        self.assertEqual(r["sources"], {"agent": "preset", "model": "project", "effort": "project"})
        r = wr.resolve("reviewer", "balanced", [("global", g)], effort="max")
        self.assertEqual((r["effort"], r["sources"]["effort"], r["overridden"]), ("max", "flag", ["effort"]))
        r = wr.resolve("reviewer", "balanced", [("global", g)])
        self.assertEqual((r["effort"], r["sources"]["effort"]), ("low", "global"))

    def test_roles_block_applies_to_every_preset_and_precedence(self):
        g = {"roles": {"reviewer": {"provider": "claude", "model": "g-roles"}},
             "presets": {"balanced": {"reviewer": {"model": "g-preset"}}}}
        p = {"roles": {"reviewer": {"model": "p-roles"}}}
        pp = {"roles": {"reviewer": {"model": "p-roles"}},
              "presets": {"balanced": {"reviewer": {"model": "p-preset"}}}}
        for preset in ("eco", "deep"):
            self.assertEqual(wr.resolve("reviewer", preset, [("global", g)])["model"], "g-roles")
        self.assertEqual(wr.resolve("reviewer", "balanced", [("global", g)])["model"], "g-preset")
        self.assertEqual(wr.resolve("reviewer", "balanced", [("global", g), ("project", p)])
                         ["model"], "p-roles")
        self.assertEqual(wr.resolve("reviewer", "balanced", [("global", g), ("project", pp)])
                         ["model"], "p-preset")
        self.assertEqual(wr.resolve("reviewer", "balanced", [("global", g), ("project", pp)],
                                    model="m")["model"], "m")

    def test_configured_ignores_builtin_rows_and_other_presets(self):
        self.assertFalse(wr.configured("reviewer", "balanced", []))
        self.assertFalse(wr.configured("reviewer", "balanced", [("global", {"preset": "deep"})]))
        eco = {"presets": {"eco": {"reviewer": {"effort": "low"}}}}
        self.assertFalse(wr.configured("reviewer", "balanced", [("global", eco)]))
        self.assertTrue(wr.configured("reviewer", "eco", [("global", eco)]))
        roles = {"roles": {"reviewer": {"effort": "low"}}}
        self.assertTrue(wr.configured("reviewer", "deep", [("project", roles)]))
        self.assertFalse(wr.configured("planner", "deep", [("project", roles)]))

    def test_other_presets_layers_are_ignored(self):
        g = {"presets": {"eco": {"reviewer": {"effort": "low"}}}}
        self.assertEqual(wr.resolve("reviewer", "deep", [("global", g)])["effort"], "high")

    def test_provider_change_resets_model_and_effort(self):
        g = {"presets": {"balanced": {"implementer": {"provider": "claude"}}}}
        r = wr.resolve("implementer", "balanced", [("global", g)])
        self.assertEqual((r["agent"], r["model"], r["effort"]), ("claude", None, None))
        p = {"presets": {"balanced": {"implementer": {"model": "x", "effort": "low"}}}}
        r = wr.resolve("implementer", "balanced", [("global", g), ("project", p)])
        self.assertEqual((r["agent"], r["model"], r["effort"]), ("claude", "x", "low"))
        r = wr.resolve("implementer", "balanced", [], agent="claude")
        self.assertEqual((r["model"], r["effort"], r["overridden"]), (None, None, ["agent"]))
        r = wr.resolve("implementer", "balanced", [], agent="codex")  # same provider: kept
        self.assertEqual((r["model"], r["effort"]), ("gpt-6.2-sol", "medium"))

    def test_null_means_provider_default(self):
        g = {"presets": {"balanced": {"implementer": {"model": None}}}}
        r = wr.resolve("implementer", "balanced", [("global", g)])
        self.assertEqual((r["model"], r["effort"]), (None, "medium"))

    def test_every_role_resolves(self):
        for preset in wr.PRESETS:
            for role in wr.ROLES:
                self.assertEqual(wr.resolve(role, preset, [])["role"], role)

    def test_unknown_role_or_preset(self):
        with self.assertRaises(wr.RolesError):
            wr.resolve("boss", "eco", [])
        with self.assertRaises(wr.RolesError):
            wr.resolve("smol", "fast", [])

    def test_active_preset_precedence(self):
        self.assertEqual(wr.active_preset(None, []), ("balanced", "default"))
        layers = [("global", {"preset": "eco"}), ("project", {})]
        self.assertEqual(wr.active_preset(None, layers), ("eco", "global"))
        layers.append(("project", {"preset": "deep"}))
        self.assertEqual(wr.active_preset(None, layers), ("deep", "project"))
        self.assertEqual(wr.active_preset("custom", layers), ("custom", "flag"))


class LadderTests(unittest.TestCase):
    def test_next(self):
        self.assertEqual(wr.next_preset("eco"), "balanced")
        self.assertEqual(wr.next_preset("balanced"), "deep")
        with self.assertRaises(wr.RolesError) as cm:
            wr.next_preset("deep")
        self.assertIn("already deep", str(cm.exception))
        with self.assertRaises(wr.RolesError) as cm:
            wr.next_preset("custom")
        self.assertIn("--preset", str(cm.exception))


class ClassifierTests(unittest.TestCase):
    def test_small_normal_risky(self):
        c = wr.classify({})
        self.assertEqual((c["tier"], c["score"], c["role"]), ("small", 0, "smol"))
        c = wr.classify({"ambiguity": "medium", "components": 2, "failures": 1})
        self.assertEqual((c["tier"], c["score"], c["role"]), ("normal", 4, "default"))
        c = wr.classify({"risk": "medium", "components": 4, "dependencies": "medium"})
        self.assertEqual((c["tier"], c["score"], c["role"]), ("risky", 4 + 1, "deep"))

    def test_each_single_trigger_is_risky(self):
        for sig in ({"risk": "high"}, {"public_interface": True}, {"ambiguity": "high"},
                    {"failures": 2}, {"failures": 7}):
            c = wr.classify(sig)
            self.assertEqual((c["tier"], c["role"]), ("risky", "deep"), sig)

    def test_points_order_and_values(self):
        c = wr.classify({"ambiguity": "medium", "components": 2, "failures": 1})
        self.assertEqual(c["points"], [("ambiguity", "medium", 1), ("components", "2", 1),
                                       ("dependencies", "low", 0), ("risk", "low", 0),
                                       ("public_interface", "no", 0), ("failures", "1", 2)])
        self.assertEqual(wr.classify({"components": 9})["points"][1], ("components", "9", 2))
        self.assertEqual(wr.classify({"dependencies": "high"})["score"], 2)

    def test_bounds(self):
        for sig in ({"components": 0}, {"failures": -1}, {"risk": "huge"}, {"components": True}):
            with self.assertRaises(wr.RolesError, msg=sig):
                wr.classify(sig)


if __name__ == "__main__":
    unittest.main()
