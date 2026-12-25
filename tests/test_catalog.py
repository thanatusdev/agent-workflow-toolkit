"""Custom roles and workflow templates (#68): discovery, precedence, trust boundary, scaffolds."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402

wf = tw.wf
ws, cat = wf.wfspecialist, wf.wfcatalog


def contract(base="reviewer", **mods):
    """A built-in role's contract with dotted-path edits, e.g. {"scope.write": "none"}."""
    c, _ = ws.load(base)
    for path, value in mods.items():
        d = c
        *head, last = path.split(".")
        for k in head:
            d = d[k]
        d[last] = value
    return c


def role_text(name, base="reviewer", body="Custom body text.", **mods):
    c = contract(base, **mods)
    c["name"] = name
    return cat.render_role(c, body).decode()


class CatalogBase(tw.Base):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True,
                       env={"PATH": os.environ["PATH"], "HOME": str(self.home)})
        self.xdg = self.tmp / "xdg"
        self.env["XDG_CONFIG_HOME"] = str(self.xdg)
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)

    def dir(self, layer, kind):
        return (self.xdg / "agent-workflow" if layer == "global"
                else self.repo / ".agent-workflow") / kind

    def put(self, layer, kind, name, text):
        d = self.dir(layer, kind)
        d.mkdir(parents=True, exist_ok=True)
        path = d / (name + (".md" if kind == "roles" else ".json"))
        path.write_text(text)
        return path

    def roles(self, *argv):
        return self.cli("roles", *argv)

    def tmpl(self, *argv):
        return self.cli("workflow", "templates", *argv)


class DiscoveryTests(CatalogBase):
    def test_project_beats_global_beats_builtin_and_show_names_the_source(self):
        code, out = self.roles("show", "reviewer")
        self.assertEqual(code, 0, out)
        self.assertIn("source: builtin", out)
        self.put("global", "roles", "reviewer", role_text("reviewer", body="GLOBALBODY text."))
        self.assertIn("GLOBALBODY", self.roles("show", "reviewer")[1])
        self.assertIn("source: global", self.roles("show", "reviewer")[1])
        self.put("project", "roles", "reviewer", role_text("reviewer", body="PROJECTBODY text."))
        code, out = self.roles("show", "reviewer")
        self.assertIn("PROJECTBODY", out)
        self.assertNotIn("GLOBALBODY", out)
        self.assertIn("source: project", out)
        self.assertIn("shadows global", self.roles("list")[1])
        self.assertIn("PROJECTBODY", self.cli("prompt", "reviewer", "#5")[1])

    def test_list_is_sorted_and_stable(self):
        for n in ("zeta", "alpha"):
            self.put("project", "roles", n, role_text(n))
        self.put("global", "roles", "mid", role_text("mid"))
        code, a = self.roles("list")
        self.assertEqual(code, 0, a)
        self.assertEqual(a, self.roles("list")[1])
        names = [ln.split(":")[0] for ln in a.splitlines() if not ln.startswith(" ")]
        self.assertEqual(names, [*ws.BUILTIN, "alpha", "mid", "zeta"])

    def test_a_relative_xdg_config_home_gives_no_global_layer(self):
        rel = self.repo / "rel" / "agent-workflow" / "roles"
        rel.mkdir(parents=True)
        (rel / "sneaky.md").write_text(role_text("sneaky"))
        self.env["XDG_CONFIG_HOME"] = "rel"
        self.assertEqual(self.roles("show", "sneaky")[0], 2)
        self.assertEqual(self.roles("list")[0], 0)

    def test_a_broken_unrelated_file_blocks_list_but_not_another_role(self):
        self.put("project", "roles", "broken", "not a role")
        self.assertEqual(self.roles("show", "reviewer")[0], 0)
        self.assertEqual(self.cli("prompt", "reviewer", "#5")[0], 0)
        code, out = self.roles("list")
        self.assertEqual(code, 2, out)
        self.assertIn("broken.md", out)

    def test_a_workflow_task_may_use_a_custom_role(self):
        self.put("project", "roles", "gizmo", role_text("gizmo", body="GIZMOBRIEF here."))
        data = tw.wf_data(tw.wf_task("a", role="gizmo", outputs=["r.md"]))
        f = self.tmp / "w.json"
        f.write_text(json.dumps(data))
        code, out = self.cli("workflow", "validate", str(f))
        self.assertEqual(code, 0, out)
        self.assertIn("GIZMOBRIEF", wf._task_prompt(data["tasks"][0]))
        data["tasks"][0]["role"] = "nope"
        f.write_text(json.dumps(data))
        code, out = self.cli("workflow", "validate", str(f))
        self.assertEqual(code, 2, out)
        self.assertIn("unknown role", out)

    def test_a_custom_budget_role_and_kind_follow_the_contract(self):
        self.put("project", "roles", "gizmo", role_text("gizmo"))
        t = tw.wf_task("a", role="gizmo", outputs=["r.md"])
        self.assertEqual(wf._task_budget_role("gizmo"), "reviewer")
        self.assertEqual(wf._role_kind("gizmo"), "review")
        self.assertEqual(wf._task_launch(t, None)["role"], "reviewer")

    def test_a_read_only_custom_role_cannot_own_files(self):
        self.put("project", "roles", "gizmo", role_text("gizmo"))
        f = self.tmp / "w.json"
        for data in (tw.wf_data(tw.wf_task("a", role="gizmo", files=["a.py"])),
                     {"version": 2, "tasks": [{"id": "a", "objective": "x", "role": "gizmo",
                                               "fan_out": [{"id": "s", "files": ["a.py"]}]}]}):
            f.write_text(json.dumps(data))
            code, out = self.cli("workflow", "validate", str(f))
            self.assertEqual(code, 2, out)
            self.assertIn("read-only and cannot own files", out)

    def test_a_custom_write_role_may_declare_write(self):
        self.put("global", "roles", "maker", role_text("maker", base="implementer"))
        self.assertEqual(self.roles("show", "maker")[0], 0)


class TrustBoundaryTests(CatalogBase):
    def setUp(self):
        super().setUp()
        # the global base: read-only, medium effort, small budget
        self.put("global", "roles", "gizmo", role_text(
            "gizmo", **{"effort": "medium", "scope.write": "report",
                        "budget.context_tokens": 20000, "budget.launches": 1}))

    def project(self, **mods):
        base = {"effort": "medium", "scope.write": "report", "budget.context_tokens": 20000,
                "budget.launches": 1, **mods}
        self.put("project", "roles", "gizmo", role_text("gizmo", **base))
        return self.roles("show", "gizmo")

    def test_narrowing_is_allowed(self):
        code, out = self.project(effort="low", **{"scope.write": "none",
                                                  "budget.context_tokens": 100})
        self.assertEqual(code, 0, out)

    def test_widening_or_changing_a_frozen_field_is_refused_naming_it(self):
        cases = {"effort": ("high", "effort"), "scope.write": ("owned", "scope.write"),
                 "budget.context_tokens": (99999, "budget.context_tokens"),
                 "budget.launches": (5, "budget.launches"),
                 "budget_role": ("planner", "budget_role"),
                 "model_role": ("planner", "model_role"),
                 "output": ({"verdict": "string"}, "output"),
                 "permissions": ("write", "permissions")}
        for key, (value, field) in cases.items():
            code, out = self.project(**{key: value})
            self.assertEqual(code, 2, (key, out))
            self.assertIn(field, out, key)

    def test_a_new_project_write_role_cannot_use_a_checker_budget(self):
        self.put("project", "roles", "writer", role_text(
            "writer", base="implementer", budget_role="reviewer"))
        code, out = self.roles("show", "writer")
        self.assertEqual(code, 2, out)
        self.assertIn("budget_role", out)

    def test_a_project_may_make_a_custom_write_role_read_only_but_not_a_builtin(self):
        self.put("global", "roles", "maker", role_text("maker", base="implementer"))
        self.put("project", "roles", "maker", role_text(
            "maker", base="implementer", permissions="read-only", **{"scope.write": "report"}))
        self.assertEqual(self.roles("show", "maker")[0], 0)
        self.put("project", "roles", "implementer", role_text(
            "implementer", base="implementer", permissions="read-only",
            **{"scope.write": "report"}))
        self.assertEqual(self.roles("show", "implementer")[0], 2)

    def test_a_global_override_is_trusted_and_may_raise_a_budget(self):
        self.put("global", "roles", "reviewer", role_text(
            "reviewer", **{"budget.context_tokens": 90000}))
        code, out = self.roles("show", "reviewer")
        self.assertEqual(code, 0, out)
        self.assertIn("90000", out)

    def test_a_builtin_keeps_its_permission_class_in_every_layer(self):
        self.put("global", "roles", "reviewer", role_text(
            "reviewer", permissions="write", **{"scope.write": "owned"}))
        self.assertEqual(self.roles("show", "reviewer")[0], 2)

    def test_templates_keep_the_command_allowlist(self):
        for argv in (["bash", "x.sh"], ["python3", "-c", "print(1)"], ["node", "-e", "1"]):
            data = tw.wf_data(tw.wf_task("a", validation=[argv]))
            self.put("project", "workflows", "bad", json.dumps(data))
            for act in (["list"], ["show", "bad"], ["use", "bad", str(self.tmp / "o.json")]):
                code, out = self.tmpl(*act)
                self.assertEqual(code, 2, (argv, act, out))
        self.assertFalse((self.tmp / "o.json").exists())


class RefusalTests(CatalogBase):
    def refused(self, *argv, note=""):
        code, out = self.roles(*argv)
        self.assertEqual(code, 2, (note, out))
        return out

    def test_symlinked_file_global_and_project(self):
        target = self.tmp / "real.md"
        target.write_text(role_text("gizmo"))
        for layer in ("global", "project"):
            d = self.dir(layer, "roles")
            d.mkdir(parents=True)
            (d / "gizmo.md").symlink_to(target)
            self.assertIn("symlink", self.refused("show", "gizmo", note=layer))
            (d / "gizmo.md").unlink()

    def test_symlinked_project_directories(self):
        real = self.tmp / "elsewhere"
        real.mkdir()
        (real / "gizmo.md").write_text(role_text("gizmo"))
        (self.repo / ".agent-workflow").mkdir()
        (self.repo / ".agent-workflow" / "roles").symlink_to(real)
        self.assertIn("symlink", self.refused("show", "gizmo"))
        (self.repo / ".agent-workflow" / "roles").unlink()
        (self.repo / ".agent-workflow").rmdir()
        (self.repo / ".agent-workflow").symlink_to(real)
        self.assertIn("symlink", self.refused("list"))

    def test_a_global_directory_may_be_a_symlink(self):
        real = self.tmp / "dotfiles"
        real.mkdir()
        (real / "gizmo.md").write_text(role_text("gizmo"))
        (self.xdg / "agent-workflow").mkdir(parents=True)
        (self.xdg / "agent-workflow" / "roles").symlink_to(real)
        self.assertEqual(self.roles("show", "gizmo")[0], 0)

    def test_a_fifo_is_refused_without_hanging(self):
        d = self.dir("project", "roles")
        d.mkdir(parents=True)
        os.mkfifo(d / "gizmo.md")
        self.assertIn("not a regular file", self.refused("show", "gizmo"))

    def test_size_limits(self):
        self.put("project", "roles", "big", role_text("big") + " " * cat.ROLE_MAX_BYTES)
        self.assertIn("larger than", self.refused("show", "big"))
        self.put("project", "workflows", "big", " " * (cat.TEMPLATE_MAX_BYTES + 1))
        code, out = self.tmpl("show", "big")
        self.assertEqual(code, 2, out)
        self.assertIn("larger than", out)

    def test_bad_encoding_and_json(self):
        d = self.dir("project", "roles")
        d.mkdir(parents=True)
        (d / "gizmo.md").write_bytes(b"\xff\xfe")
        self.assertIn("UTF-8", self.refused("show", "gizmo"))
        text = role_text("gizmo")
        for bad in (text.replace('"version": 1,', '"version": 1, "version": 1,'),
                    text.replace('"version": 1', '"version": NaN'),
                    text.replace('"launches": 0', '"launches": ' + "[" * 100 + "]" * 100)):
            self.put("project", "roles", "gizmo", bad)
            self.refused("show", "gizmo")

    def test_schema_name_and_control_characters(self):
        c = contract(name="gizmo")
        c["bogus"] = 1
        self.put("project", "roles", "gizmo", cat.render_role(c, "Body here.").decode())
        self.assertIn("unknown key", self.refused("show", "gizmo"))
        self.put("project", "roles", "gizmo", role_text("other"))
        self.assertIn("name", self.refused("show", "gizmo"))
        self.put("project", "roles", "gizmo", role_text("gizmo", purpose="bad\x1b[2Jpurpose"))
        self.assertIn("control character", self.refused("show", "gizmo"))
        self.put("project", "roles", "gizmo", role_text("gizmo", body="bad\x07 body"))
        self.assertIn("control character", self.refused("show", "gizmo"))

    def test_names(self):
        self.put("project", "roles", "docs", role_text("docs"))
        self.assertIn("reserved", self.refused("show", "docs"))
        self.assertIn("invalid", self.refused("show", "../x"))
        self.assertIn("invalid", self.refused("show", "Bad Name"))
        (self.dir("project", "roles") / "Foo Bar.md").write_text("x")
        self.assertIn("invalid", self.refused("list"))

    def test_a_directory_named_like_a_definition_is_refused_not_a_crash(self):
        for kind, name, run in (("roles", "wrong.md", lambda: self.roles("list")),
                                ("workflows", "bad.json", lambda: self.tmpl("list"))):
            d = self.dir("project", kind)
            (d / name).mkdir(parents=True)
            code, out = run()
            self.assertEqual(code, 2, out)
            self.assertIn("not a regular file", out)

    def test_an_array_or_object_role_is_refused_in_both_versions(self):
        for bad in (["implementer"], {"a": 1}):
            for data in (tw.wf_data(tw.wf_task("a", role=bad)),
                         {"version": 2, "tasks": [tw.wf_task("a", role=bad, fan_out=[
                             {"id": "x", "files": ["f"]}])]}):
                path = self.tmp / "w.json"
                path.write_text(json.dumps(data))
                code, out = self.cli("workflow", "validate", str(path))
                self.assertEqual(code, 2, (bad, out))
                self.assertIn("unknown role", out)

    def test_too_many_files(self):
        for i in range(cat.MAX_ENTRIES + 1):
            self.put("project", "roles", f"r{i:03d}", "x")
        self.assertIn("over the 64 limit", self.refused("list"))


class ScaffoldTests(CatalogBase):
    def tree(self, root):
        return sorted(str(p.relative_to(root)) for p in root.rglob("*"))

    def test_dry_run_apply_and_restore_leave_the_tree_as_it_was(self):
        before = self.tree(self.repo)
        code, out = self.roles("new", "gizmo", "--from", "reviewer")
        self.assertEqual(code, 1, out)
        self.assertEqual(self.tree(self.repo), before)
        code, out = self.roles("new", "gizmo", "--from", "reviewer", "--apply")
        self.assertEqual(code, 0, out)
        d = self.dir("project", "roles")
        self.assertTrue((d / "gizmo.md").is_file())
        self.assertIn("gizmo.md", json.loads((d / cat.MARKER).read_text())["files"])
        self.assertEqual(self.roles("show", "gizmo")[0], 0)
        bid = [ln for ln in out.splitlines() if ln.startswith("backup: ")][0].split()[1]
        code, out = self.cli("restore", bid, "--apply")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.tree(self.repo), before)

    def test_restore_keeps_a_non_empty_config_directory(self):
        cfg = self.repo / ".agent-workflow"
        cfg.mkdir()
        (cfg / "routing.json").write_text('{"version": 1}')
        code, out = self.roles("new", "gizmo", "--from", "reviewer", "--apply")
        self.assertEqual(code, 0, out)
        bid = [ln for ln in out.splitlines() if ln.startswith("backup: ")][0].split()[1]
        self.assertEqual(self.cli("restore", bid, "--apply")[0], 0)
        self.assertEqual(self.tree(cfg), ["routing.json"])

    def test_rescaffold_replaces_an_owned_unchanged_file_only(self):
        self.roles("new", "gizmo", "--from", "reviewer", "--apply")
        self.assertIn("up to date", self.roles("new", "gizmo", "--from", "reviewer", "--apply")[1])
        code, out = self.roles("new", "gizmo", "--from", "scout", "--apply")  # owned, unchanged
        self.assertEqual(code, 0, out)
        path = self.dir("project", "roles") / "gizmo.md"
        path.write_text(path.read_text() + "\nedited\n")
        code, out = self.roles("new", "gizmo", "--from", "reviewer", "--apply")
        self.assertEqual(code, 2, out)
        self.assertIn("edited since", out)

    def test_an_unowned_existing_file_is_refused(self):
        self.put("project", "roles", "gizmo", role_text("gizmo"))
        code, out = self.roles("new", "gizmo", "--from", "scout", "--apply")
        self.assertEqual(code, 2, out)

    def test_symlinked_or_hard_linked_targets_are_refused(self):
        d = self.dir("project", "roles")
        d.mkdir(parents=True)
        other = self.tmp / "other.md"
        other.write_text("x")
        (d / "gizmo.md").symlink_to(other)
        self.assertEqual(self.roles("new", "gizmo", "--from", "scout", "--apply")[0], 2)
        (d / "gizmo.md").unlink()
        os.link(other, d / "gizmo.md")
        self.assertEqual(self.roles("new", "gizmo", "--from", "scout", "--apply")[0], 2)

    def test_new_needs_a_base_a_valid_name_and_a_valid_result(self):
        self.assertEqual(self.roles("new", "gizmo")[0], 2)
        self.assertEqual(self.roles("new", "../x", "--from", "scout")[0], 2)
        self.assertEqual(self.roles("new", "docs", "--from", "scout")[0], 2)

    def test_an_override_scaffolded_from_its_own_base_is_valid(self):
        code, out = self.roles("new", "reviewer", "--apply")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.roles("show", "reviewer")[0], 0)

    def test_global_scaffold_goes_to_the_config_directory(self):
        code, out = self.roles("new", "gizmo", "--from", "reviewer", "--global", "--apply")
        self.assertEqual(code, 0, out)
        self.assertTrue((self.dir("global", "roles") / "gizmo.md").is_file())

    def test_templates_new_use_and_list(self):
        self.assertEqual(self.tmpl("new", "starter")[0], 1)
        self.assertFalse(self.dir("project", "workflows").exists())
        code, out = self.tmpl("new", "starter", "--apply")
        self.assertEqual(code, 0, out)
        code, out = self.tmpl("list")
        self.assertEqual(code, 0, out)
        self.assertIn("starter: 1 tasks, 1 planned launches (from: project)", out)
        self.assertIn('"id": "build"', self.tmpl("show", "starter")[1])
        out_file = self.repo / "out" / "flow.json"
        self.assertEqual(self.tmpl("use", "starter", str(out_file))[0], 1)
        self.assertFalse(out_file.exists())
        code, out = self.tmpl("use", "starter", str(out_file), "--apply")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.cli("workflow", "validate", str(out_file))[0], 0)
        self.assertEqual(self.tmpl("use", "starter", str(out_file), "--apply")[0], 0)  # same bytes
        out_file.write_text("{}")
        self.assertEqual(self.tmpl("use", "starter", str(out_file), "--apply")[0], 2)

    def test_templates_new_validates_against_the_target_repo_not_the_cwd(self):
        other = self.tmp / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main", str(other)], check=True,
                       env={"PATH": os.environ["PATH"], "HOME": str(self.home)})
        d = other / ".agent-workflow" / "roles"
        d.mkdir(parents=True)
        (d / "gizmo.md").write_text(role_text("gizmo"))
        src = self.tmp / "t.json"
        src.write_text(json.dumps(tw.wf_data(tw.wf_task("a", role="gizmo"))))
        code, out = self.tmpl("new", "t", "--from", str(src), "--repo", str(other), "--apply")
        self.assertEqual(code, 0, out)
        self.assertTrue((other / ".agent-workflow" / "workflows" / "t.json").exists())
        self.assertFalse(self.dir("project", "workflows").exists())  # nothing written in cwd's repo
        src.write_text(json.dumps(tw.wf_data(tw.wf_task("a", role="nope"))))
        code, out = self.tmpl("new", "u", "--from", str(src), "--repo", str(other), "--apply")
        self.assertEqual(code, 2, out)
        self.assertFalse((other / ".agent-workflow" / "workflows" / "u.json").exists())

    def test_new_refuses_to_pass_the_entry_limit(self):
        for i in range(cat.MAX_ENTRIES):
            self.put("project", "roles", f"r{i:03d}", role_text(f"r{i:03d}"))
        code, out = self.roles("new", "extra", "--from", "reviewer", "--apply")
        self.assertEqual(code, 2, out)
        self.assertIn("64", out)
        self.assertFalse((self.dir("project", "roles") / "extra.md").exists())
        self.assertEqual(self.roles("list")[0], 0)

    def test_templates_new_from_a_file_validates_it(self):
        bad = self.tmp / "bad.json"
        bad.write_text(json.dumps(tw.wf_data(tw.wf_task("a", validation=[["bash", "x"]]))))
        self.assertEqual(self.tmpl("new", "t", "--from", str(bad), "--apply")[0], 2)
        self.assertFalse(self.dir("project", "workflows").exists())


if __name__ == "__main__":
    unittest.main()
