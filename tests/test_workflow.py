"""Tests for scripts/workflow.py. Everything runs in temp dirs with a fake HOME.

Run: python3 -m unittest discover -s tests -v
"""
import contextlib
import io
import json
import re
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import types
import time
import unittest
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import wfroles  # noqa: E402
import workflow as wf  # noqa: E402

RULES = wf.RULES_FILE.read_text(encoding="utf-8")


def snapshot(root: Path) -> dict:
    """Map every path under root to (mode, mtime_ns, bytes) for no-write assertions."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            p = Path(dirpath) / name
            st = p.lstat()
            data = p.read_bytes() if p.is_file() and not p.is_symlink() else None
            out[str(p)] = (st.st_mode, st.st_mtime_ns, data)
    return out


# a fake orca's answer to `worktree show`: the worktree is the current directory
_GIT_EXE = shutil.which("git") or "git"
# a test that ran in_tmp gets a linked worktree per name (distinct checkouts of one repository,
# which tasks that may run together need); otherwise a plain directory
SHOW_OK = ('[ "$2" = show ] && { d="$PWD/.wt/${4#*:}"; '
           'if [ -n "$AW_TEST_LINKED" ]; then [ -e "$d" ] || "' + _GIT_EXE + '" worktree add -q --detach "$d" >/dev/null 2>&1; '
           'else /bin/mkdir -p "$d"; fi; '
           'printf \'{"result": {"worktree": {"path": "%s"}}}\' "$d"; exit 0; }')  # one empty directory per name, inside the repo
# the same, for a test that needs every selector to name one checkout (relative docs, aliases)
SHOW_SAME = ('[ "$2" = show ] && { printf \'{"result": {"worktree": {"path": "%s"}}}\' "$PWD"; '
             'exit 0; }')


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aw-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        for d in (".claude", ".codex", ".gemini"):
            (self.home / d).mkdir(parents=True)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        for cli in ("claude", "codex"):  # gemini deliberately absent, like this host
            exe = self.bin / cli
            exe.write_text("#!/bin/sh\nexit 0\n")
            exe.chmod(0o755)
        self.env = {"PATH": str(self.bin), "HOME": str(self.home),
                    "AGENT_WORKFLOW_STATE_DIR": str(self.tmp / "state")}
        self.claude = self.home / ".claude" / "CLAUDE.md"
        self.codex = self.home / ".codex" / "AGENTS.md"
        self.gemini = self.home / ".gemini" / "GEMINI.md"

    def work(self):
        """The git checkout a test runs in (`root` or `repo`, whichever the class made)."""
        return getattr(self, "root", None) or self.repo

    def free(self, task):
        """Yield the task's lease with no handoff (a person releasing a stopped writer)."""
        code, out = self.cli("release", task, "--worktree", f"path:{self.work()}", "--apply")
        self.assertEqual(code, wf.OK, out)

    def handed_off(self, task, text=None):
        """The writer's handoff step: write a HANDOFF.md naming the state, then really release."""
        top = wf.git(self.work(), "rev-parse", "--show-toplevel")
        path = Path(top) / "docs" / "agent" / "tasks" / task.lstrip("#") / "HANDOFF.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        branch = wf.git(self.work(), "branch", "--show-current")
        head = wf.git(self.work(), "rev-parse", "HEAD")
        self._handoffs = getattr(self, "_handoffs", 0) + 1  # each handoff is a new one (R13)
        dirty = wf._worktree_stamp(top, os.path.relpath(path, os.path.realpath(top)))["dirty"]
        path.write_text(text or f"Worktree / branch: {branch}\n"
                                f"HEAD: {head[:9]}{' dirty: files' if dirty else ''}\n"
                                f"Handoff number {self._handoffs}\n")
        code, out = self.cli("release", task, "--worktree", f"path:{self.work()}",
                             "--handoff", str(path), "--apply")
        self.assertEqual(code, wf.OK, out)

    def cli(self, *argv, env=None):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            n = 2 if argv[0] == "workflow" else 1  # --home belongs to the leaf command
            code = wf.main([*argv[:n], "--home", str(self.home), *argv[n:]],
                           env=self.env if env is None else env)
        return code, buf.getvalue()


# --------------------------------------------------------------------------- block logic

class BlockTests(unittest.TestCase):
    def test_append_update_remove_roundtrip(self):
        original = "# My rules\nkeep me\n"
        text, action = wf.upsert_block(original, "global", "rule v1")
        self.assertEqual(action, "append")
        self.assertTrue(text.startswith(original))
        self.assertEqual(wf.upsert_block(text, "global", "rule v1"), (text, "noop"))
        text2, action = wf.upsert_block(text, "global", "rule v2")
        self.assertEqual(action, "update")
        self.assertIn("rule v2", text2)
        self.assertNotIn("rule v1", text2)
        removed, ok = wf.remove_block(text2, "global")
        self.assertTrue(ok)
        self.assertEqual(removed, original)

    def test_imports_include_hidden_directories(self):
        self.assertEqual(wf.imports_of("@~/.claude/CLAUDE.md\n@.github/x.md and a@b.com\n"),
                         ["~/.claude/CLAUDE.md", ".github/x.md"])

    def test_crlf_preserved(self):
        original = "line one\r\nline two\r\n"
        text, _ = wf.upsert_block(original, "global", "a\nb")
        self.assertTrue(text.startswith(original))
        self.assertNotIn("\n", text.replace("\r\n", ""))
        self.assertEqual(wf.remove_block(text, "global")[0], original)

    def test_malformed_markers_refused(self):
        good = wf.render_block("global", "x")
        begin, _, end = good.splitlines()
        cases = {
            "unterminated": f"{begin}\nx\n",
            "orphan end": f"text\n{end}\n",
            "duplicate": good + good,
            "nested": f"{begin}\n{begin.replace('global', 'project')}\nx\n{end}\n",
            "bad begin": "<!-- BEGIN agent-workflow:global v=1 -->\nx\n" + end + "\n",
        }
        for name, text in cases.items():
            with self.subTest(name), self.assertRaises(wf.Refused):
                wf.upsert_block(text, "global", "y")

    def test_hand_edited_block_refused_unless_forced(self):
        text, _ = wf.upsert_block("", "global", "original rule")
        edited = text.replace("original rule", "my local tweak")
        self.assertEqual(wf.block_status(edited, "global", "original rule"), "modified")
        with self.assertRaises(wf.Refused):
            wf.upsert_block(edited, "global", "new rule")
        forced, action = wf.upsert_block(edited, "global", "new rule", force=True)
        self.assertEqual(action, "update")
        self.assertIn("new rule", forced)


# --------------------------------------------------------------------------- global commands

class GlobalTests(Base):
    def test_plan_and_dry_run_write_nothing(self):
        self.claude.write_text("existing\n")
        before = snapshot(self.tmp)
        for argv in (("plan-global",), ("install-global",), ("uninstall-global",)):
            code, out = self.cli(*argv)
            self.assertIn(code, (wf.OK, wf.CHANGES), out)
        self.assertEqual(before, snapshot(self.tmp))

    def test_plan_reports_targets_and_skips_missing_cli(self):
        code, out = self.cli("plan-global")
        self.assertEqual(code, wf.CHANGES)
        self.assertIn(str(self.claude), out)
        self.assertIn(str(self.codex), out)
        self.assertIn("gemini: skipped", out)
        self.assertIn("Dry run", out)

    def test_install_preserves_existing_text_and_mode_and_is_idempotent(self):
        original = b"# Personal notes\r\nDo not lose this.\r\n"
        self.claude.write_bytes(original)
        self.claude.chmod(0o640)
        code, out = self.cli("install-global", "--apply")
        self.assertEqual(code, wf.OK, out)
        data = self.claude.read_bytes()
        self.assertTrue(data.startswith(original))
        self.assertEqual(stat.S_IMODE(self.claude.stat().st_mode), 0o640)
        self.assertEqual(wf.block_status(data.decode(), "global", RULES), "current")
        self.assertTrue(self.codex.is_file())
        self.assertFalse(self.gemini.exists())
        snap = snapshot(self.home)
        code, out = self.cli("install-global", "--apply")
        self.assertEqual(code, wf.OK)
        self.assertIn("Nothing to do", out)
        self.assertEqual(snap, snapshot(self.home))
        self.assertEqual(self.cli("check-global")[0], wf.OK)

    def test_stale_block_is_detected_and_updated(self):
        old_block = wf.render_block("global", "old rules")
        self.codex.write_text("intro\n\n" + old_block)
        code, out = self.cli("check-global", "--targets", "codex")
        self.assertEqual(code, wf.CHANGES)
        self.assertIn("stale", out)
        code, out = self.cli("plan-global", "--targets", "codex")
        self.assertIn("-old rules", out)
        self.assertNotIn("intro", out)  # unrelated content is never printed
        self.cli("install-global", "--targets", "codex", "--apply")
        text = self.codex.read_text()
        self.assertTrue(text.startswith("intro\n\n"))
        self.assertEqual(wf.block_status(text, "global", RULES), "current")

    def test_malformed_target_refuses_whole_install(self):
        self.claude.write_text("<!-- BEGIN agent-workflow:global v=1.0.0 sha256=abcdefabcdef x -->\n")
        before = snapshot(self.home)
        code, out = self.cli("install-global", "--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("no END marker", out)
        self.assertEqual(before, snapshot(self.home))  # codex was not written either

    def test_codex_override_and_codex_home(self):
        (self.home / ".codex" / "AGENTS.override.md").write_text("override rules\n")
        code, out = self.cli("install-global", "--targets", "codex", "--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("AGENTS.override.md", out)
        alt = self.tmp / "codex-home"
        alt.mkdir()
        env = {**self.env, "CODEX_HOME": str(alt)}
        code, out = self.cli("install-global", "--targets", "codex", "--apply", env=env)
        self.assertEqual(code, wf.OK, out)
        self.assertTrue((alt / "AGENTS.md").is_file())
        self.assertFalse(self.codex.exists())

    def test_claude_config_dir(self):
        alt = self.tmp / "claude-cfg"
        alt.mkdir()
        self.claude.write_text("old location\n")
        env = {**self.env, "CLAUDE_CONFIG_DIR": str(alt)}
        code, out = self.cli("plan-global", "--targets", "claude", env=env)
        self.assertIn(str(alt / "CLAUDE.md"), out)
        self.assertIn("CLAUDE_CONFIG_DIR is set", out)

    def test_claude_config_dir_importing_the_default_file(self):
        alt = self.tmp / "claude-cfg"
        alt.mkdir()
        cfg = alt / "CLAUDE.md"
        cfg.write_text("@~/.claude/CLAUDE.md\n")
        env = {**self.env, "CLAUDE_CONFIG_DIR": str(alt)}
        self.assertEqual(self.cli("install-global", "--targets", "claude", "--skip-skills",
                                  "--apply", env={**self.env})[0], 0)
        code, out = self.cli("check-global", "--targets", "claude", "--skip-skills", env=env)
        self.assertEqual(code, 0, out)
        self.assertIn(f"{self.claude}: current", out)
        self.assertNotIn("CLAUDE_CONFIG_DIR is set", out)
        self.assertIn("  note: the managed block is in", out)
        self.assertNotIn("warning", out)
        # install neither duplicates the block into the importing file nor changes anything
        code, out = self.cli("install-global", "--targets", "claude", "--skip-skills",
                             "--apply", env=env)
        self.assertEqual(code, 0, out)
        self.assertIn("Nothing to do", out)
        self.assertEqual(cfg.read_text(), "@~/.claude/CLAUDE.md\n")
        # a stale imported block is updated where it lives
        self.claude.write_text(self.claude.read_text().replace("sha256=", "sha256=0", 1)
                               .replace("sha256=0", "sha256=", 1).replace("# Global", "# Old", 1))
        code, out = self.cli("check-global", "--targets", "claude", "--skip-skills", env=env)
        self.assertIn("modified", out)
        # uninstall removes it there too
        code, out = self.cli("uninstall-global", "--targets", "claude", "--skip-skills",
                             "--apply", "--force-modified", env=env)
        self.assertEqual(code, 0, out)
        self.assertFalse(self.claude.exists())
        self.assertEqual(cfg.read_text(), "@~/.claude/CLAUDE.md\n")

    def test_claude_import_without_block_installs_into_configured_file(self):
        alt = self.tmp / "claude-cfg"
        alt.mkdir()
        (alt / "CLAUDE.md").write_text("@~/.claude/CLAUDE.md\n")
        self.claude.write_text("my own notes\n")
        env = {**self.env, "CLAUDE_CONFIG_DIR": str(alt)}
        self.assertEqual(self.cli("install-global", "--targets", "claude", "--skip-skills",
                                  "--apply", env=env)[0], 0)
        self.assertIn("BEGIN agent-workflow:global", (alt / "CLAUDE.md").read_text())
        self.assertEqual(self.claude.read_text(), "my own notes\n")

    def test_gemini_resolution(self):
        code, out = self.cli("plan-global", "--targets", "gemini")
        self.assertEqual(code, wf.CHANGES)
        self.assertIn("not found on PATH", out)
        settings = self.home / ".gemini" / "settings.json"
        settings.write_text(json.dumps({"context": {"fileName": ["AGENTS.md"]}}))
        code, out = self.cli("plan-global", "--targets", "gemini")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("excludes GEMINI.md", out)
        settings.write_text(json.dumps({"context": {"fileName": ["AGENTS.md", "GEMINI.md"]}}))
        code, out = self.cli("plan-global", "--targets", "gemini")
        self.assertEqual(code, wf.CHANGES)
        settings.write_text("{not json")
        self.assertEqual(self.cli("plan-global", "--targets", "gemini")[0], wf.REFUSED)
        code, out = self.cli("plan-global", "--targets", "gemini",
                             env={**self.env, "GEMINI_CLI_HOME": str(self.tmp)})
        self.assertEqual(code, wf.REFUSED)
        explicit = self.tmp / "g.md"
        code, out = self.cli("install-global", "--targets", "gemini", "--apply",
                             "--gemini-file", str(explicit),
                             env={**self.env, "GEMINI_CLI_HOME": str(self.tmp)})
        self.assertEqual(code, wf.OK, out)
        self.assertTrue(explicit.is_file())

    def test_missing_directory_refused(self):
        shutil.rmtree(self.home / ".codex")
        code, out = self.cli("install-global", "--targets", "codex", "--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("does not exist", out)
        self.assertFalse((self.home / ".codex").exists())

    def test_symlink_refused_unless_followed(self):
        real = self.tmp / "dotfiles" / "CLAUDE.md"
        real.parent.mkdir()
        real.write_text("dotfile rules\n")
        self.claude.symlink_to(real)
        code, out = self.cli("install-global", "--targets", "claude", "--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("symlink", out)
        code, out = self.cli("install-global", "--targets", "claude", "--apply",
                             "--follow-symlinks")
        self.assertEqual(code, wf.OK, out)
        self.assertTrue(self.claude.is_symlink())
        self.assertTrue(real.read_text().startswith("dotfile rules\n"))
        self.assertIn("agent-workflow:global", real.read_text())

    def test_hard_link_and_non_utf8_refused(self):
        self.claude.write_bytes(b"\xff\xfe bad")
        self.assertEqual(self.cli("plan-global", "--targets", "claude")[0], wf.REFUSED)
        self.codex.write_text("x\n")
        os.link(self.codex, self.tmp / "hardlink")
        code, out = self.cli("plan-global", "--targets", "codex")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("hard links", out)

    def test_uninstall_keeps_other_text_and_deletes_toolkit_only_file(self):
        self.claude.write_text("mine\n")
        self.cli("install-global", "--apply")
        code, out = self.cli("uninstall-global", "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertEqual(self.claude.read_text(), "mine\n")
        self.assertFalse(self.codex.exists())  # created by the toolkit, only managed content
        self.assertEqual(self.cli("uninstall-global", "--apply")[1].count("Nothing to do"), 1)

    def test_backup_and_restore(self):
        self.claude.write_text("before\n")
        code, out = self.cli("install-global", "--apply")
        bid = out.split("Backup id: ")[1].split()[0]
        manifest = json.loads((self.tmp / "state" / "backups" / bid / "manifest.json").read_text())
        self.assertEqual({e["target"] for e in manifest["entries"]
                          if not e["target"].startswith("skill:")}, {"claude", "codex"})
        self.assertIn(bid, self.cli("backups")[1])
        before = snapshot(self.home)
        self.assertEqual(self.cli("restore", bid)[0], wf.CHANGES)  # dry run
        self.assertEqual(before, snapshot(self.home))
        code, out = self.cli("restore", bid, "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertEqual(self.claude.read_text(), "before\n")
        self.assertFalse(self.codex.exists())
        for root in (self.home / ".claude" / "skills", self.home / ".agents" / "skills"):
            self.assertEqual(list(root.iterdir()), [])  # skill dirs removed, not left empty

    def test_restore_refuses_when_file_changed_since(self):
        self.claude.write_text("before\n")
        _, out = self.cli("install-global", "--targets", "claude", "--apply")
        bid = out.split("Backup id: ")[1].split()[0]
        with self.claude.open("a") as fh:
            fh.write("added later by the user\n")
        code, out = self.cli("restore", bid, "--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("added later", self.claude.read_text())
        self.assertEqual(self.cli("restore", bid, "--apply", "--force")[0], wf.OK)
        self.assertEqual(self.claude.read_text(), "before\n")


# --------------------------------------------------------------------------- project commands

def git(cwd, *argv):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                    *argv], check=True, capture_output=True)


@unittest.skipUnless(shutil.which("git"), "git is required")
class ProjectTests(Base):
    def repo(self, name="repo"):
        root = self.tmp / name
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        return root

    def test_bootstrap_empty_repo_dry_run_then_apply(self):
        root = self.repo()
        before = snapshot(root)
        code, out = self.cli("bootstrap-project", str(root))
        self.assertEqual(code, wf.CHANGES)
        self.assertEqual(before, snapshot(root))
        code, out = self.cli("bootstrap-project", str(root), "--apply")
        self.assertEqual(code, wf.OK, out)
        for rel in ("AGENTS.md", "CLAUDE.md", "docs/agent/PROJECT_STATE.md",
                    "docs/agent/ARCHITECTURE.md", "docs/agent/REVIEW_CHECKLIST.md",
                    "docs/agent/templates/TASK.md", "docs/agent/templates/HANDOFF.md"):
            self.assertTrue((root / rel).is_file(), rel)
        self.assertIn("@AGENTS.md", (root / "CLAUDE.md").read_text())
        self.assertFalse((root / "GEMINI.md").exists())  # Codex and Antigravity read AGENTS.md
        self.assertFalse((root / "docs/agent/MULTI_AGENT.md").exists())
        # Second run: nothing to do.
        snap = snapshot(root)
        code, out = self.cli("bootstrap-project", str(root), "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("Planned changes: none", out)
        self.assertEqual(snap, snapshot(root))
        # Generated output validates: TODO warnings only, no errors.
        findings = wf.check_project(root, self.home)
        self.assertEqual([f for f in findings if f[0] == "error"], [], findings)
        self.assertTrue(any("TODO(agent-workflow)" in m for _, m in findings))

    def test_multi_agent_doc_is_linked_from_agents_md(self):
        # New repo: the rendered AGENTS.md links MULTI_AGENT.md.
        fresh = self.repo("fresh")
        self.cli("bootstrap-project", str(fresh), "--apply", "--with-multi-agent")
        self.assertIn("(docs/agent/MULTI_AGENT.md)", (fresh / "AGENTS.md").read_text())
        self.assertEqual([f for f in wf.check_project(fresh, self.home)
                          if "managed block" in f[1] or f[0] == "error"], [])
        # Existing AGENTS.md bootstrapped without it, then rerun with it: the block updates.
        old = self.repo("old")
        (old / "AGENTS.md").write_text("# Rules\n")
        self.cli("bootstrap-project", str(old), "--apply")
        self.assertNotIn("MULTI_AGENT", (old / "AGENTS.md").read_text())
        code, out = self.cli("bootstrap-project", str(old), "--apply", "--with-multi-agent")
        self.assertEqual(code, wf.OK, out)
        text = (old / "AGENTS.md").read_text()
        self.assertIn("(docs/agent/MULTI_AGENT.md)", text)
        self.assertEqual(text.count("agent-workflow:project"), 2)  # one BEGIN, one END
        self.assertEqual([f for f in wf.check_project(old, self.home)
                          if "managed block" in f[1] or f[0] == "error"], [])
        # A later plain rerun keeps the link because the doc exists.
        code, out = self.cli("bootstrap-project", str(old), "--apply")
        self.assertIn("Planned changes: none", out)

    def test_bootstrap_detects_commands_without_inventing_them(self):
        root = self.repo()
        (root / "Makefile").write_text("test:\n\tgo test ./...\nlint:\n\tgolangci-lint run\n")
        (root / "go.mod").write_text("module example\n")
        self.cli("bootstrap-project", str(root), "--apply", "--adapters", "none")
        agents = (root / "AGENTS.md").read_text()
        self.assertIn("`make test`", agents)
        self.assertIn("go.mod", agents)
        self.assertIn("nothing run or verified", agents)
        self.assertFalse((root / "CLAUDE.md").exists())

    def test_bootstrap_existing_repo_is_additive(self):
        root = self.repo()
        agents_text = "# Existing rules\n\nUse tabs.\n"
        claude_text = "# Claude notes\nPrefer small diffs.\n"
        (root / "AGENTS.md").write_text(agents_text)
        (root / "CLAUDE.md").write_text(claude_text)
        (root / "docs").mkdir()
        (root / "docs" / "ARCHITECTURE.md").write_text("# Arch\n")
        code, out = self.cli("bootstrap-project", str(root), "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertTrue((root / "AGENTS.md").read_text().startswith(agents_text))
        self.assertTrue((root / "CLAUDE.md").read_text().startswith(claude_text))
        self.assertIn("@AGENTS.md", (root / "CLAUDE.md").read_text())
        self.assertIn("(docs/ARCHITECTURE.md)", (root / "AGENTS.md").read_text())
        self.assertFalse((root / "docs/agent/ARCHITECTURE.md").exists())
        self.assertEqual((root / "docs" / "ARCHITECTURE.md").read_text(), "# Arch\n")
        errors = [f for f in wf.check_project(root, self.home) if f[0] == "error"]
        self.assertEqual(errors, [])
        self.assertEqual(self.cli("bootstrap-project", str(root))[0], wf.OK)  # idempotent

    def test_bootstrap_claude_only_repo_does_not_create_second_canonical(self):
        root = self.repo()
        (root / "CLAUDE.md").write_text("# Project rules\n")
        code, out = self.cli("bootstrap-project", str(root), "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertFalse((root / "AGENTS.md").exists())
        self.assertFalse((root / "GEMINI.md").exists())
        self.assertIn("Codex will not see them", out)
        self.assertIn("agent-workflow:project", (root / "CLAUDE.md").read_text())

    def test_bootstrap_respects_symlinked_adapter(self):
        root = self.repo()
        (root / "AGENTS.md").write_text("# Rules\n")
        (root / "CLAUDE.md").symlink_to("AGENTS.md")
        code, out = self.cli("bootstrap-project", str(root), "--apply", "--adapters", "claude")
        self.assertEqual(code, wf.OK, out)
        self.assertTrue((root / "CLAUDE.md").is_symlink())
        self.assertIn("already imports AGENTS.md", out)

    def test_bootstrap_refuses_non_git_and_bad_markers(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        self.assertEqual(self.cli("bootstrap-project", str(plain))[0], wf.REFUSED)
        self.assertEqual(self.cli("bootstrap-project", str(plain), "--allow-non-git")[0],
                         wf.CHANGES)
        root = self.repo()
        (root / "AGENTS.md").write_text("<!-- END agent-workflow:project -->\n")
        before = snapshot(root)
        self.assertEqual(self.cli("bootstrap-project", str(root), "--apply")[0], wf.REFUSED)
        self.assertEqual(before, snapshot(root))

    def test_check_project_findings(self):
        root = self.repo()
        (root / "AGENTS.md").write_text("Rules. See [missing](docs/nope.md).\n{{PROJECT_NAME}}\n")
        (root / "CLAUDE.md").write_text("@AGENTS.md\n@docs/gone.md\n@loop.md\n")
        (root / ".claude").mkdir()
        (root / ".claude" / "CLAUDE.md").write_text("@../AGENTS.md\n")
        (root / "loop.md").write_text("@CLAUDE.md\n")
        (root / "GEMINI.md").write_text("```\n@ignored/in/fence.md\n```\n@./AGENTS.md\n")
        (root / ".gemini").mkdir()
        (root / ".gemini" / "settings.json").write_text('{"context": {"fileName": ["AGENTS.md", "GEMINI.md"]}}')
        (root / "AGENTS.override.md").write_text("x\n")
        code, out = self.cli("check-project", str(root))
        self.assertEqual(code, wf.CHANGES)
        for expected in ("link to docs/nope.md does not resolve", "@docs/gone.md does not resolve",
                         "import cycle", "via both", "loaded twice",
                         "unrendered template placeholder {{PROJECT_NAME}}",
                         "AGENTS.override.md: Codex reads it", "missing docs/agent/PROJECT_STATE.md"):
            self.assertIn(expected, out)
        self.assertNotIn("ignored/in/fence.md", out)

    def test_check_project_import_depth(self):
        root = self.repo()
        (root / "AGENTS.md").write_text("x\n")
        chain = ["CLAUDE.md", "a.md", "b.md", "c.md", "d.md", "e.md", "f.md"]
        for cur, nxt in zip(chain, chain[1:]):
            (root / cur).write_text(f"@AGENTS.md\n@{nxt}\n" if cur == "CLAUDE.md" else f"@{nxt}\n")
        (root / "f.md").write_text("end\n")
        _, out = self.cli("check-project", str(root))
        self.assertIn("import hops deep", out)

    def test_new_task(self):
        root = self.repo()
        self.cli("bootstrap-project", str(root), "--apply")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "init")
        code, out = self.cli("new-task", str(root), "T-1")
        self.assertEqual(code, wf.CHANGES)
        self.assertFalse((root / "docs/agent/tasks/T-1").exists())
        code, out = self.cli("new-task", str(root), "T-1", "--apply")
        self.assertEqual(code, wf.OK, out)
        task = (root / "docs/agent/tasks/T-1/TASK.md").read_text()
        self.assertIn("# Task T-1", task)
        self.assertIn("Branch: main", task)
        self.assertNotIn("{{", task)
        self.assertEqual(self.cli("new-task", str(root), "T-1", "--apply")[0], wf.REFUSED)
        self.assertEqual(self.cli("new-task", str(root), "../evil")[0], wf.REFUSED)
        errors = [f for f in wf.check_project(root, self.home) if f[0] == "error"]
        self.assertEqual(errors, [])


class GitHubTrackerTests(ProjectTests):
    def gh_repo(self, url="git@github.com:me/app.git"):
        root = self.repo()
        git(root, "remote", "add", "origin", url)
        return root

    def test_github_remote_detection(self):
        for url in ("git@github.com:me/app.git", "https://github.com/me/app",
                    "git@legacy.github.com:me/app.git", "ssh://git@github.com/me/app.git"):
            root = self.tmp / "r"
            root.mkdir()
            git(root, "init", "-q")
            git(root, "remote", "add", "origin", url)
            self.assertEqual(wf.github_remote(root), url)
            shutil.rmtree(root)
        root = self.repo()
        self.assertIsNone(wf.github_remote(root))
        git(root, "remote", "add", "origin", "git@gitlab.com:me/notgithub.com.git")
        self.assertIsNone(wf.github_remote(root))

    def test_bootstrap_with_github_remote_tracks_issues(self):
        root = self.gh_repo()
        code, out = self.cli("bootstrap-project", str(root))
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("tasks: GitHub issues (GitHub remote git@github.com:me/app.git", out)
        self.assertIn("gh label create", out)
        code, out = self.cli("bootstrap-project", str(root), "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertTrue((root / wf.ISSUE_TRACKER_DOC).is_file())
        self.assertTrue((root / wf.TRIAGE_LABELS_DOC).is_file())
        self.assertFalse((root / "docs/agent/templates").exists())
        agents = (root / "AGENTS.md").read_text()
        self.assertIn("- Tasks: GitHub issues on this repo", agents)
        state = (root / "docs/agent/PROJECT_STATE.md").read_text()
        self.assertIn("Per-task progress lives on the task's GitHub issue.", state)
        self.assertNotIn("{{", state)
        self.assertIn("## Agent skills", agents)
        self.assertIn(f"See [{wf.ISSUE_TRACKER_DOC}]({wf.ISSUE_TRACKER_DOC}).", agents)
        self.assertNotIn("docs/agent/tasks", agents)
        self.assertNotIn("{{", agents)
        self.assertEqual(wf.repo_tracker(root), "github")
        findings = wf.check_project(root, self.home)
        self.assertEqual([f for f in findings if f[0] == "error"], [], findings)
        self.assertFalse(any("managed block" in m for _, m in findings), findings)
        # Idempotent, and new-task points to issues instead.
        self.assertIn("Planned changes: none", self.cli("bootstrap-project", str(root))[1])
        code, out = self.cli("new-task", str(root), "T-1", "--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("gh issue create", out)

    def test_tracker_override_and_existing_agents_block(self):
        root = self.gh_repo()
        code, out = self.cli("bootstrap-project", str(root), "--apply", "--tracker", "local")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("from --tracker", out)
        self.assertTrue((root / "docs/agent/templates/TASK.md").is_file())
        self.assertFalse((root / wf.ISSUE_TRACKER_DOC).exists())
        # Switching an existing repo to issues updates the managed block in place.
        (root / "docs/agent/tasks/T-1").mkdir(parents=True)
        code, out = self.cli("bootstrap-project", str(root), "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("append block   AGENTS.md", out)
        self.assertIn("still says tasks live in docs/agent/tasks/", out)
        self.assertIn("docs/agent/tasks/ exists", out)
        self.assertIn("## Agent skills", (root / "AGENTS.md").read_text())
        findings = wf.check_project(root, self.home)
        self.assertFalse(any("managed block" in m for _, m in findings), findings)
        # A claude-only repo gets the block, with links relative to .claude/CLAUDE.md.
        other = self.tmp / "claude-only"
        other.mkdir()
        git(other, "init", "-q")
        (other / ".claude").mkdir()
        (other / ".claude/CLAUDE.md").write_text("# mine\n")
        self.cli("bootstrap-project", str(other), "--apply", "--tracker", "github")
        self.assertIn(f"(../{wf.ISSUE_TRACKER_DOC})", (other / ".claude/CLAUDE.md").read_text())
        errors = [f for f in wf.check_project(other, self.home) if f[0] == "error"]
        self.assertEqual(errors, [])

    def test_no_remote_stays_local(self):
        root = self.repo()
        code, out = self.cli("bootstrap-project", str(root), "--apply")
        self.assertIn("tasks: docs/agent/tasks/ files (no GitHub remote", out)
        self.assertFalse((root / "docs/agents").exists())
        self.assertEqual(wf.repo_tracker(root), "local")
        self.assertIn("Per-task progress lives in `docs/agent/tasks/<TASK-ID>/`.",
                      (root / "docs/agent/PROJECT_STATE.md").read_text())


class AntigravityAndPromptTests(Base):
    def add_agy(self):
        exe = self.bin / "agy"
        exe.write_text("#!/bin/sh\nexit 0\n")
        exe.chmod(0o755)

    def test_antigravity_is_a_default_target_when_agy_is_installed(self):
        self.add_agy()
        code, out = self.cli("install-global", "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("[antigravity]", out)
        self.assertEqual(wf.block_status(self.gemini.read_text(), "global", RULES), "current")
        self.assertEqual(self.cli("check-global")[0], wf.OK)

    def test_antigravity_and_gemini_share_one_file(self):
        self.add_agy()
        code, out = self.cli("plan-global", "--targets", "antigravity,gemini")
        self.assertIn("gemini: same file as antigravity", out)
        self.assertEqual(out.count("GEMINI.md\n"), 1)
        (self.home / ".gemini" / "AGENTS.md").write_text("x\n")
        self.assertIn("loads both files", self.cli("plan-global", "--targets", "antigravity")[1])

    def test_gemini_adapter_is_opt_in(self):
        root = self.tmp / "repo"
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        self.cli("bootstrap-project", str(root), "--apply", "--adapters", "claude,gemini")
        self.assertIn("@./AGENTS.md", (root / "GEMINI.md").read_text())
        self.assertIn("only needed for Gemini CLI", self.cli("check-project", str(root))[1])

    def test_prompt_command(self):
        for role in ("planner", "implementer", "reviewer", "takeover"):
            code, out = self.cli("prompt", role, "T-7")
            self.assertEqual(code, wf.OK)
            self.assertIn("docs/agent/tasks/T-7/", out)
            self.assertNotIn("<ID>", out)
        for ref in ("42", "#42"):
            code, out = self.cli("prompt", "takeover", ref)
            self.assertEqual(code, wf.OK, out)
            self.assertIn("Take over task #42.", out)
            self.assertIn("`gh issue view 42 --comments`", out)
            self.assertIn("a `## Handoff` comment on issue #42", out)
            self.assertNotIn("docs/agent/tasks", out)
            self.assertNotRegex(out, r"<(ID|TASK|REPORT)>")
        self.assertIn("`## Takeover`", self.cli("prompt", "takeover", "42")[1])
        self.assertEqual(self.cli("prompt", "planner", "#0")[0], wf.REFUSED)
        self.assertEqual(self.cli("prompt", "boss", "T-7")[0], wf.REFUSED)
        self.assertEqual(self.cli("prompt", "planner", "$(rm -rf x)")[0], wf.REFUSED)


class RegressionTests(Base):
    """Cases found by an independent review."""

    def repo(self):
        root = self.tmp / "repo"
        root.mkdir()
        git(root, "init", "-q", "-b", "main")
        return root

    def test_uninstall_through_followed_symlink_keeps_the_file(self):
        real = self.tmp / "dotfiles" / "CLAUDE.md"
        real.parent.mkdir()
        real.write_text("")
        self.claude.symlink_to(real)
        self.cli("install-global", "--targets", "claude", "--apply", "--follow-symlinks")
        code, out = self.cli("uninstall-global", "--targets", "claude", "--apply",
                             "--follow-symlinks")
        self.assertEqual(code, wf.OK, out)
        self.assertTrue(real.is_file())
        self.assertTrue(self.claude.is_symlink())

    def test_restore_refuses_symlink_and_hard_link(self):
        self.claude.write_text("before\n")
        _, out = self.cli("install-global", "--targets", "claude", "--apply")
        bid = out.split("Backup id: ")[1].split()[0]
        moved = self.tmp / "moved.md"
        self.claude.rename(moved)
        self.claude.symlink_to(moved)
        self.assertEqual(self.cli("restore", bid, "--apply")[0], wf.REFUSED)
        self.assertTrue(self.claude.is_symlink())
        self.claude.unlink()
        moved.rename(self.claude)
        os.link(self.claude, self.tmp / "hard")
        code, out = self.cli("restore", bid, "--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("hard links", out)

    def test_failed_write_rolls_back_everything(self):
        self.claude.write_text("mine\n")
        before = snapshot(self.home)
        real_write, calls = wf.atomic_write, []

        def flaky(path, data, mode=None):
            calls.append(path)
            if len(calls) == 2:
                raise PermissionError("simulated")
            real_write(path, data, mode)

        wf.atomic_write = flaky
        try:
            code, out = self.cli("install-global", "--apply")
        finally:
            wf.atomic_write = real_write
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("rolled back", out)
        self.assertEqual(self.claude.read_text(), "mine\n")
        self.assertFalse(self.codex.exists())
        self.assertEqual(self.cli("backups")[1].count("install-global"), 0)
        self.assertEqual(set(before), set(snapshot(self.home)))

    def test_unwritable_target_refused_before_any_write(self):
        self.claude.write_text("mine\n")
        (self.home / ".codex").chmod(0o555)
        self.addCleanup((self.home / ".codex").chmod, 0o755)
        if os.access(self.home / ".codex", os.W_OK):
            self.skipTest("running with privileges that ignore permissions")
        code, out = self.cli("install-global", "--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertEqual(self.claude.read_text(), "mine\n")

    def test_uninstall_is_byte_exact_for_files_ending_in_newlines(self):
        for original in ("mine\n", "mine\n\n", "a\r\nb\r\n"):
            with self.subTest(repr(original)):
                text, _ = wf.upsert_block(original, "global", "rules")
                self.assertEqual(wf.remove_block(text, "global")[0], original)

    def test_agents_symlinked_to_claude_creates_no_cycle(self):
        root = self.repo()
        (root / "CLAUDE.md").write_text("# Rules\n")
        (root / "AGENTS.md").symlink_to("CLAUDE.md")
        code, out = self.cli("bootstrap-project", str(root), "--apply", "--adapters", "claude")
        self.assertEqual(code, wf.OK, out)
        self.assertEqual((root / "CLAUDE.md").read_text(), "# Rules\n")
        errors = [f for f in wf.check_project(root, self.home) if f[0] == "error"]
        self.assertEqual(errors, [])
        self.assertNotIn("does not import", self.cli("check-project", str(root))[1])

    def test_dot_claude_only_gets_working_links(self):
        root = self.repo()
        (root / ".claude").mkdir()
        (root / ".claude" / "CLAUDE.md").write_text("# Rules\n")
        self.assertEqual(self.cli("bootstrap-project", str(root), "--apply")[0], wf.OK)
        self.assertIn("](../docs/agent/PROJECT_STATE.md)", (root / ".claude/CLAUDE.md").read_text())
        findings = wf.check_project(root, self.home)
        self.assertEqual([f for f in findings if f[0] == "error"], [], findings)
        self.assertFalse(any("stale" in m for _, m in findings), findings)

    def test_bootstrap_refuses_non_utf8_and_check_handles_dangling_links(self):
        root = self.repo()
        (root / "AGENTS.md").write_bytes("caf\xe9\n".encode("latin-1"))
        before = snapshot(root)
        self.assertEqual(self.cli("bootstrap-project", str(root), "--apply")[0], wf.REFUSED)
        self.assertEqual(before, snapshot(root))
        (root / "AGENTS.md").write_text("ok\n")
        (root / "CLAUDE.md").symlink_to("missing.md")
        code, out = self.cli("check-project", str(root))
        self.assertEqual(code, wf.CHANGES)
        self.assertIn("dangling symlink", out)

    def test_check_project_avoids_false_positives(self):
        root = self.repo()
        (root / "docs" / "my notes").mkdir(parents=True)
        (root / "docs" / "my notes" / "a.md").write_text("x\n")
        (root / "README.md").write_text("x\n")
        (root / "AGENTS.md").write_text(
            "We use @tanstack/react-query and email a@b.com.\n"
            "[notes](docs/my%20notes/a.md) [readme](/README.md) [web](https://example.com)\n"
            "```\nexport NAME={{USER_NAME}}\n```\n")
        (root / "CLAUDE.md").write_text("@AGENTS.md\n")
        findings = wf.check_project(root, self.home)
        self.assertEqual([f for f in findings if f[0] == "error"], [], findings)
        self.assertFalse(any("@imports" in m for _, m in findings), findings)

    def test_gemini_settings_with_comments(self):
        settings = self.home / ".gemini" / "settings.json"
        settings.write_text('{\n  // names\n  "context": {"fileName": ["AGENTS.md"]} /* x */\n}\n')
        self.assertEqual(wf.gemini_context_names(settings), ["AGENTS.md"])
        root = self.repo()
        (root / "AGENTS.md").write_text("x\n")
        code, out = self.cli("bootstrap-project", str(root), "--adapters", "gemini")
        self.assertIn("already includes AGENTS.md", out)
        self.assertNotIn("GEMINI.md  (", out)

    def test_bom_before_marker(self):
        text, _ = wf.upsert_block("", "global", "rules")
        self.assertEqual(wf.block_status("\ufeff" + text, "global", "rules"), "current")


# --------------------------------------------------------------------------- skills

SKILLS = sorted(wf.toolkit_skills())


def frontmatter(text: str) -> dict:
    head = text.split("---\n")[1]
    return dict(line.split(": ", 1) for line in head.strip().splitlines())


class SkillContentTests(unittest.TestCase):
    def test_skills_are_shipped_with_valid_frontmatter(self):
        self.assertEqual(SKILLS, ["task-handoff", "task-sizing"])
        for name, files in wf.toolkit_skills().items():
            text = files["SKILL.md"].decode("utf-8")
            self.assertTrue(text.startswith("---\n"), name)
            meta = frontmatter(text)
            self.assertEqual(meta["name"], name)
            self.assertTrue(0 < len(meta["description"]) <= 1024, name)
            self.assertNotIn(": ", meta["description"], "would need YAML quoting")
            self.assertNotIn("disable-model-invocation", meta, "the agent must reach it")

    def test_inlined_prompts_match_multi_agent(self):
        text = (wf.SKILLS_DIR / "task-sizing" / "SKILL.md").read_text(encoding="utf-8")
        found = dict(re.findall(r"^\*\*(\w+)\*\*\n```\n(.*?)\n```", text, re.M | re.S))
        prompts = wf.launch_prompts()
        self.assertEqual(set(found), {"Planner", "Reviewer"})
        for role, body in found.items():
            self.assertEqual(body, prompts[role.lower()], role)

    def test_prompts_require_severity_evidence_and_resolution_reports(self):
        prompts = wf.launch_prompts()
        for token in ("P0", "P1", "P2", "P3", "evidence"):
            self.assertIn(token, prompts["reviewer"])
        for token in ("contest", "fixed", "deferred"):
            self.assertIn(token, prompts["implementer"])
        self.assertIn("blocks only if it violates a requirement or gate", prompts["reviewer"])
        self.assertIn("goes to the human", prompts["implementer"])
        checklist = (wf.TEMPLATES / "REVIEW_CHECKLIST.md").read_text(encoding="utf-8")
        for token in ("P0", "P3", "evidence", "contest", "blocks only if it violates a requirement or gate",
                      "never force another round", "escalate to the owner"):
            self.assertIn(token, checklist)

    def test_skills_cover_both_trackers(self):
        sizing = (wf.SKILLS_DIR / "task-sizing" / "SKILL.md").read_text(encoding="utf-8")
        handoff = (wf.SKILLS_DIR / "task-handoff" / "SKILL.md").read_text(encoding="utf-8")
        for text in (sizing, handoff):
            self.assertIn(wf.ISSUE_TRACKER_DOC, text)
            self.assertIn("docs/agent/tasks/<ID>/", text)
        self.assertIn("to-tickets", sizing)
        self.assertIn("blocked-by", sizing)
        self.assertIn("gh issue comment <n>", handoff)
        tracker = (wf.TEMPLATES / "issue-tracker-github.md").read_text(encoding="utf-8")
        for op in ("--add-sub-issue", "--add-blocked-by", "--add-assignee @me", "## Handoff"):
            self.assertIn(op, tracker)

    def test_the_switch_note_names_the_confirmation_destination(self):
        gh = wf.confirm_note("42")
        self.assertIn("comment on issue #42", gh)
        self.assertIn("read the handoff the latest `## Handoff` comment on issue #42", gh)
        self.assertNotIn("TAKEOVER.md", gh)
        self.assertIn("handoff file is fine", gh)
        local = wf.confirm_note("t3")
        self.assertNotIn("TAKEOVER.md", local)  # #101 review 5: the issue names HANDOFF.md
        self.assertIn("section appended to docs/agent/tasks/t3/HANDOFF.md (keep it", local)
        self.assertIn("read the handoff docs/agent/tasks/t3/HANDOFF.md.", local)
        self.assertIn("`git status --short -- . ':(exclude,literal)docs/agent/tasks/t3/HANDOFF.md'`",
                      local)
        self.assertIn("compare both", local)
        self.assertIn("(no `HEAD:` line)", local)

    def test_handoff_skill_waits_for_the_takeover_confirmation(self):
        text = (wf.SKILLS_DIR / "task-handoff" / "SKILL.md").read_text(encoding="utf-8")
        for need in ("`## Takeover`", "Edit nothing before it", "only read-only commands",
                     "don't launch another", "even if aw checked the handoff",
                     "a section appended to `HANDOFF.md`", "keeping its `## Takeover` sections",
                     "status minus the handoff file", "compare both", "session address",
                     "A coordinator instead launches it directly (step 8, no release, record or claim)",
                     "a coordinator's: your prompt", "a message to your prompt's address",
                     "(no `HEAD:` line)", "never the handoff file itself",
                     "count the `## Takeover` receipts naming your HEAD",
                     "wait up to 10 minutes for a new one"):
            self.assertIn(need, text)
        self.assertNotIn("TAKEOVER.md", text)

    def test_always_loaded_text_stays_within_word_budgets(self):
        # These load into agent sessions (the rules every session, a skill on each use),
        # so every word costs tokens. Raise a budget only deliberately.
        budgets = {wf.RULES_FILE: 650,
                   wf.SKILLS_DIR / "task-sizing" / "SKILL.md": 900,
                   wf.SKILLS_DIR / "task-handoff" / "SKILL.md": 650}
        for path, budget in budgets.items():
            words = len(path.read_text(encoding="utf-8").split())
            self.assertLessEqual(words, budget, f"{path.name}: {words} words")
        for name, files in wf.toolkit_skills().items():  # descriptions load in every session
            words = len(frontmatter(files["SKILL.md"].decode("utf-8"))["description"].split())
            self.assertLessEqual(words, 70, f"{name} description: {words} words")

    def test_full_context_hands_off_to_a_fresh_session(self):
        hygiene = RULES.split("## Session hygiene")[1].split("##")[0]
        self.assertIn("smart zone", hygiene)
        self.assertIn("write the handoff and launch a fresh session to continue it", hygiene)
        self.assertNotIn("When context grows, compact it", hygiene)
        handoff = (wf.SKILLS_DIR / "task-handoff" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("Promote the task to Normal", handoff)
        self.assertIn("git merge-base HEAD", handoff)


class SkillInstallTests(Base):
    def setUp(self):
        super().setUp()
        self.cskills = self.home / ".claude" / "skills"
        self.askills = self.home / ".agents" / "skills"

    def test_install_writes_both_roots_and_is_idempotent(self):
        before = snapshot(self.home)
        code, out = self.cli("plan-global")
        self.assertEqual(code, wf.CHANGES)
        self.assertEqual(before, snapshot(self.home))
        self.assertIn("[skills: claude]", out)
        self.assertIn("[skills: codex]", out)
        code, out = self.cli("install-global", "--apply")
        self.assertEqual(code, wf.OK, out)
        for root in (self.cskills, self.askills):
            for name in SKILLS:
                d = root / name
                self.assertEqual((d / "SKILL.md").read_bytes(),
                                 (wf.SKILLS_DIR / name / "SKILL.md").read_bytes())
                marker = json.loads((d / wf.SKILL_MARKER).read_text())
                self.assertEqual(set(marker["files"]), {"SKILL.md"})
        code, out = self.cli("check-global")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("task-sizing current", out)
        after = snapshot(self.home)
        self.assertIn("Nothing to do", self.cli("install-global", "--apply")[1])
        self.assertEqual(after, snapshot(self.home))

    def test_shared_root_is_planned_once(self):
        exe = self.bin / "agy"
        exe.write_text("#!/bin/sh\nexit 0\n")
        exe.chmod(0o755)
        _, out = self.cli("plan-global")
        self.assertEqual(out.count(str(self.askills)), 1)
        self.assertIn("[skills: codex, antigravity]", out)

    def test_skip_skills_leaves_skill_dirs_alone(self):
        code, out = self.cli("install-global", "--apply", "--skip-skills")
        self.assertEqual(code, wf.OK, out)
        self.assertFalse(self.cskills.exists())
        self.assertFalse(self.askills.exists())
        self.assertEqual(self.cli("check-global", "--skip-skills")[0], wf.OK)
        code, out = self.cli("check-global")
        self.assertEqual(code, wf.CHANGES)
        self.assertIn("task-sizing missing", out)

    def test_stale_skill_is_updated_in_place(self):
        self.cli("install-global", "--apply")
        old_marker = self.askills / "task-sizing" / wf.SKILL_MARKER
        marker = json.loads(old_marker.read_text())
        # Simulate an install from an older toolkit: different content, recorded faithfully.
        (self.askills / "task-sizing" / "SKILL.md").write_text("old version\n")
        (self.askills / "task-sizing" / "old.md").write_text("dropped since\n")
        marker["files"] = {"SKILL.md": wf.sha256_bytes(b"old version\n"),
                           "old.md": wf.sha256_bytes(b"dropped since\n")}
        old_marker.write_text(json.dumps(marker))
        code, out = self.cli("check-global")
        self.assertIn("task-sizing stale", out)
        code, out = self.cli("install-global", "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("task-sizing: update in place", out)
        self.assertFalse((self.askills / "task-sizing" / "old.md").exists())
        self.assertEqual(self.cli("check-global")[0], wf.OK)

    def test_hand_edited_skill_refused_unless_forced(self):
        self.cli("install-global", "--apply")
        edited = self.cskills / "task-sizing" / "SKILL.md"
        edited.write_text("my own tweaks\n")
        self.assertIn("task-sizing modified", self.cli("check-global")[1])
        self.cli("install-global", "--skip-skills", "--apply")
        self.claude.write_text("changed rules\n")  # rules out of date too
        before = snapshot(self.home)
        code, out = self.cli("install-global", "--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("--force-modified", out)
        self.assertEqual(before, snapshot(self.home))  # nothing written anywhere
        code, out = self.cli("install-global", "--apply", "--force-modified")
        self.assertEqual(code, wf.OK, out)
        self.assertNotIn("my own tweaks", edited.read_text())

    def test_foreign_skill_dir_or_symlink_refuses_everything(self):
        (self.askills / "task-sizing").mkdir(parents=True)
        (self.askills / "task-sizing" / "SKILL.md").write_text("someone else's skill\n")
        before = snapshot(self.home)
        code, out = self.cli("install-global", "--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("not installed by agent-workflow", out)
        self.assertEqual(before, snapshot(self.home))
        shutil.rmtree(self.askills / "task-sizing")
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        (self.askills / "task-sizing").symlink_to(elsewhere)
        code, out = self.cli("install-global", "--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("symlink", out)

    def test_claude_skill_linked_to_shared_root_is_accepted(self):
        # A common setup: ~/.claude/skills/<name> symlinks into ~/.agents/skills/<name>.
        self.cskills.mkdir()
        for name in SKILLS:
            (self.cskills / name).symlink_to(self.askills / name)
        code, out = self.cli("install-global", "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("which is managed there", out)
        self.assertTrue((self.cskills / "task-sizing").is_symlink())
        self.assertTrue((self.askills / "task-sizing" / "SKILL.md").is_file())
        code, out = self.cli("check-global")
        self.assertEqual(code, wf.OK, out)
        code, out = self.cli("uninstall-global", "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertTrue((self.cskills / "task-sizing").is_symlink())  # link left alone

    def test_uninstall_removes_only_installed_files(self):
        self.cli("install-global", "--apply")
        extra = self.askills / "task-sizing" / "notes.md"
        extra.write_text("mine\n")
        (self.askills / "other-skill").mkdir()
        code, out = self.cli("uninstall-global", "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("keeps files it did not install: notes.md", out)
        self.assertEqual(extra.read_text(), "mine\n")
        self.assertEqual(sorted(p.name for p in (self.askills / "task-sizing").iterdir()),
                         ["notes.md"])
        self.assertFalse((self.cskills / "task-sizing").exists())
        self.assertTrue((self.askills / "other-skill").is_dir())
        self.assertIn("Nothing to do", self.cli("uninstall-global", "--apply")[1])

    def test_restore_after_uninstall_recreates_skill_dirs(self):
        self.cli("install-global", "--apply")
        installed = snapshot(self.home)
        _, out = self.cli("uninstall-global", "--apply")
        self.assertFalse((self.askills / "task-sizing").exists())
        bid = out.split("Backup id: ")[1].split()[0]
        code, out = self.cli("restore", bid, "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertEqual(self.cli("check-global")[0], wf.OK)
        restored = snapshot(self.home)
        for path, (mode, _, data) in installed.items():
            self.assertEqual((restored[path][0], restored[path][2]), (mode, data), path)

    def test_missing_claude_home_refused(self):
        shutil.rmtree(self.home / ".claude")
        code, out = self.cli("install-global", "--targets", "codex", "--apply")
        self.assertEqual(code, wf.OK, out)  # the codex-only install needs no Claude home
        code, out = self.cli("plan-global", "--targets", "claude")
        self.assertEqual(code, wf.REFUSED)


class RouteTests(Base):
    def kv(self, *argv):
        code, out = self.cli("route", *argv)
        return code, dict(line.split(": ", 1) for line in out.splitlines() if ": " in line)

    def test_every_kind_prints_provider_model_effort(self):
        for kind in wf.ROUTES:
            code, kv = self.kv(kind)
            self.assertEqual(code, wf.OK, kind)
            self.assertEqual(kv["kind"], kind)
            for key in ("agent", "model", "effort", "mode", "overridden"):
                self.assertTrue(kv[key], (kind, key))
            self.assertEqual(kv["overridden"], "none")

    def test_unknown_kind_refused_with_valid_list(self):
        code, out = self.cli("route", "nope")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("plan-complex", out)

    def test_overrides_win_and_are_reported(self):
        code, kv = self.kv("fix", "--model", "m1", "--effort", "max")
        self.assertEqual((kv["agent"], kv["model"], kv["effort"]), ("codex", "m1", "max"))
        self.assertEqual(kv["overridden"], "model, effort")
        code, kv = self.kv("fix", "--agent", "claude")  # table model belongs to codex
        self.assertEqual((kv["agent"], kv["model"]), ("claude", "provider default"))
        self.assertEqual(kv["overridden"], "agent")

    def test_override_with_a_newline_is_refused(self):
        self.assertEqual(self.cli("route", "fix", "--model", "x\nagent: bogus")[0], wf.REFUSED)
        self.assertEqual(self.cli("route", "fix", "--effort", "a b")[0], wf.REFUSED)
        for flag in ("--agent", "--model", "--effort"):
            self.assertEqual(self.cli("route", "fix", flag, "")[0], wf.REFUSED, flag)
        self.assertEqual(self.cli("start", "t", "--kind", "plan", "--agent", "", "x",
                                  "--dry-run")[0], wf.REFUSED)
        self.assertEqual(self.cli("route", "fix", "--model", "x\u2028agent:bogus")[0],
                         wf.REFUSED)

    def test_escalate_is_the_next_tier_and_stops_at_the_top(self):
        _, base = self.kv("fix")
        code, up = self.kv("fix", "--escalate")
        self.assertEqual(code, wf.OK)
        self.assertEqual(up["escalated"], "yes")
        self.assertNotEqual((base["model"], base["effort"]), (up["model"], up["effort"]))
        self.assertEqual(self.cli("route", "architecture", "--escalate")[0], wf.REFUSED)

    def test_effort_is_passed_only_for_clis_with_a_flag(self):
        self.assertTrue(self.kv("plan")[1]["effort_passed"].startswith("yes"))
        self.assertTrue(self.kv("fix")[1]["effort_passed"].startswith("yes"))
        self.assertFalse(self.kv("fix", "--agent", "gemini", "--model", "m", "--effort", "high")[1]
                         ["effort_passed"].startswith("yes"))
        no_effort = self.kv("fix", "--agent", "claude", "--model", "opusplan")[1]
        self.assertEqual(no_effort["effort_passed"], "no, no effort set")

    def test_route_agents_are_known_clis(self):
        for tiers in wf.ROUTES.values():
            for agent, *_ in tiers:
                self.assertIn(agent, wf.CLIS)


@unittest.skipUnless(shutil.which("git"), "git is required")
class RoutingBase(Base):
    """A temp git repo as cwd, so no real project routing.json is read."""

    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "proj"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
            "commit", "-q", "--allow-empty", "-m", "init")
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)
        self.gfile = self.home / ".config" / "agent-workflow" / "routing.json"
        self.pfile = self.repo / ".agent-workflow" / "routing.json"

    def put(self, path, doc):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(doc if isinstance(doc, str) else json.dumps(doc), "utf-8")

    def kv(self, *argv):
        code, out = self.cli("route", *argv)
        return code, dict(line.split(": ", 1) for line in out.splitlines() if ": " in line)


class RoleResolutionTests(RoutingBase):
    def test_every_role_resolves_under_each_preset(self):
        for preset in wfroles.PRESETS:
            for role in wfroles.ROLES:
                code, kv = self.kv("--role", role, "--preset", preset)
                want = wfroles.BUILTIN[preset][role]
                self.assertEqual(code, wf.OK, (preset, role))
                self.assertEqual((kv["agent"], kv["model"], kv["effort"]), want)

    def test_documented_example(self):
        code, kv = self.kv("--role", "reviewer", "--preset", "deep")
        self.assertEqual((kv["agent"], kv["model"], kv["effort"]),
                         ("claude", "claude-opus-5-5", "high"))
        self.assertEqual(kv["sources"], "agent=preset, model=preset, effort=preset")
        self.assertEqual(kv["preset_source"], "flag")

    def test_precedence_flag_project_global_preset(self):
        self.put(self.gfile, {"presets": {"balanced": {"reviewer": {"effort": "low"}}}})
        code, kv = self.kv("--role", "reviewer")
        self.assertEqual((kv["effort"], kv["sources"]), (
            "low", "agent=preset, model=preset, effort=global"))
        self.assertIn(str(self.gfile), kv["config"])
        self.put(self.pfile, {"presets": {"balanced": {"reviewer": {"effort": "medium"}}}})
        code, kv = self.kv("--role", "reviewer")
        self.assertEqual((kv["effort"], kv["sources"]), (
            "medium", "agent=preset, model=preset, effort=project"))
        self.assertEqual(kv["config"], f"{self.gfile}, {self.pfile}")
        code, kv = self.kv("--role", "reviewer", "--effort", "max")
        self.assertEqual((kv["effort"], kv["sources"], kv["overridden"]), (
            "max", "agent=preset, model=preset, effort=flag", "effort"))

    def test_preset_selected_by_project_then_global_then_default(self):
        self.assertEqual(self.kv("--role", "smol")[1]["preset_source"], "default")
        self.put(self.gfile, {"preset": "eco"})
        kv = self.kv("--role", "smol")[1]
        self.assertEqual((kv["preset"], kv["preset_source"]), ("eco", "global"))
        self.put(self.pfile, {"preset": "deep"})
        kv = self.kv("--role", "smol")[1]
        self.assertEqual((kv["preset"], kv["preset_source"]), ("deep", "project"))
        kv = self.kv("--role", "smol", "--preset", "eco")[1]
        self.assertEqual((kv["preset"], kv["preset_source"]), ("eco", "flag"))

    def test_provider_change_resets_model_and_effort_and_null_is_default(self):
        self.put(self.gfile, {"presets": {"custom": {"implementer": {"provider": "claude"}}}})
        kv = self.kv("--role", "implementer", "--preset", "custom")[1]
        self.assertEqual((kv["agent"], kv["model"], kv["effort"]),
                         ("claude", "provider default", "provider default"))
        self.put(self.pfile, {"presets": {"custom": {"implementer": {"model": "m1"}}}})
        kv = self.kv("--role", "implementer", "--preset", "custom")[1]
        self.assertEqual((kv["agent"], kv["model"]), ("claude", "m1"))
        self.put(self.gfile, {"presets": {"custom": {"implementer": {"model": None}}}})
        self.pfile.unlink()
        kv = self.kv("--role", "implementer", "--preset", "custom")[1]
        self.assertEqual((kv["model"], kv["effort"]), ("provider default", "medium"))
        kv = self.kv("--role", "implementer", "--agent", "claude")[1]
        self.assertEqual((kv["model"], kv["effort"]), ("provider default",) * 2)

    def test_project_layer_is_the_git_toplevel_of_a_subdirectory(self):
        self.put(self.pfile, {"preset": "eco"})
        sub = self.repo / "a" / "b"
        sub.mkdir(parents=True)
        os.chdir(sub)
        self.assertEqual(self.kv("--role", "smol")[1]["preset"], "eco")

    def test_xdg_config_home_is_honoured(self):
        xdg = self.tmp / "xdg"
        self.put(xdg / "agent-workflow" / "routing.json", {"preset": "eco"})
        self.env["XDG_CONFIG_HOME"] = str(xdg)
        self.assertEqual(self.kv("--role", "smol")[1]["preset"], "eco")

    def test_no_git_repo_means_no_project_layer(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        os.chdir(outside)
        self.assertEqual(self.kv("--role", "smol")[0], wf.OK)


class RoleRouteTests(RoutingBase):
    def test_no_arguments_is_role_default(self):
        code, kv = self.kv()
        self.assertEqual((code, kv["role"], kv["preset"], kv["escalated"]),
                         (wf.OK, "default", "balanced", "no"))

    def test_escalate_moves_one_preset_up(self):
        kv = self.kv("--role", "reviewer", "--preset", "eco", "--escalate")[1]
        self.assertEqual((kv["preset"], kv["escalated"], kv["effort"]), ("balanced", "yes", "high"))
        kv = self.kv("--role", "reviewer", "--escalate")[1]
        self.assertEqual(kv["preset"], "deep")
        for argv, text in ((("--role", "smol", "--preset", "deep", "--escalate"), "already deep"),
                           (("--role", "smol", "--preset", "custom", "--escalate"), "--preset")):
            code, out = self.cli("route", *argv)
            self.assertEqual(code, wf.REFUSED)
            self.assertIn(text, out)

    def test_effort_advisory_for_an_agent_without_an_effort_path(self):
        code, kv = self.kv("--role", "reviewer", "--agent", "gemini", "--model", "m",
                           "--effort", "high")
        self.assertEqual(code, wf.OK)
        self.assertTrue(kv["effort_passed"].startswith("no, advisory"), kv)
        self.assertEqual(kv["overridden"], "agent, model, effort")

    def test_override_tokens_are_checked(self):
        for flag in ("--agent", "--model", "--effort"):
            self.assertEqual(self.cli("route", "--role", "smol", flag, "a b")[0], wf.REFUSED)
            self.assertEqual(self.cli("route", "--role", "smol", flag, "")[0], wf.REFUSED)

    def test_classifier_output_and_tiers(self):
        code, kv = self.kv()
        self.assertNotIn("tier", kv)
        code, kv = self.kv("--failures", "0")
        self.assertEqual((kv["tier"], kv["score"], kv["role"]), ("small", "0", "smol"))
        code, kv = self.kv("--ambiguity", "medium", "--components", "2", "--failures", "1")
        self.assertEqual((kv["tier"], kv["score"], kv["role"]), ("normal", "4", "default"))
        self.assertEqual(kv["signals"], "ambiguity=medium(+1), components=2(+1), "
                         "dependencies=low(+0), risk=low(+0), public_interface=no(+0), "
                         "failures=1(+2)")
        self.assertIn("score 4 is 1..4, so normal", kv["why"])
        code, kv = self.kv("--risk", "high", "--components", "3")
        self.assertEqual((kv["tier"], kv["score"], kv["role"]), ("risky", "6", "deep"))
        self.assertIn(">= 5", kv["why"])

    def test_each_single_risky_trigger(self):
        for argv in (("--risk", "high"), ("--public-interface",), ("--ambiguity", "high"),
                     ("--failures", "2")):
            kv = self.kv(*argv)[1]
            self.assertEqual((kv["tier"], kv["role"]), ("risky", "deep"), argv)

    def test_classifier_uses_the_active_preset(self):
        kv = self.kv("--failures", "0", "--preset", "eco")[1]
        self.assertEqual((kv["agent"], kv["model"]), ("antigravity", "gemini-4-hydrogen"))

    def test_mode_refusals(self):
        for argv, text in ((("fix", "--role", "smol"), "fixed ROUTES table"),
                           (("fix", "--preset", "eco"), "fixed ROUTES table"),
                           (("fix", "--risk", "low"), "fixed ROUTES table"),
                           (("fix", "--failures", "0"), "fixed ROUTES table"),
                           (("--role", "smol", "--risk", "low"), "drop --role"),
                           (("--risk", "low", "--escalate"), "--failures N"),
                           (("--components", "0"), "components"),
                           (("--failures", "-1"), "failures")):
            code, out = self.cli("route", *argv)
            self.assertEqual(code, wf.REFUSED, argv)
            self.assertIn(text, out, argv)

    def test_unknown_role_or_preset_is_an_argparse_error(self):
        for argv in (("--role", "boss"), ("--preset", "fast"), ("--risk", "huge")):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as c:
                self.cli("route", *argv)
            self.assertEqual(c.exception.code, 2)

    def test_invalid_configs_are_refused_with_file_and_key_path(self):
        cases = {
            "{": "cannot read as JSON",
            '{"preset": "a", "preset": "b"}': "duplicate",
            '{"preset": NaN}': "cannot read as JSON",
            "[]": "JSON object",
            '{"colour": 1}': "unknown key",
            '{"version": true}': "version",
            '{"preset": "fast"}': "preset must be",
            '{"presets": {"fast": {}}}': "presets.fast",
            '{"presets": {"eco": {"boss": {"effort": "low"}}}}': "presets.eco.boss",
            '{"presets": {"eco": {"smol": {}}}}': "presets.eco.smol",
            '{"presets": {"eco": {"smol": {"speed": 1}}}}': "presets.eco.smol",
            '{"presets": {"eco": {"smol": {"provider": "gpt"}}}}': "presets.eco.smol.provider",
            '{"presets": {"eco": {"smol": {"model": "a b"}}}}': "presets.eco.smol.model",
            '{"presets": {"eco": {"smol": {"effort": 3}}}}': "presets.eco.smol.effort",
            "x" * (wf.ROUTING_MAX_BYTES + 1): "larger than",
        }
        for where in (self.gfile, self.pfile):
            for text, want in cases.items():
                self.put(where, text)
                code, out = self.cli("route", "--role", "smol")
                self.assertEqual(code, wf.REFUSED, text[:40])
                self.assertIn(str(where), out)
                self.assertIn(want, out)
            where.unlink()

    def test_config_that_is_not_a_regular_file_is_refused(self):
        self.gfile.parent.mkdir(parents=True)
        self.gfile.mkdir()
        code, out = self.cli("route", "--role", "smol")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn(str(self.gfile), out)

    def test_kind_path_ignores_routing_config_and_is_identical(self):
        before = {k: self.cli("route", k) for k in wf.ROUTES}
        self.put(self.gfile, "not json")
        self.put(self.pfile, '{"preset": "nope"}')
        for kind in wf.ROUTES:
            self.assertEqual(self.cli("route", kind), before[kind], kind)
            self.assertEqual(before[kind][0], wf.OK)
            self.assertEqual(self.cli("route", kind, "--escalate")[0],
                             wf.OK if len(wf.ROUTES[kind]) > 1 else wf.REFUSED)


class RoleStartTests(RoutingBase):
    def setUp(self):
        super().setUp()
        self.log = self.tmp / "orca.log"
        orca = self.bin / "orca"
        orca.write_text('#!/bin/sh\n' + SHOW_OK + '\nfor a in "$@"; do printf \'%s\\n--\\n\' "$a"; '
                        'done > "$ORCA_LOG"\nexit 0\n')
        orca.chmod(0o755)
        self.env["ORCA_LOG"] = str(self.log)

    def orca_args(self):
        return self.log.read_text().split("\n--\n")[:-1]

    def test_start_role_launches_the_routed_agent(self):
        code, out = self.cli("start", "t", "--role", "reviewer", "--preset", "deep", "x")
        self.assertEqual(code, wf.OK, out)
        args = self.orca_args()
        self.assertEqual(args[args.index("--agent") + 1], "claude")
        self.assertEqual(args[args.index("--model") + 1], "claude-opus-5-5")
        self.assertEqual(args[args.index("--effort") + 1], "high")
        self.assertIn("Task t: x", args[args.index("--prompt") + 1])
        self.assertIn("Route role reviewer (preset deep, flag): claude, model claude-opus-5-5, "
                      "effort high (passed); overridden: none", out)

    def test_start_role_uses_the_project_layer_of_repo(self):
        self.put(self.pfile, {"presets": {"balanced": {"implementer": {"effort": "high"}}}})
        os.chdir(self.tmp)
        code, out = self.cli("start", "t", "--role", "implementer", "--repo", str(self.repo), "x")
        self.assertEqual(code, wf.OK, out)
        args = self.orca_args()
        self.assertEqual(args[args.index("--effort") + 1], "high")
        self.assertIn("(preset balanced, default)", out)

    def test_start_role_agent_override_and_advisory_effort(self):
        code, out = self.cli("start", "t", "--role", "reviewer", "--agent", "gemini", "--model",
                             "m", "--effort", "high", "x")
        self.assertEqual(code, wf.OK, out)
        args = self.orca_args()
        self.assertEqual(args[args.index("--agent") + 1], "gemini")
        self.assertNotIn("--effort", args)
        self.assertIn("advisory", out)
        self.assertIn("overridden: agent, model, effort", out)

    def test_start_role_refusals(self):
        for argv, text in ((("t", "--role", "smol", "--kind", "fix", "x"), "give one"),
                           (("t", "codex", "--preset", "eco", "x"), "--preset needs --role"),
                           (("t", "--role", "smol", "--effort", "a b", "x"), "--effort")):
            code, out = self.cli("start", *argv)
            self.assertEqual(code, wf.REFUSED, argv)
            self.assertIn(text, out)
        self.assertFalse(self.log.exists())

    def test_start_role_intermixed_options(self):
        code, out = self.cli("start", "t", "--role", "smol", "--dry-run", "do it")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("Task t: do it", out)

    def test_start_role_budget_role(self):
        self.assertEqual(wf.ROLE_BUDGET["planner"], "planner")
        self.assertEqual(wf.ROLE_BUDGET.get("verifier", "implementer"), "implementer")

    def test_start_kind_ignores_routing_config(self):
        self.put(self.gfile, "not json")
        self.put(self.pfile, "{")
        code, out = self.cli("start", "t", "--kind", "plan", "x", "--dry-run")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("Route plan: claude", out)

    def test_review_fixes_old_abbreviations_stay_unambiguous(self):
        for argv in (("route", "fix", "--a", "codex"),
                     ("start", "t", "--kind", "plan", "x", "--dry-run", "--pr", "eco")):
            code, out = self.cli(*argv)
            self.assertEqual(code, wf.OK, (argv, out))
        self.assertIn("agent: codex", self.cli("route", "fix", "--a", "codex")[1])
        self.assertIn("Route role smol", self.cli("start", "t", "--role", "smol", "x",
                                                 "--dry-run")[1])

    def test_review_fixes_a_surrogate_key_is_refused_not_a_crash(self):
        for text, want in (('{"presets": {"\\ud800": {}}}', "presets.\\ud800"),
                           ('{"presets": {"eco": {"\\ud800": {"effort": "low"}}}}',
                            "presets.eco.\\ud800")):
            self.put(self.gfile, text)
            code, out = self.cli("route", "--role", "smol")
            self.assertEqual(code, wf.REFUSED)
            self.assertIn(str(self.gfile), out)
            self.assertIn(want, out)


class ConfiguredRoleTests(RoleStartTests):
    """#57 addendum: review, switch and plain start default to the configured roles."""
    handed: set

    def setUp(self):
        super().setUp()
        self.handed = set()
    ROLES = {"roles": {
        "implementer": {"provider": "codex", "model": "gpt-6.2-sol", "effort": "medium"},
        "reviewer": {"provider": "claude", "model": "claude-opus-5-5", "effort": "high"}}}

    def dry(self, *argv):
        if argv[0] == "switch":  # a switch needs the old writer's verified handoff
            self.handed_off(argv[1]) if argv[1] not in self.handed else None
            self.handed.add(argv[1])
        code, out = self.cli(*argv, "--dry-run")
        return code, out

    def opts(self, out):
        line = [l for l in out.splitlines() if l.startswith("$ orca")][-1]
        return {k: v for k, v in re.findall(r"--(agent|model|effort) (\S+)", line)}

    def test_unconfigured_commands_are_unchanged(self):
        want = {c: self.dry(*c) for c in (("review", "57", "codex"), ("switch", "57", "codex"),
                                          ("start", "57", "codex", "x"),
                                          ("start", "57", "claude", "x"))}
        self.put(self.gfile, {"preset": "deep"})
        for c, res in want.items():
            self.assertEqual(self.dry(*c), res, c)
            self.assertEqual(res[0], wf.OK)
            self.assertNotIn("Role ", res[1])
        self.assertEqual(self.opts(want[("start", "57", "claude", "x")][1])["model"], "opusplan")

    def test_configured_roles_fill_missing_agent(self):
        self.put(self.gfile, self.ROLES)
        code, out = self.dry("review", "57")
        self.assertEqual((code, self.opts(out)), (wf.OK, {
            "agent": "claude", "model": "claude-opus-5-5", "effort": "high"}), out)
        self.assertIn("Role reviewer (preset balanced, default): claude", out)
        for argv in (("switch", "57"), ("start", "57")):
            code, out = self.dry(*argv)
            self.assertEqual((code, self.opts(out)), (wf.OK, {
                "agent": "codex", "model": "gpt-6.2-sol", "effort": "medium"}), out)

    def test_reverse_direction(self):
        self.put(self.gfile, {"roles": {"implementer": {"provider": "claude", "model": "m1"},
                                        "reviewer": {"provider": "codex", "model": "m2"}}})
        self.assertEqual(self.opts(self.dry("review", "57")[1])["agent"], "codex")
        self.assertEqual(self.opts(self.dry("switch", "57")[1])["agent"], "claude")

    def test_cli_wins(self):
        self.put(self.gfile, self.ROLES)
        out = self.dry("review", "57", "codex")[1]
        self.assertEqual(self.opts(out), {"agent": "codex"})
        out = self.dry("review", "57", "claude", "--effort", "low")[1]
        self.assertEqual(self.opts(out), {"agent": "claude", "model": "claude-opus-5-5",
                                          "effort": "low"})
        out = self.dry("start", "57", "claude", "x")[1]  # not the implementer's provider
        self.assertEqual(self.opts(out)["model"], "opusplan")

    def test_agent_after_an_option_still_parses(self):
        for cmd in ("review", "switch"):
            if cmd == "switch":
                self.handed_off("57")
            code, out = self.cli(cmd, "57", "--dry-run", "codex")
            self.assertEqual((code, self.opts(out)["agent"]), (wf.OK, "codex"), out)

    def test_project_layers_override_global(self):
        self.put(self.gfile, self.ROLES)
        self.put(self.pfile, {"roles": {"reviewer": {"model": "p-roles"}},
                              "presets": {"balanced": {"reviewer": {"model": "p-preset"}}}})
        self.assertEqual(self.opts(self.dry("review", "57")[1])["model"], "p-preset")
        self.put(self.pfile, {"roles": {"reviewer": {"model": "p-roles"}}})
        self.assertEqual(self.opts(self.dry("review", "57")[1])["model"], "p-roles")

    def test_roles_survive_a_preset(self):
        self.put(self.gfile, {**self.ROLES, "preset": "deep"})
        self.assertEqual(self.opts(self.dry("switch", "57")[1])["agent"], "codex")

    def test_missing_agent_and_nothing_configured(self):
        for cmd in ("review", "switch"):
            code, out = self.dry(cmd, "57")
            self.assertEqual(code, wf.REFUSED)
            self.assertIn("name the agent", out)
        self.put(self.gfile, {"preset": "deep"})
        self.assertEqual(self.dry("review", "57")[0], wf.REFUSED)
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                self.dry("start", "57")

    def test_invalid_config_refuses_before_launch(self):
        for path in (self.gfile, self.pfile):
            self.put(path, '{"roles": {"nope": {"model": "x"}}}')
            for argv in (("review", "57", "codex"), ("switch", "57", "codex"),
                         ("start", "57", "codex", "x"), ("start", "57")):
                code, out = self.dry(*argv)
                self.assertEqual(code, wf.REFUSED, argv)
                self.assertIn(str(path), out)
            if self.log.exists():  # only `worktree show` lookups, never a launch
                self.assertNotIn("--prompt", self.log.read_text())
            plan = self.tmp / "plan.json"
            plan.write_text(json.dumps(wf_data(wf_task("a", role="reviewer"))))
            self.assertEqual(self.cli("route", "fix")[0], wf.OK)
            self.assertEqual(self.dry("start", "57", "--kind", "fix")[0], wf.OK)
            self.assertEqual(self.cli("workflow", "plan", str(plan))[0], wf.OK)
            path.unlink()

    def test_second_review_supervised_review_uses_the_current_checkouts_config(self):
        other = self.tmp / "other"
        other.mkdir()
        git(other, "init", "-q", "-b", "main")
        self.put(other / ".agent-workflow" / "routing.json",
                 {"roles": {"reviewer": {"provider": "codex", "model": "other-model"}}})
        self.put(self.pfile, '{"roles": {"nope": {}}}')  # invalid: the current checkout
        orca = self.bin / "orca"
        orca.write_text('#!/bin/sh\n[ "$2" = show ] && { printf \'{"result": {"worktree": '
                        '{"path": "%s"}}}\' "' + str(other) + '"; exit 0; }\nexit 0\n')
        orca.chmod(0o755)
        env = {**self.env, "ORCA_TERMINAL_HANDLE": "term_1"}
        code, out = self.cli("review", "57", "--dry-run", env=env)
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn(str(self.pfile), out)

    def test_second_review_matching_claude_role_without_model_adds_no_legacy_model(self):
        self.put(self.gfile, {"roles": {"implementer": {"provider": "claude", "model": None}}})
        out = self.dry("start", "57", "claude", "x")[1]
        self.assertEqual(self.opts(out), {"agent": "claude"}, out)
        self.put(self.gfile, {"preset": "deep"})  # not configured: legacy default stays
        self.assertEqual(self.opts(self.dry("start", "57", "claude", "x")[1])["model"],
                         "opusplan")

    def test_second_review_advisory_effort_is_dropped_after_merging_cli(self):
        self.put(self.gfile, {"roles": {"reviewer": {"provider": "claude", "model": None},
                                        "implementer": {"provider": "claude", "model": None}}})
        for cmd in ("review", "switch"):
            code, out = self.dry(cmd, "57", "--effort", "high")
            self.assertEqual(code, wf.OK, out)
            self.assertEqual(self.opts(out), {"agent": "claude"}, out)
            self.assertIn("not passed", out)

    def test_second_review_dangling_routing_symlink_is_refused(self):
        for path in (self.gfile, self.pfile):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(self.tmp / "nowhere.json")
            for argv in (("review", "57", "codex"), ("switch", "57", "codex"),
                         ("start", "57", "codex", "x")):
                code, out = self.dry(*argv)
                self.assertEqual(code, wf.REFUSED, argv)
                self.assertIn("symlink to a missing file", out)
            path.unlink()

    def test_second_review_profiles_marks_configured_roles(self):
        self.put(self.gfile, self.ROLES)
        out = self.cli("profiles")[1]
        rows = {l.split()[0]: l.split()[-1] for l in out.splitlines()
                if l.split() and l.split()[0] in wfroles.ROLES}
        self.assertEqual((rows["reviewer"], rows["implementer"], rows["planner"]),
                         ("yes", "yes", "no"))

    def test_supervised_review_passes_the_configured_model(self):
        self.put(self.gfile, self.ROLES)
        env = {**self.env, "ORCA_TERMINAL_HANDLE": "term_1"}
        code, out = self.cli("review", "57", "--dry-run", env=env)
        self.assertEqual(code, wf.OK, out)
        self.assertIn("worker-start", out)
        self.assertIn("--agent claude --model claude-opus-5-5 --effort high", out)

    def test_route_reports_configured(self):
        self.assertEqual(self.kv("--role", "reviewer")[1]["configured"], "no")
        self.put(self.gfile, {"preset": "deep"})
        self.assertEqual(self.kv("--role", "reviewer")[1]["configured"], "no")
        self.put(self.gfile, self.ROLES)
        self.assertEqual(self.kv("--role", "reviewer")[1]["configured"], "yes")
        self.assertEqual(self.kv("--role", "planner")[1]["configured"], "no")


class ProfilesTests(RoutingBase):
    def test_lists_presets_and_the_effective_table(self):
        code, out = self.cli("profiles")
        self.assertEqual(code, wf.OK)
        self.assertIn("presets: eco, balanced, deep, custom", out)
        self.assertIn("active preset: balanced (default)", out)
        self.assertIn("config: none", out)
        rows = {ln.split()[0]: ln.split() for ln in out.splitlines()
                if ln.split() and ln.split()[0] in wfroles.ROLES}
        self.assertEqual(set(rows), set(wfroles.ROLES))
        for role, row in rows.items():
            want = wfroles.BUILTIN["balanced"][role]
            self.assertEqual((row[1], row[2], row[3], row[4]), (*want, "preset"), role)

    def test_shows_layered_values_and_their_origin(self):
        self.put(self.gfile, {"preset": "deep"})
        self.put(self.pfile, {"presets": {"deep": {"reviewer": {"effort": "low"}}}})
        out = self.cli("profiles")[1]
        self.assertIn("active preset: deep (global)", out)
        row = [ln.split() for ln in out.splitlines() if ln.startswith("reviewer")][0]
        self.assertEqual((row[3], row[4]), ("low", "project"))
        out = self.cli("profiles", "--preset", "eco")[1]
        self.assertIn("showing: eco", out)

    def test_use_is_a_dry_run_without_apply(self):
        code, out = self.cli("profiles", "--use", "deep")
        self.assertEqual(code, wf.CHANGES)
        self.assertIn("would set: preset -> deep", out)
        self.assertIn("Dry run: nothing written", out)
        self.assertFalse(self.gfile.exists())
        self.assertFalse(self.gfile.parent.exists())

    def test_apply_writes_backs_up_and_restore_removes_file_and_directory(self):
        code, out = self.cli("profiles", "--use", "deep", "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertEqual(json.loads(self.gfile.read_text()), {"version": 1, "preset": "deep"})
        bid = re.search(r"backup: (\S+) \(undo with: restore", out).group(1)
        self.assertIn(bid, self.cli("backups")[1])
        self.assertEqual(self.kv("--role", "smol")[1]["preset"], "deep")
        code, out = self.cli("restore", bid, "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertFalse(self.gfile.exists())
        self.assertFalse(self.gfile.parent.exists())

    def test_apply_keeps_key_order_other_keys_and_mode_and_restores_the_old_file(self):
        old = '{"presets": {"eco": {"smol": {"effort": "low"}}}, "version": 1}'
        self.put(self.gfile, old)
        self.gfile.chmod(0o600)
        code, out = self.cli("profiles", "--use", "eco", "--apply")
        self.assertEqual(code, wf.OK, out)
        doc = json.loads(self.gfile.read_text())
        self.assertEqual(list(doc), ["presets", "version", "preset"])
        self.assertEqual(stat.S_IMODE(self.gfile.stat().st_mode), 0o600)
        bid = re.search(r"backup: (\S+)", out).group(1)
        self.assertEqual(self.cli("restore", bid, "--apply")[0], wf.OK)
        self.assertEqual(self.gfile.read_text(), old)
        self.assertTrue(self.gfile.parent.is_dir())

    def test_an_existing_empty_directory_is_never_pruned(self):
        self.gfile.parent.mkdir(parents=True)
        out = self.cli("profiles", "--use", "eco", "--apply")[1]
        bid = re.search(r"backup: (\S+)", out).group(1)
        self.cli("restore", bid, "--apply")
        self.assertFalse(self.gfile.exists())
        self.assertTrue(self.gfile.parent.is_dir())

    def test_unchanged_preset_writes_nothing(self):
        self.put(self.gfile, {"version": 1, "preset": "deep"})
        code, out = self.cli("profiles", "--use", "deep", "--apply")
        self.assertEqual(code, wf.OK)
        self.assertIn("preset already deep", out)
        self.assertNotIn("backup:", out)

    def test_project_flag_writes_the_repo_file(self):
        code, out = self.cli("profiles", "--use", "eco", "--project", "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertEqual(json.loads(self.pfile.read_text()), {"version": 1, "preset": "eco"})
        self.assertFalse(self.gfile.exists())
        os.chdir(self.tmp)
        code, out = self.cli("profiles", "--use", "eco", "--project")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("git repository", out)
        code, out = self.cli("profiles", "--use", "eco", "--project", "--repo", str(self.repo))
        self.assertEqual(code, wf.OK)  # already eco

    def test_refusals_write_nothing(self):
        self.put(self.gfile, "{")
        code, out = self.cli("profiles", "--use", "deep", "--apply")
        self.assertEqual((code, self.gfile.read_text()), (wf.REFUSED, "{"))
        self.assertIn(str(self.gfile), out)
        self.gfile.unlink()
        target = self.tmp / "real.json"
        target.write_text("{}")
        self.gfile.symlink_to(target)
        code, out = self.cli("profiles", "--use", "deep", "--apply")
        self.assertEqual((code, target.read_text()), (wf.REFUSED, "{}"))
        self.assertIn("symlink", out)
        self.gfile.unlink()
        os.link(target, self.gfile)
        code, out = self.cli("profiles", "--use", "deep", "--apply")
        self.assertEqual((code, target.read_text()), (wf.REFUSED, "{}"))
        self.assertIn("hard link", out)
        self.assertEqual(self.cli("profiles", "--project")[0], wf.REFUSED)
        self.assertEqual(self.cli("profiles", "--use", "eco", "--preset", "deep")[0], wf.REFUSED)

    def test_review_fixes_manifest_is_absolute_so_restore_ignores_its_cwd(self):
        a, b = self.tmp / "a", self.tmp / "b"
        for d in (a, b):
            (d / "h" / ".config" / "agent-workflow").mkdir(parents=True)
            (d / "h" / ".config" / "agent-workflow" / "routing.json").write_text("{}")
        os.chdir(a)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(wf.main(["profiles", "--home", "h", "--use", "deep", "--apply"],
                                     env=self.env), wf.OK)
        bid = re.search(r"backup: (\S+)", buf.getvalue()).group(1)
        os.chdir(b)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(wf.main(["restore", bid, "--home", "h", "--apply"], env=self.env),
                             wf.OK)
        self.assertEqual((a / "h/.config/agent-workflow/routing.json").read_text(), "{}")
        self.assertEqual((b / "h/.config/agent-workflow/routing.json").read_text(), "{}")

    def test_second_review_symlink_then_dotdot_uses_one_physical_identity(self):
        actual = self.tmp / "actual"
        (actual / "child").mkdir(parents=True)
        (self.tmp / "link").symlink_to(actual / "child")
        phys = actual / "config" / "agent-workflow" / "routing.json"
        lexical = self.tmp / "config" / "agent-workflow" / "routing.json"
        for f in (phys, lexical):  # byte-identical decoys
            self.put(f, '{"preset": "eco"}')
        env = {**self.env, "XDG_CONFIG_HOME": f"{self.tmp}/link/../config"}
        code, out = self.cli("profiles", "--use", "deep", "--apply", env=env)
        self.assertEqual(code, wf.OK, out)
        self.assertEqual(json.loads(phys.read_text())["preset"], "deep")
        self.assertEqual(lexical.read_text(), '{"preset": "eco"}')
        bid = re.search(r"backup: (\S+)", out).group(1)
        manifest = json.loads((wf.state_dir(self.home, self.env) / "backups" / bid /
                               "manifest.json").read_text())
        self.assertEqual([e["path"] for e in manifest["entries"]],
                         [str(Path(os.path.realpath(phys)))])
        code, out = self.cli("restore", bid, env=env)  # dry run names the physical file
        self.assertIn(str(Path(os.path.realpath(phys))), out)
        self.assertNotIn(str(lexical), out)
        self.assertEqual(self.cli("restore", bid, "--apply", env=env)[0], wf.OK)
        self.assertEqual(phys.read_text(), '{"preset": "eco"}')
        self.assertEqual(lexical.read_text(), '{"preset": "eco"}')

    def test_second_review_created_file_restore_deletes_only_the_physical_one(self):
        actual = self.tmp / "actual"
        (actual / "child").mkdir(parents=True)
        (self.tmp / "link").symlink_to(actual / "child")
        lexical = self.tmp / "config" / "agent-workflow" / "routing.json"
        self.put(lexical, "{}")
        env = {**self.env, "XDG_CONFIG_HOME": f"{self.tmp}/link/../config"}
        code, out = self.cli("profiles", "--use", "deep", "--apply", env=env)
        self.assertEqual(code, wf.OK, out)
        bid = re.search(r"backup: (\S+)", out).group(1)
        self.assertEqual(self.cli("restore", bid, "--apply", env=env)[0], wf.OK)
        self.assertEqual(lexical.read_text(), "{}")
        self.assertFalse((actual / "config" / "agent-workflow" / "routing.json").exists())

    def test_second_review_an_unresolvable_dotdot_is_refused(self):
        env = {**self.env, "XDG_CONFIG_HOME": f"{self.tmp}/missing/../config"}
        code, out = self.cli("profiles", "--use", "deep", "--apply", env=env)
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("cannot determine", out)
        self.assertFalse((self.tmp / "config").exists())

    def test_review_fixes_manifest_write_failure_changes_nothing(self):
        self.put(self.gfile, {"preset": "eco"})
        real = Path.write_text

        def failing(self_, *a, **k):
            if self_.name == "manifest.json":
                raise OSError(28, "No space left on device")
            return real(self_, *a, **k)
        with mock.patch.object(Path, "write_text", failing):
            code, out = self.cli("profiles", "--use", "deep", "--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("manifest", out)
        self.assertEqual(json.loads(self.gfile.read_text()), {"preset": "eco"})
        self.assertNotIn("profiles --use", self.cli("backups")[1])

    def test_review_fixes_apply_refuses_a_result_over_the_size_limit(self):
        probe = {"presets": {"custom": {"reviewer": {"model": ""}}}, "preset": "deep"}
        n = wf.ROUTING_MAX_BYTES + 1 - len(json.dumps(probe, indent=2) + "\n")
        doc = {"presets": {"custom": {"reviewer": {"model": "m" * n}}}}
        text = json.dumps(doc)
        self.assertLessEqual(len(text), wf.ROUTING_MAX_BYTES)
        self.put(self.gfile, text)
        code, out = self.cli("profiles", "--use", "deep", "--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("byte limit", out)
        self.assertEqual(self.gfile.read_text(), text)
        self.assertEqual(self.cli("route", "--role", "smol")[0], wf.OK)

    def test_review_fixes_preview_keeps_the_configured_active_preset(self):
        self.put(self.gfile, {"preset": "deep"})
        out = self.cli("profiles", "--preset", "eco")[1]
        self.assertIn("active preset: deep (global)", out)
        self.assertIn("showing: eco", out)


class OrcaShortcutTests(Base):
    """aw start / switch / review only build and run one orca command."""

    def setUp(self):
        super().setUp()
        self.log = self.tmp / "orca.log"
        orca = self.bin / "orca"
        orca.write_text('#!/bin/sh\n' + SHOW_OK + '\nfor a in "$@"; do printf \'%s\\n--\\n\' "$a"; done '
                        '> "$ORCA_LOG"\nexit "${ORCA_EXIT:-0}"\n')
        orca.chmod(0o755)
        self.env["ORCA_LOG"] = str(self.log)
        self.root = self.tmp / "repo"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
            "commit", "-q", "--allow-empty", "-m", "init")
        cwd = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, cwd)

    def orca_args(self):
        return self.log.read_text().split("\n--\n")[:-1]

    def test_start_dry_run_launches_nothing(self):
        code, out = self.cli("start", "fix-1", "codex", "make", "the", "test", "pass",
                             "--dry-run")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("orca worktree create", out)
        self.assertFalse(self.log.exists())

    def test_start_builds_one_worktree_create(self):
        code, out = self.cli("start", "fix-1", "codex", "make the test pass", "--base", "dev")
        self.assertEqual(code, wf.OK, out)
        args = self.orca_args()
        self.assertEqual(args[:2], ["worktree", "create"])
        opt = lambda name: args[args.index(name) + 1]  # noqa: E731
        self.assertEqual(opt("--repo"), f"path:{self.root}")
        self.assertEqual(opt("--name"), "fix-1")
        self.assertEqual(opt("--branch"), "task/fix-1")
        self.assertEqual(opt("--base-branch"), "dev")
        self.assertEqual(opt("--agent"), "codex")
        self.assertIn("Task fix-1: make the test pass", opt("--prompt"))
        self.assertIn("task-sizing", opt("--prompt"))

    def test_start_from_a_linked_worktree_targets_the_main_checkout(self):
        wt = self.tmp / "wt"
        git(self.root, "worktree", "add", "-q", "-b", "other", str(wt))
        os.chdir(wt)
        self.assertEqual(self.cli("start", "t2", "claude", "x")[0], wf.OK)
        args = self.orca_args()
        self.assertEqual(args[args.index("--repo") + 1], f"path:{self.root}")
        self.assertNotIn("--base-branch", args)

    def test_two_handoffs_at_one_head_each_need_their_own_receipt(self):
        # #101 re-review: the first successor's receipt names the same HEAD and status the next
        # one will, so the writer counts receipts before launching and waits for one more.
        def receipts(path):
            return path.read_text().count("Took over at ")
        self.handed_off("t3")
        self.assertEqual(self.cli("switch", "t3", "claude")[0], wf.OK)
        path = Path(os.path.realpath(self.root)) / "docs/agent/tasks/t3/HANDOFF.md"
        head = wf.git(self.root, "rev-parse", "--short", "HEAD")
        path.write_text(path.read_text() + f"\n## Takeover\nTook over at {head}; status: clean\n")
        # the receipt dirties only the handoff file; a real rewrite keeps it and, listing no
        # dirty files (the handoff itself is left out), is accepted by the real release
        before = receipts(path)
        self.assertEqual(before, 1)
        text = path.read_text()
        self.handed_off("t3", f"Worktree / branch: {self.root} / main\nHEAD: {head}\nSecond handoff\n"
                              + text[text.index("\n## Takeover"):])
        self.assertEqual(receipts(path), before)  # kept, not new: the wait is not satisfied yet
        self.assertEqual(self.cli("switch", "t3", "claude")[0], wf.OK)
        self.assertEqual(receipts(path), before)  # still no new receipt until the successor writes
        path.write_text(path.read_text() + f"\n## Takeover\nTook over at {head}; status: clean\n")
        self.assertEqual(receipts(path), before + 1)

    def test_switch_and_review_use_the_repo_prompts(self):
        doc = self.root / "docs/agent/MULTI_AGENT.md"
        doc.parent.mkdir(parents=True)
        doc.write_text("**Takeover**\n```\nCustom takeover <ID>.\n```\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "doc")
        self.handed_off("t3")
        self.assertEqual(self.cli("switch", "t3", "claude")[0], wf.OK)
        args = self.orca_args()
        self.assertEqual(args[:2], ["agent", "launch"])
        # a takeover launches into the checkout it checked (#59 review 1.5), not the name
        self.assertEqual(args[args.index("--worktree") + 1], f"path:{os.path.realpath(self.root)}")
        self.assertTrue(args[args.index("--prompt") + 1].startswith("Custom takeover t3."))
        prompt = args[args.index("--prompt") + 1]  # the confirmation rides along with an override
        handoff = os.path.join(os.path.realpath(self.root), "docs/agent/tasks/t3/HANDOFF.md")
        # #101 review 4: the override says nothing about the handoff; the note requires it
        self.assertIn(f"Before you edit anything or confirm, read the handoff {handoff}.", prompt)
        self.assertIn("even when aw verified the release", prompt)
        self.assertNotIn("Skip the state comparison", prompt)
        # #101 review 5: the confirmation goes into that HANDOFF.md, not a separate file
        self.assertIn(f"a `## Takeover` section appended to {handoff} (keep it", prompt)
        self.assertNotIn("TAKEOVER.md", prompt)
        # #101 review 2: the release excluded the uncommitted handoff, so the emitted status
        # command does too: raw status shows it, the emitted one matches the released "clean"
        self.assertIn("(clean, leaving out the handoff file)", prompt)
        raw = subprocess.run(["git", "status", "--short"], cwd=self.root, capture_output=True,
                             text=True, check=True).stdout
        self.assertIn("docs/", raw)  # the untracked handoff directory
        cmd = re.search(r"`(git status --short -- [^`]+)` \(run at the worktree root", prompt)[1]
        self.assertEqual(subprocess.run(shlex.split(cmd), cwd=self.root, capture_output=True,
                                        text=True, check=True).stdout, "")
        # the emitted confirmation line, appended and kept, still passes the next release
        path = Path(handoff)
        head = wf.git(self.root, "rev-parse", "--short", "HEAD")
        took = re.search(r"`(Took over at [^`]+)`", prompt)[1]
        self.assertEqual(took, "Took over at <the HEAD you read>; status: <clean, or the files>")
        path.write_text(path.read_text() + f"\n## Takeover\nTook over at {head}; status: clean\n")
        code, out = self.cli("release", "t3", "--worktree", f"path:{self.root}",
                             "--handoff", str(path))
        self.assertEqual(code, wf.CHANGES, out)  # a dry run: the format is accepted
        self.assertIn("would release: task t3", out)
        # The repo doc has no reviewer prompt, so the toolkit's is used.
        self.assertEqual(self.cli("review", "t3", "codex", "--worktree", "branch:task/t3")[0],
                         wf.OK)
        args = self.orca_args()
        self.assertEqual(args[args.index("--worktree") + 1], "branch:task/t3")
        self.assertIn("Review task t3.", args[args.index("--prompt") + 1])

    def test_review_in_an_orca_session_starts_a_supervised_worker(self):
        env = {**self.env, "ORCA_AGENT_SESSION_ID": "s1",
               "ORCA_SPEC_COPY": str(self.tmp / "spec.copy")}
        orca = self.bin / "orca"  # also keep a copy of the spec file, which is removed after
        orca.write_text('#!/bin/sh\n' + SHOW_OK + '\nfor a in "$@"; do printf \'%s\\n--\\n\' "$a"; done '
                        '> "$ORCA_LOG"\nwhile [ $# -gt 0 ]; do if [ "$1" = --spec-file ]; then '
                        '/bin/cp "$2" "$ORCA_SPEC_COPY"; printf %s "$2" > "$ORCA_SPEC_COPY.path"; '
                        'fi; shift; done\n')
        code, out = self.cli("review", "t3", "codex", "--model", "m1", env=env)
        self.assertEqual(code, wf.OK, out)
        args = self.orca_args()
        self.assertEqual(args[:2], ["orchestration", "worker-start"])
        opt = lambda name: args[args.index(name) + 1]  # noqa: E731
        self.assertEqual(opt("--environment"), "local")
        self.assertEqual(opt("--worktree"), "current")  # the caller's workspace, not a derived name
        self.assertEqual(opt("--agent"), "codex")
        self.assertEqual(opt("--model"), "m1")
        self.assertNotIn("--prompt", args)
        spec = (self.tmp / "spec.copy").read_text()
        self.assertIn("Review task t3.", spec)
        self.assertIn("<base> is the Base recorded", spec)  # the #33 launch note
        self.assertEqual(opt("--spec-file"), (self.tmp / "spec.copy.path").read_text())
        self.assertFalse(Path(opt("--spec-file")).exists())  # temp file removed

    def test_review_detects_a_terminal_agent_by_its_handle(self):
        env = {**self.env, "ORCA_TERMINAL_HANDLE": "term_1"}
        self.assertEqual(self.cli("review", "t3", "codex", env=env)[0], wf.OK)
        self.assertEqual(self.orca_args()[:2], ["orchestration", "worker-start"])

    def test_review_dry_run_in_an_orca_session_writes_no_spec_file(self):
        env = {**self.env, "ORCA_AGENT_SESSION_ID": "s1"}
        with mock.patch.object(wf.tempfile, "mkstemp") as mk:
            code, out = self.cli("review", "t3", "codex", "--dry-run", env=env)
        self.assertEqual(code, wf.OK, out)
        self.assertIn("orca orchestration worker-start --environment local --spec-file", out)
        mk.assert_not_called()
        self.assertFalse(self.log.exists())

    def test_review_in_an_orca_session_keeps_an_explicit_worktree(self):
        env = {**self.env, "ORCA_AGENT_SESSION_ID": "s1"}
        self.assertEqual(self.cli("review", "t3", "codex", "--worktree", "branch:x", env=env)[0],
                         wf.OK)
        args = self.orca_args()
        self.assertEqual(args[args.index("--worktree") + 1], "branch:x")

    def test_review_refuses_when_the_spec_file_cannot_be_written(self):
        env = {**self.env, "ORCA_AGENT_SESSION_ID": "s1"}
        with mock.patch.object(wf.tempfile, "mkstemp", side_effect=OSError(28, "No space left")):
            code, out = self.cli("review", "t3", "codex", env=env)
        self.assertEqual(code, wf.REFUSED, out)
        self.assertFalse(self.log.exists())

    def test_review_uses_orca_cli_command_when_orca_is_not_on_path(self):
        alt = self.tmp / "alt-orca"
        shutil.copy(self.bin / "orca", alt)
        (self.bin / "orca").rename(self.tmp / "orca-hidden")
        env = {**self.env, "ORCA_AGENT_SESSION_ID": "s1", "ORCA_CLI_COMMAND": str(alt)}
        self.assertEqual(self.cli("review", "t3", "codex", env=env)[0], wf.OK)
        self.assertEqual(self.orca_args()[:2], ["orchestration", "worker-start"])
        (self.tmp / "orca-hidden").rename(self.bin / "orca")  # orca is on PATH again
        self.log.unlink()
        missing = {**env, "ORCA_CLI_COMMAND": str(self.tmp / "nope")}
        self.assertEqual(self.cli("review", "t3", "codex", env=missing)[0], wf.REFUSED)
        self.assertFalse(self.log.exists())  # never falls back to the orca on PATH

    def test_a_stale_orca_cli_command_is_ignored_outside_a_supervised_review(self):
        env = {**self.env, "ORCA_CLI_COMMAND": str(self.tmp / "missing-wrapper")}
        self.assertEqual(self.cli("review", "t3", "codex", env=env)[0], wf.OK)
        self.assertEqual(self.orca_args()[:2], ["agent", "launch"])

    def test_a_wrapper_that_cannot_start_is_a_refusal(self):
        bad = self.tmp / "bad-orca"
        bad.write_text("#!/nonexistent/interpreter\n")
        bad.chmod(0o755)
        env = {**self.env, "ORCA_AGENT_SESSION_ID": "s1", "ORCA_CLI_COMMAND": str(bad)}
        made = []
        real = tempfile.mkstemp
        def spy(*a, **k):
            fd, path = real(*a, **k)
            if k.get("prefix") == "aw-review-spec-":  # the budget ledger also uses temp files
                made.append(path)
            return fd, path
        with mock.patch.object(wf.tempfile, "mkstemp", spy):
            code, out = self.cli("review", "t3", "codex", "--worktree", f"path:{self.root}",
                                 env=env)
        self.assertEqual(code, wf.REFUSED, out)
        self.assertEqual(len(made), 1)
        self.assertFalse(Path(made[0]).exists())  # the spec is removed

    def test_an_unstartable_orca_outside_a_session_keeps_its_earlier_failure(self):
        bad = self.bin / "orca"
        bad.write_text("#!/nonexistent/interpreter\n")
        with self.assertRaises(FileNotFoundError):  # not turned into a refusal
            self.cli("review", "t3", "codex", "--worktree", f"path:{self.root}")

    def test_a_non_ascii_spec_path_does_not_stop_a_launch_on_an_ascii_terminal(self):
        tmpdir = self.tmp / "caf\u00e9"
        tmpdir.mkdir()
        env = {**self.env, "ORCA_AGENT_SESSION_ID": "s1"}
        raw = io.BytesIO()
        out = io.TextIOWrapper(raw, encoding="ascii", errors="strict", write_through=True)
        with mock.patch.object(wf.tempfile, "tempdir", str(tmpdir)), \
                contextlib.redirect_stdout(out):
            code = wf.main(["review", "--home", str(self.home), "t3", "codex"], env=env)
        self.assertEqual(code, wf.OK)
        self.assertIn(b"caf\\xe9", raw.getvalue())  # escaped in the printed command
        args = self.orca_args()  # but the real argument reached orca unchanged
        self.assertIn("caf\u00e9", args[args.index("--spec-file") + 1])

    def test_review_outside_an_orca_session_and_other_roles_are_unchanged(self):
        env = {**self.env, "ORCA_AGENT_SESSION_ID": "s1"}
        self.assertEqual(self.cli("review", "t3", "codex")[0], wf.OK)
        self.assertEqual(self.orca_args()[:2], ["agent", "launch"])
        self.handed_off("t3")
        self.assertEqual(self.cli("switch", "t3", "claude", env=env)[0], wf.OK)
        self.assertEqual(self.orca_args()[:2], ["agent", "launch"])  # takeover is not supervised

    def test_start_defaults_claude_to_opusplan(self):
        self.assertEqual(self.cli("start", "t", "claude", "x", "--effort", "high")[0], wf.OK)
        args = self.orca_args()
        self.assertEqual(args[args.index("--model") + 1], "opusplan")
        self.assertEqual(args[args.index("--effort") + 1], "high")
        self.free("t")
        self.assertEqual(self.cli("start", "t", "claude", "x", "--model", "sonnet")[0], wf.OK)
        self.assertEqual(self.orca_args()[self.orca_args().index("--model") + 1], "sonnet")
        self.free("t")
        self.assertEqual(self.cli("start", "t", "codex", "x")[0], wf.OK)
        self.assertNotIn("--model", self.orca_args())
        self.assertEqual(self.cli("review", "t", "claude")[0], wf.OK)
        self.assertNotIn("--model", self.orca_args())

    def test_start_kind_uses_the_route(self):
        self.assertEqual(self.cli("start", "t", "--kind", "plan", "x")[0], wf.OK)
        args = self.orca_args()
        self.assertEqual(args[args.index("--agent") + 1], "claude")
        self.assertEqual(args[args.index("--model") + 1], "claude-sonnet-5-5")
        self.assertEqual(args[args.index("--effort") + 1], "medium")
        self.assertIn("Task t: x", args[args.index("--prompt") + 1])
        self.free("t")
        code, out = self.cli("start", "t", "--kind", "fix", "--effort", "high", "x")
        self.assertEqual(code, wf.OK, out)
        args = self.orca_args()
        self.assertEqual(args[args.index("--agent") + 1], "codex")
        self.assertEqual(args[args.index("--model") + 1], "gpt-6.2-sol")
        self.assertEqual(args[args.index("--effort") + 1], "high")
        # an agent whose effort path is unchecked (gemini): model passed, effort advisory
        self.free("t")
        code, out = self.cli("start", "t", "--kind", "fix", "--agent", "gemini", "--model", "m",
                             "--effort", "high", "x")
        self.assertEqual(code, wf.OK, out)
        self.assertNotIn("--effort", self.orca_args())
        self.assertIn("advisory", out)

    def test_start_accepts_an_option_between_agent_and_request(self):
        code, out = self.cli("start", "t", "codex", "--dry-run", "do it")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("Task t: do it", out)
        code, out = self.cli("start", "t", "--kind", "plan", "--dry-run", "do it")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("Task t: do it", out)

    def test_start_option_between_positionals_edge_cases(self):
        code, out = self.cli("start", "t", "codex", "--dry-run", "-42")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("Task t: -42", out)
        code, out = self.cli("start", "t", "codex", "--dry-run", "--", "--literal")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("Task t: --literal", out)
        with self.assertRaises(SystemExit):  # an empty agent is not promoted from the request
            self.cli("start", "t", "", "--dry-run", "codex", "do it")
        with self.assertRaises(SystemExit):
            self.cli("start", "t", "codex", "--bogus", "x")
        code, out = self.cli("start", "t", "codex", "--dry-run", "--", "--")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("Task t: --", out)
        code, out = self.cli("start", "t", "codex", "--dry-run", "--", "--", "x")
        self.assertIn("Task t: -- x", out)
        with self.assertRaises(SystemExit):  # an option before the command is never dropped
            wf.main(["--dry-run", "start", "t", "codex", "do it"])

    def test_start_kind_reports_overrides(self):
        code, out = self.cli("start", "t", "--kind", "plan", "--agent", "claude", "--model",
                             "custom", "--effort", "low", "x", "--dry-run")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("overridden: agent, model, effort", out)

    def test_start_kind_overrides_and_refusals(self):
        self.assertEqual(self.cli("start", "t", "--kind", "fix", "--agent", "claude", "x")[0],
                         wf.OK)
        args = self.orca_args()
        self.assertEqual(args[args.index("--agent") + 1], "claude")
        self.assertNotIn("--model", args)
        self.assertEqual(self.cli("start", "t", "--kind", "nope", "x")[0], wf.REFUSED)
        self.log.unlink()
        self.assertEqual(self.cli("start", "t", "x", "--kind", "bad")[0], wf.REFUSED)
        self.assertEqual(self.cli("start", "t", "x", "--kind", "")[0], wf.REFUSED)
        with contextlib.redirect_stderr(io.StringIO()) as err, \
                self.assertRaises(SystemExit) as ctx:
            self.cli("start", "t")  # no agent, no kind: argparse's own error, as before
        self.assertEqual(ctx.exception.code, 2)
        self.assertIn("required: agent", err.getvalue())
        self.assertFalse(self.log.exists())

    def test_refusals(self):
        self.assertEqual(self.cli("start", "bad id", "codex", "x")[0], wf.REFUSED)
        self.assertEqual(self.cli("switch", "../x", "codex")[0], wf.REFUSED)
        self.assertEqual(self.cli("start", "t", "codex", "x", "--effort", "high")[0],
                         wf.REFUSED)
        self.assertFalse(self.log.exists())
        no_orca = dict(self.env, PATH=str(self.tmp / "empty"))
        self.assertEqual(self.cli("start", "t", "codex", "x", env=no_orca)[0], wf.REFUSED)
        failing = dict(self.env, ORCA_EXIT="3")
        self.assertEqual(self.cli("review", "t", "codex", env=failing)[0], wf.REFUSED)


    def test_start_switch_review_with_an_issue_number(self):
        for ref in ("42", "#42"):
            self.free("42") if ref == "#42" else None
            code, out = self.cli("start", ref, "codex")
            self.assertEqual(code, wf.OK, out)
            args = self.orca_args()
            opt = lambda name: args[args.index(name) + 1]  # noqa: E731
            self.assertEqual(opt("--name"), "issue-42")
            self.assertEqual(opt("--branch"), "issue/42")
            self.assertIn("GitHub issue #42", opt("--prompt"))
            self.assertIn("`gh issue view 42 --comments`", opt("--prompt"))
            self.assertNotIn("Also from me", opt("--prompt"))
            self.assertIn("aw switch 42 <agent>", out)
        self.free("42")
        self.cli("start", "42", "codex", "only", "the", "API", "part", "--grill")
        prompt = self.orca_args()[-1]
        self.assertIn("Also from me: only the API part", prompt)
        self.assertIn("the issue body for a GitHub task", prompt)
        self.handed_off("42")
        self.assertEqual(self.cli("switch", "#42", "claude")[0], wf.OK)
        args = self.orca_args()
        self.assertEqual(args[args.index("--worktree") + 1], f"path:{os.path.realpath(self.root)}")
        self.assertIn("Take over task #42.", args[args.index("--prompt") + 1])
        self.assertEqual(self.cli("review", "42", "codex")[0], wf.OK)
        prompt = self.orca_args()[-1]
        self.assertIn("Report in a `## Handoff` comment on issue #42.", prompt)
        # A non-issue ID still needs a request.
        self.assertEqual(self.cli("start", "fix-1", "codex")[0], wf.REFUSED)

    def script_gh(self, *views):
        """Make `gh pr view` return the given PR infos in order (the last one repeats)."""
        calls, queue = [], list(views)
        timeouts = self.gh_timeouts = []

        def fake(env, *args, **kw):
            calls.append(args)
            timeouts.append(kw.get("timeout"))
            info = queue.pop(0) if len(queue) > 1 else queue[0]
            return subprocess.CompletedProcess(args, 0, json.dumps(info), "")

        sleeps, real_sleep = [], time.sleep

        def fake_sleep(seconds):
            # only the CI poll's own waits count; subprocess.run(timeout=) polls through
            # time.sleep on Python 3.9, and those sleeps must still really sleep
            if sys._getframe(1).f_code.co_name == "wait_for_ci":
                sleeps.append(seconds)
            else:
                real_sleep(seconds)

        for target, repl in ((wf, ("_gh", fake)), (wf.time, ("sleep", fake_sleep))):
            patcher = mock.patch.object(target, repl[0], repl[1])
            patcher.start()
            self.addCleanup(patcher.stop)
        return calls, sleeps

    @staticmethod
    def pr(sha="aaa111", state="OPEN", checks=()):
        return {"headRefOid": sha, "state": state, "statusCheckRollup": list(checks)}

    OK_RUN = {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS"}
    RUNNING = {"__typename": "CheckRun", "status": "IN_PROGRESS", "conclusion": ""}

    def review_after_ci(self, *extra):
        return self.cli("review", "42", "codex", "--after-ci", "--pr", "o/r#7", *extra)

    def test_review_after_ci_launches_once_every_check_passed_on_one_head(self):
        calls, sleeps = self.script_gh(
            self.pr(checks=[]),                                    # not registered yet
            self.pr(checks=[self.RUNNING, self.OK_RUN]),           # pending
            self.pr(checks=[self.OK_RUN, {"__typename": "StatusContext", "state": "SUCCESS"},
                            {**self.OK_RUN, "conclusion": "SKIPPED"}]),
            self.pr(checks=[self.OK_RUN, {"__typename": "StatusContext", "state": "SUCCESS"},
                            {**self.OK_RUN, "conclusion": "SKIPPED"}]))  # same set, again
        code, out = self.review_after_ci()
        self.assertEqual(code, wf.OK, out)
        self.assertEqual(len(sleeps), 3)
        self.assertEqual(calls[0][:5], ("pr", "view", "7", "-R", "o/r"))
        args = self.orca_args()
        self.assertEqual(args[:2], ["agent", "launch"])
        prompt = args[args.index("--prompt") + 1]
        self.assertIn("CI passed on commit aaa111", prompt)
        self.assertIn("`## Handoff` comment on issue #42", prompt)

    def test_review_after_ci_refuses_when_ci_is_not_a_clean_pass(self):
        cancelled = {**self.OK_RUN, "conclusion": "CANCELLED"}
        cases = {
            "cancelled": [self.pr(checks=[cancelled])],
            "failed": [self.pr(checks=[self.RUNNING, {**self.OK_RUN, "conclusion": "FAILURE"}])],
            "status error": [self.pr(checks=[{"__typename": "StatusContext", "state": "ERROR"}])],
            "merged": [self.pr(state="MERGED", checks=[self.OK_RUN])],
            "new push while pending": [self.pr(checks=[self.RUNNING]),
                                       self.pr(sha="bbb222", checks=[self.OK_RUN])],
            "no checks ever": [self.pr(checks=[])],
            "too many checks": [self.pr(checks=[self.OK_RUN] * 100)],
            "late job after a fast pass": [
                self.pr(checks=[{**self.OK_RUN, "name": "lint"}]),
                self.pr(checks=[{**self.OK_RUN, "name": "lint"}, {**self.RUNNING, "name": "test"}]),
                self.pr(checks=[{**self.OK_RUN, "name": "lint"},
                                {**self.OK_RUN, "name": "test"}, {**self.OK_RUN, "name": "e2e"}]),
                self.pr(checks=[{**self.OK_RUN, "name": "lint"}, {**self.OK_RUN, "name": "test"},
                                {**self.OK_RUN, "conclusion": "FAILURE", "name": "e2e"}])],
        }
        for name, views in cases.items():
            with self.subTest(name):
                self.script_gh(*views)
                with mock.patch.object(wf, "CI_NO_CHECKS_GRACE", -1):
                    self.assertEqual(self.review_after_ci()[0], wf.REFUSED)
                self.assertFalse(self.log.exists())
        # A pass that is confirmed only after the deadline does not launch.
        self.script_gh(self.pr(checks=[self.OK_RUN]))
        clock = iter([0, 0, 120])  # started, first pass seen, second pass seen after 2 minutes
        with mock.patch.object(wf.time, "monotonic", side_effect=lambda: next(clock)):
            self.assertEqual(self.review_after_ci("--wait", "1")[0], wf.REFUSED)
        self.assertFalse(self.log.exists())

    def test_review_after_ci_waits_for_required_checks_that_register_late(self):
        lint = {**self.OK_RUN, "name": "lint"}
        test = {**self.OK_RUN, "name": "test"}
        status = {"__typename": "StatusContext", "state": "SUCCESS", "context": "ci/build"}
        # lint passes on three polls, but the required jobs only appear on the fourth
        calls, sleeps = self.script_gh(self.pr(checks=[lint]), self.pr(checks=[lint]),
                                       self.pr(checks=[lint]), self.pr(checks=[lint, test, status]),
                                       self.pr(checks=[lint, test, status]))
        code, out = self.review_after_ci("--require", "test", "--require", "ci/build")
        self.assertEqual(code, wf.OK, out)
        self.assertEqual(len(calls), 5)
        # A required check that never registers means no reviewer, even when nothing is reported.
        for views in ([self.pr(checks=[lint])], [self.pr(checks=[])]):
            self.script_gh(*views)
            clock = iter([0, 0, 61, 61])
            with mock.patch.object(wf.time, "monotonic", side_effect=lambda: next(clock)):
                self.assertEqual(self.review_after_ci("--wait", "1", "--require", "test")[0],
                                 wf.REFUSED)
        self.assertEqual(self.cli("review", "42", "codex", "--require", "test")[0], wf.REFUSED)

    def test_review_after_ci_sees_same_named_jobs_from_two_workflows(self):
        one = {**self.OK_RUN, "name": "test", "workflowName": "ci"}
        two = {**self.OK_RUN, "name": "test", "workflowName": "e2e"}
        calls, sleeps = self.script_gh(self.pr(checks=[one]), self.pr(checks=[one, two]),
                                       self.pr(checks=[one, two]))
        self.assertEqual(self.review_after_ci()[0], wf.OK)
        self.assertEqual(len(sleeps), 2)  # the second poll changed the inventory: wait again

    def test_review_after_ci_requirement_needs_its_own_job_per_name(self):
        one = {**self.OK_RUN, "name": "test", "workflowName": "ci"}
        two = {**self.OK_RUN, "name": "test", "workflowName": "e2e"}
        status = {"__typename": "StatusContext", "state": "SUCCESS", "context": "e2e:test"}
        # the same name twice needs two jobs: one reported job never satisfies both
        self.script_gh(self.pr(checks=[one]))
        clock = iter([0, 0, 61, 61])
        with mock.patch.object(wf.time, "monotonic", side_effect=lambda: next(clock)):
            self.assertEqual(self.review_after_ci("--wait", "1", "--require", "test",
                                                  "--require", "test")[0], wf.REFUSED)
        self.script_gh(self.pr(checks=[one, two]))
        self.assertEqual(self.review_after_ci("--require", "test", "--require", "test")[0], wf.OK)
        # names match exactly, in any order; a status context is its own name
        for flags in (["test", "e2e:test"], ["e2e:test", "test"]):
            self.assertEqual(wf._missing([one, status], flags), [], flags)
        self.assertEqual(wf._missing([one, status], ["test", "test"]), ["test"])
        self.assertEqual(wf._missing([status], ["ci:test"]), ["ci:test"])

    def test_review_after_ci_request_timeout_shrinks_to_the_deadline(self):
        self.script_gh(self.pr(checks=[self.RUNNING]))
        clock = iter([0, 0, 50, 61])
        with mock.patch.object(wf.time, "monotonic", side_effect=lambda: next(clock)):
            self.assertEqual(self.review_after_ci("--wait", "1")[0], wf.REFUSED)
        self.assertEqual(self.gh_timeouts, [70, 20, 10])  # budget from the real clock, never 120s at the deadline

    def test_review_after_ci_never_sleeps_past_the_deadline(self):
        _, sleeps = self.script_gh(self.pr(checks=[self.RUNNING]))
        clock = iter([0, 0, 50, 61])
        with mock.patch.object(wf.time, "monotonic", side_effect=lambda: next(clock)):
            self.assertEqual(self.review_after_ci("--wait", "1")[0], wf.REFUSED)
        self.assertEqual(sleeps, [30, 10])  # the second sleep stops at the 60s deadline

    def test_review_after_ci_does_not_hang_on_a_stalled_gh(self):
        (self.bin / "gh").write_text("#!/bin/sh\nexit 0\n")
        (self.bin / "gh").chmod(0o755)
        with mock.patch.object(wf.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired("gh", 120)):
            self.assertEqual(self.review_after_ci()[0], wf.REFUSED)
        self.assertFalse(self.log.exists())

    def test_review_after_ci_argument_and_environment_checks(self):
        no_gh = dict(self.env, PATH=str(self.tmp / "empty"))
        self.assertEqual(self.cli("review", "42", "codex", "--after-ci", "--pr", "7",
                                  env=no_gh)[0], wf.REFUSED)
        code, out = self.cli("review", "42", "codex", "--after-ci", "--pr", "7", "--dry-run",
                             env=no_gh)
        self.assertEqual(code, wf.OK, out)
        self.assertIn("gh pr view 7 --json", out)
        self.assertFalse(self.log.exists())
        self.assertEqual(self.cli("review", "42", "codex", "--after-ci",
                                  "--pr=--comments=false")[0], wf.REFUSED)
        _, out = self.cli("review", "42", "codex", "--after-ci", "--dry-run", "--pr",
                          "https://github.com/o/r/pull/7?a=1&b=2")
        self.assertIn("'https://github.com/o/r/pull/7?a=1&b=2'", out)
        self.script_gh(self.pr(checks=[self.RUNNING]))
        self.assertEqual(self.review_after_ci("--effort", "high")[0], wf.REFUSED)
        self.assertEqual(self.gh_timeouts, [])  # refused before any wait
        for bad in (("--after-ci",), ("--pr", "o/r#7")):
            self.assertEqual(self.cli("review", "42", "codex", *bad)[0], wf.REFUSED, bad)

    def test_start_grill_adds_the_interview_step(self):
        self.assertEqual(self.cli("start", "g1", "codex", "x")[0], wf.OK)
        self.assertNotIn("grilling", self.orca_args()[-1])
        self.free("g1")
        code, out = self.cli("start", "g1", "codex", "x", "--grill")
        self.assertEqual(code, wf.OK, out)
        prompt = self.orca_args()[-1]
        self.assertIn("grilling skill", prompt)
        self.assertIn("recommended answer", prompt)  # fallback when the skill is absent
        self.assertIn("aw install-extras --apply", out)  # no grilling skill in the fake home
        skill = self.home / ".agents" / "skills" / "grilling" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("---\nname: grilling\n---\n")
        self.assertNotIn("install-extras", self.cli("start", "g1", "codex", "x", "--grill")[1])
        # Claude reads its own root, which still lacks the skill.
        self.assertIn("install-extras", self.cli("start", "g1", "claude", "x", "--grill")[1])


class InstallExtrasTests(Base):
    """install-extras only prints, or with --apply runs, a pinned `npx skills add`."""

    def setUp(self):
        super().setUp()
        self.log = self.tmp / "npx.log"
        npx = self.bin / "npx"
        # Logs one line per call and fakes the install: creates each --skill under the
        # root of each --agent.
        npx.write_text('#!/bin/sh\necho "$*" >> "$NPX_LOG"\n'
                       '[ -n "${NPX_EXIT:-}" ] && exit "$NPX_EXIT"\n'
                       'root=""; while [ $# -gt 0 ]; do case "$1" in\n'
                       '  --agent) [ "$2" = claude-code ] && root="$HOME/.claude/skills" '
                       '|| root="$HOME/.agents/skills"; shift;;\n'
                       '  --skill) /bin/mkdir -p "$root/$2" && echo x > "$root/$2/SKILL.md"; shift;;\n'
                       'esac; shift; done\n')
        npx.chmod(0o755)
        self.env["NPX_LOG"] = str(self.log)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_dry_run_prints_one_pinned_command_per_root(self):
        before = snapshot(self.home)
        code, out = self.cli("install-extras")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertEqual(self.calls(), [])
        self.assertEqual(before, snapshot(self.home))
        self.assertIn(f"npx --yes {wf.SKILLS_CLI} add mattpocock/skills --global --yes "
                      "--agent claude-code --skill grilling --skill grill-me", out)
        self.assertIn("--agent codex --skill grilling --skill grill-me", out)
        for skill in ("to-spec", "to-tickets", "triage", "implement", "setup-matt-pocock-skills"):
            self.assertIn(f"--skill {skill}", out)
        self.assertIn("nothing downloaded", out)

    def test_apply_installs_only_what_is_missing(self):
        have = self.home / ".agents" / "skills" / "grilling"
        have.mkdir(parents=True)
        (have / "SKILL.md").write_text("mine\n")
        code, out = self.cli("install-extras", "--apply")
        self.assertEqual(code, wf.OK, out)
        calls = self.calls()
        self.assertEqual(len(calls), 2, calls)
        self.assertIn("--agent claude-code --skill grilling --skill grill-me", calls[0])
        self.assertIn("--agent codex --skill grill-me --skill to-spec", calls[1])
        self.assertNotIn("--skill grilling", calls[1])
        self.assertEqual((have / "SKILL.md").read_text(), "mine\n")  # never reinstalled
        code, out = self.cli("install-extras", "--apply")
        self.assertEqual(code, wf.OK)
        self.assertIn("Nothing to do", out)
        self.assertEqual(len(self.calls()), 2)

    def test_targets_and_skill_choice(self):
        code, out = self.cli("install-extras", "--targets", "antigravity", "--skill", "tdd")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("--agent codex --skill tdd", out)
        self.assertNotIn("claude-code", out)

    def test_refusals(self):
        self.assertEqual(self.cli("install-extras", "--skill", "../x")[0], wf.REFUSED)
        no_npx = dict(self.env, PATH=str(self.tmp / "empty"))
        self.assertEqual(self.cli("install-extras", "--targets", "codex", "--apply",
                                  env=no_npx)[0], wf.REFUSED)
        failing = dict(self.env, NPX_EXIT="3")
        self.assertEqual(self.cli("install-extras", "--apply", env=failing)[0], wf.REFUSED)
        self.assertFalse((self.home / ".agents" / "skills" / "grilling").exists())


class SafetyTests(unittest.TestCase):
    def test_global_rules_are_generic_and_bounded(self):
        lines = RULES.splitlines()
        self.assertTrue(40 <= len(lines) <= 80, len(lines))
        lowered = RULES.lower()
        # orca appears deliberately, only in the rule that routes agent launches through it
        self.assertEqual(lowered.count("orca"), 2)
        for word in ("/users/", "/home/", "@", "api_key", "password"):
            self.assertNotIn(word, lowered)

    def test_templates_have_no_machine_paths(self):
        for p in [*wf.TEMPLATES.glob("*.md"), *wf.SKILLS_DIR.glob("*/*.md")]:
            self.assertNotIn("/Users/", p.read_text(), p.name)
            self.assertNotIn("/home/", p.read_text(), p.name)


# ---- #55: the capability table and `doctor`

# One letter per capability, in CAPABILITIES order: Supported, Advisory, Manual, Unavailable.
CAPS = ("launch", "model", "effort", "usage", "context", "compaction", "cancel",
        "structured_result", "resume", "subagents", "hooks", "permissions")
WITH_ORCA = {"claude": "SSSMMSMMMASM", "codex": "SSSMMMMMMAMM",
             "antigravity": "SSSMMUMMMAMM", "gemini": "SAAUUUMMUUUU"}
WITHOUT_ORCA = {"claude": "MMMMMSMMMASM", "codex": "MMMMMMMMMAMM",
                "antigravity": "MMMMMUMMMAMM", "gemini": "MAAUUUMMUUUU"}
ORCA_LEVELS = {"ok": "SSSUUUMMUSMM", "unreadable": "MMMUUUMMUMMM", "missing": "U" * 12}
LEVEL = {"S": "supported", "A": "advisory", "M": "manual", "U": "unavailable"}
EXECUTABLES = {"claude": "claude", "codex": "codex", "antigravity": "agy", "gemini": "gemini"}


def levels(letters):
    return {c: LEVEL[x] for c, x in zip(CAPS, letters)}


class CapabilityTests(Base):
    def fake(self, name, body="exit 0"):
        exe = self.bin / name
        exe.write_text(f"#!/bin/sh\n{body}\n")
        exe.chmod(0o755)

    def host(self, orca, clis):
        """A PATH with exactly `clis` and an orca that is "ok", "unreadable" or "missing"."""
        for exe in EXECUTABLES.values():
            (self.bin / exe).unlink(missing_ok=True)
        (self.bin / "orca").unlink(missing_ok=True)
        for prov in clis:
            self.fake(EXECUTABLES[prov])
        if orca == "ok":
            listed = ", ".join(f'{{"id": "{p}"}}' for p in clis)
            self.fake("orca", f"printf '%s' '{{\"ok\": true, \"result\": "
                              f"{{\"agents\": [{listed}]}}}}'")
        elif orca == "unreadable":
            self.fake("orca", "exit 1")

    def report(self):
        code, out = self.cli("doctor", "--json")
        self.assertEqual(code, 0, out)
        return json.loads(out)

    def test_every_provider_and_capability_on_every_host(self):
        P = wf.wfgraph.providers
        self.assertEqual(P.CAPABILITIES, CAPS)
        self.assertEqual(set(P.TABLE), set(P.PROVIDERS))
        for orca in ("ok", "unreadable", "missing"):
            for clis in (tuple(EXECUTABLES), ()):
                with self.subTest(orca=orca, clis=clis):
                    self.host(orca, clis)
                    doc = self.report()
                    self.assertEqual({c: v["level"] for c, v in doc["orca"]["capabilities"].items()},
                                     levels(ORCA_LEVELS[orca]))
                    self.assertEqual(set(doc["providers"]), set(EXECUTABLES))
                    for prov, info in doc["providers"].items():
                        want = WITH_ORCA if orca == "ok" else WITHOUT_ORCA
                        got = info["capabilities"]
                        self.assertEqual({c: v["level"] for c, v in got.items()},
                                         levels(want[prov] if clis else "U" * 12), prov)
                        self.assertEqual(info["installed"], bool(clis))
                        self.assertEqual(info["orca_listed"],
                                         bool(clis) if orca == "ok" else None)
                        self.assertTrue(all(v["note"] for v in got.values()), prov)

    def test_one_missing_cli_degrades_only_itself(self):
        for missing in EXECUTABLES:
            with self.subTest(missing=missing):
                self.host("ok", [p for p in EXECUTABLES if p != missing])
                for prov, info in self.report()["providers"].items():
                    self.assertEqual({c: v["level"] for c, v in info["capabilities"].items()},
                                     levels("U" * 12 if prov == missing else WITH_ORCA[prov]))

    def test_a_disabled_local_cli_keeps_its_local_capabilities(self):
        self.host("ok", ["codex"])  # orca lists codex only
        self.fake("claude")
        info = self.report()["providers"]["claude"]
        self.assertEqual((info["installed"], info["orca_listed"]), (True, False))
        got = {c: v["level"] for c, v in info["capabilities"].items()}
        self.assertEqual(got, {**levels(WITH_ORCA["claude"]),
                               **dict.fromkeys(("launch", "model", "effort"), "unavailable")})
        self.assertNotIn("Orca tab", info["capabilities"]["cancel"]["note"])

    def test_an_orca_only_listing_claims_no_local_capability(self):
        self.host("ok", ["claude"])
        (self.bin / "claude").unlink()  # a custom command or a remote host
        info = self.report()["providers"]["claude"]
        self.assertEqual((info["installed"], info["orca_listed"]), (False, True))
        got = {c: v["level"] for c, v in info["capabilities"].items()}
        orca = ("launch", "model", "effort", "cancel")
        self.assertEqual(got, {c: levels(WITH_ORCA["claude"])[c] if c in orca else "unavailable"
                               for c in CAPS})

    def test_notes_without_orca_name_no_unprinted_command_or_tab(self):
        self.host("missing", list(EXECUTABLES))
        out = self.cli("doctor")[1]
        self.assertNotIn("printed command", out)
        self.assertNotIn("in Orca", out)

    def test_json_is_versioned_deterministic_and_the_only_output(self):
        self.host("ok", ["claude", "codex"])
        first, second = (self.cli("doctor", "--json")[1] for _ in range(2))
        self.assertEqual(first, second)
        doc = json.loads(first)
        self.assertEqual((doc["schema"], doc["version"]), ("agent-workflow/doctor", 1))
        self.assertEqual(first, json.dumps(doc, indent=2, sort_keys=True) + "\n")

    def test_human_output_has_every_capability_with_its_note(self):
        self.host("ok", list(EXECUTABLES))
        doc, out = self.report(), self.cli("doctor")[1]
        for info in (doc["orca"], *doc["providers"].values()):
            for cap, v in info["capabilities"].items():
                self.assertIn(f"  {cap} {v['level']}: {v['note']}\n", out)

    def test_launch_options_leaves_out_what_an_agent_cannot_take(self):
        P = wf.wfgraph.providers
        for prov in P.PROVIDERS:
            model, effort, notes = P.launch_options(prov, "m", "high")
            takes = prov != "gemini"
            self.assertEqual((model, effort, len(notes)),
                             ("m", "high", 0) if takes else (None, None, 2), prov)
        self.assertEqual(P.launch_options("opencode", "m", "high"), ("m", "high", []))
        self.assertEqual(P.launch_options("gemini", None, None), (None, None, []))

    def test_start_switch_and_review_omit_unsupported_flags(self):
        repo = self.tmp / "repo"
        repo.mkdir()
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
        cwd = os.getcwd()
        os.chdir(repo)
        self.addCleanup(os.chdir, cwd)
        session = {**self.env, "ORCA_AGENT_SESSION_ID": "s1"}
        for argv, env in ((("start", "t1", "gemini", "x"), self.env),
                          (("switch", "t1", "gemini"), self.env),
                          (("review", "t1", "gemini"), self.env),
                          (("review", "t1", "gemini"), session)):
            for extra in (("--model", "m1", "--effort", "high"), ("--effort", "high")):
                with self.subTest(argv=argv, extra=extra, supervised=env is session):
                    code, out = self.cli(*argv, *extra, "--dry-run", env=env)
                    self.assertEqual(code, 0, out)
                    command = [line for line in out.splitlines() if line.startswith("$ ")][0]
                    self.assertIn("--agent gemini", out)
                    self.assertNotIn("--model", command)
                    self.assertNotIn("--effort", command)
                    self.assertIn("note: effort high not passed", out)
                    self.assertEqual("--model" in extra, "note: model m1 not passed" in out)
        code, out = self.cli("start", "t2", "codex", "x", "--model", "m1", "--effort", "high",
                             "--dry-run")
        self.assertIn("--model m1 --effort high", out)
        self.assertNotIn("not passed", out)

    def test_target_clis_and_graph_providers_come_from_the_table(self):
        P = wf.wfgraph.providers
        self.assertEqual(wf.CLIS, {p: exe for p, (exe, _) in P.PROVIDERS.items()})
        self.assertEqual(wf.wfgraph.graph.PROVIDERS, tuple(P.PROVIDERS))


if __name__ == "__main__":
    unittest.main()


# --------------------------------------------------------------------------- claude settings and hook

GUARD_PATH = wf.HOOKS_DIR / wf.GUARD
WORKFLOW_PATH = Path(wf.__file__).resolve()


def usage_line(tokens: int, sidechain: bool = False) -> str:
    return json.dumps({"type": "assistant", "isSidechain": sidechain, "message": {
        "role": "assistant", "usage": {"input_tokens": 10, "cache_creation_input_tokens": 0,
                                       "cache_read_input_tokens": tokens - 10,
                                       "output_tokens": 5}}}) + "\n"


class ClaudeSettingsTests(Base):
    def setUp(self):
        super().setUp()
        self.settings = self.home / ".claude" / "settings.json"
        self.settings.write_text(json.dumps({"theme": "dark", "env": {"KEEP": "1"}, "hooks": {
            "PostToolUse": [{"matcher": "*", "hooks": [{"type": "command",
                                                        "command": "orca-hook post"}]}]}},
            indent=2) + "\n")

    def test_install_merges_without_touching_other_settings_and_uninstall_restores(self):
        before = json.loads(self.settings.read_text())
        code, out = self.cli("install-claude-settings")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("hook PostToolUse: context guard, add", out)
        self.assertIn("model: set 'opusplan'", out)
        self.assertEqual(json.loads(self.settings.read_text()), before, "dry run wrote")
        code, out = self.cli("install-claude-settings", "--apply")
        self.assertEqual(code, wf.OK, out)
        s = json.loads(self.settings.read_text())
        self.assertEqual(s["theme"], "dark")
        self.assertEqual(s["env"], {"KEEP": "1", "CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000",
                                    "AW_WORKFLOW_SCRIPT": str(WORKFLOW_PATH)})
        self.assertEqual(s["model"], "opusplan")
        post = s["hooks"]["PostToolUse"]
        self.assertEqual(post[0]["hooks"][0]["command"], "orca-hook post")
        self.assertEqual(len(post), 2)
        self.assertIn("agent-workflow/context_guard.py", post[1]["hooks"][0]["command"])
        self.assertIn("UserPromptSubmit", s["hooks"])
        self.assertIn("Stop", s["hooks"])
        self.assertNotIn("PreCompact", s["hooks"])
        script = self.home / ".claude" / "agent-workflow" / "context_guard.py"
        self.assertEqual(script.read_bytes(), GUARD_PATH.read_bytes())
        self.assertTrue(os.access(script, os.X_OK))
        # idempotent, and check-global sees it
        self.assertIn("Nothing to do", self.cli("install-claude-settings", "--apply")[1])
        code, out = self.cli("check-global", "--targets", "claude", "--skip-skills")
        self.assertIn("[claude settings]", out)
        self.assertIn(": current", out.split("[claude settings]")[1])
        # uninstall returns the file to its original content
        code, out = self.cli("uninstall-claude-settings", "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertEqual(json.loads(self.settings.read_text()), before)
        self.assertFalse((self.home / ".claude" / "agent-workflow").exists())
        code, out = self.cli("check-global", "--targets", "claude", "--skip-skills")
        self.assertIn("not installed (optional", out)

    def forget_events(self):
        """Make the record look like an older install's: no list of events it was written in."""
        f = self.home / ".claude" / "agent-workflow" / wf.OWNED_FILE
        o = json.loads(f.read_text())
        o.pop(wf.EVENTS_KEY, None)
        f.write_text(json.dumps(o))

    def test_a_precompact_copy_is_kept_with_a_note_not_deleted(self):
        self.cli("install-claude-settings", "--apply")
        self.forget_events()
        s = json.loads(self.settings.read_text())
        old = {"hooks": [{"type": "command", "timeout": 5, "command": f"python3 {self.home / '.claude' / 'agent-workflow' / 'context_guard.py'}"}]}
        s["hooks"]["PreCompact"] = [old, {"hooks": [{"type": "command", "command": "mine"}]}]
        self.settings.write_text(json.dumps(s))
        code, out = self.cli("install-claude-settings", "--apply")
        self.assertIn("hook PreCompact: left alone", out)
        before = json.loads(self.settings.read_text())["hooks"]["PreCompact"]
        self.assertEqual(len(before), 2)
        self.cli("uninstall-claude-settings", "--apply")
        self.assertEqual(json.loads(self.settings.read_text())["hooks"]["PreCompact"], before)
        self.assertNotIn("AW_WORKFLOW_SCRIPT", json.loads(self.settings.read_text()).get("env", {}))

    def test_other_callbacks_grouped_with_the_guard_survive(self):
        self.cli("install-claude-settings", "--apply")
        self.forget_events()
        s = json.loads(self.settings.read_text())
        team = {"type": "command", "command": "team-notify"}
        for ev in ("Stop",):
            entry = s["hooks"][ev][0]
            entry["hooks"].append(team)
            s["hooks"][ev] = [entry]
        self.settings.write_text(json.dumps(s))
        for cmd in ("install-claude-settings", "uninstall-claude-settings"):
            self.cli(cmd, "--apply")
            h = json.loads(self.settings.read_text())["hooks"]
            for ev in ("Stop",):
                cmds = [x["command"] for e in h[ev] for x in e["hooks"]]
                self.assertIn("team-notify", cmds, (cmd, ev))
                self.assertEqual(sum("context_guard" in c for c in cmds),
                                 1 if cmd.startswith("install") and ev == "Stop" else 0)

    def test_another_profiles_guard_and_empty_arrays_are_not_ours(self):
        self.cli("install-claude-settings", "--apply")
        other = self.tmp / "other-profile" / "agent-workflow" / "context_guard.py"
        other.parent.mkdir(parents=True)
        other.write_text("")  # a live script of another profile
        cmd_other = f"python3 {other}"
        s = json.loads(self.settings.read_text())
        s["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": cmd_other}]})
        s["hooks"]["PreCompact"] = []
        self.settings.write_text(json.dumps(s))
        for cmd in ("install-claude-settings", "uninstall-claude-settings"):
            self.cli(cmd, "--apply")
            h = json.loads(self.settings.read_text())["hooks"]
            self.assertIn(cmd_other, [x["command"] for e in h["Stop"] for x in e["hooks"]], cmd)
            self.assertEqual(h["PreCompact"], [], cmd)

    def test_uninstall_through_a_symlinked_profile_path_removes_the_hook(self):
        self.cli("install-claude-settings", "--apply")
        link = self.tmp / "link"
        link.symlink_to(self.home / ".claude")
        code, out = self.cli("uninstall-claude-settings", "--apply",
                             env={**self.env, "CLAUDE_CONFIG_DIR": str(link)})
        self.assertNotIn("context_guard", self.settings.read_text())

    def test_a_relative_guard_path_and_a_private_script_value_are_not_ours_nor_shown(self):
        s = json.loads(self.settings.read_text())
        s["hooks"]["Stop"] = [{"hooks": [{"type": "command",
                                         "command": "python3 agent-workflow/context_guard.py"}]}]
        s.setdefault("env", {})["AW_WORKFLOW_SCRIPT"] = "/private/PLACE/workflow.py"
        self.settings.write_text(json.dumps(s))
        code, out = self.cli("install-claude-settings", "--apply")
        self.assertNotIn("PLACE", out)
        self.assertIn("python3 agent-workflow/context_guard.py", self.settings.read_text())
        self.cli("uninstall-claude-settings", "--apply")
        self.assertIn("python3 agent-workflow/context_guard.py", self.settings.read_text())

    def test_a_dangling_guard_command_of_unknown_origin_is_left_alone_with_a_note(self):
        self.cli("install-claude-settings", "--apply")
        old = "python3 /gone/old-profile/agent-workflow/context_guard.py"
        s = json.loads(self.settings.read_text())
        s["hooks"]["PreCompact"] = [{"hooks": [{"type": "command", "command":
            "TOKEN=SECRET python3 /gone/old-profile/agent-workflow/context_guard.py"}]},
            {"hooks": [{"type": "command", "command": r"python3 C:\\old\\agent-workflow\\context_guard.py --k=SECRET"}]}]
        self.settings.write_text(json.dumps(s))
        code, out = self.cli("install-claude-settings", "--apply")
        self.assertIn("left alone, a callback runs a context_guard.py that this install did not put here", out)
        self.assertNotIn("SECRET", out)
        self.assertNotIn("/gone/old-profile", out)
        self.assertNotIn("C:", out)
        self.cli("uninstall-claude-settings", "--apply")
        self.assertIn("/gone/old-profile", self.settings.read_text())
        # in a guard event, another callback that runs a guard is refused, never shown
        s["hooks"]["Stop"].append({"hooks": [{"type": "command", "command": old}]})
        self.settings.write_text(json.dumps(s))
        code, out = self.cli("install-claude-settings", "--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertNotIn("/gone/old-profile", out)

    def test_a_symlink_loop_in_an_unrelated_callback_does_not_abort(self):
        loop = self.tmp / "loop"
        loop.symlink_to(loop)
        s = json.loads(self.settings.read_text())
        s["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": f"python3 {loop}"}]}]
        self.settings.write_text(json.dumps(s))
        code, out = self.cli("install-claude-settings")
        self.assertEqual(code, wf.CHANGES, out)

    def test_a_moved_profile_still_cleans_up_its_recorded_command(self):
        self.cli("install-claude-settings", "--apply")
        old = json.loads(self.settings.read_text())["hooks"]["Stop"][0]["hooks"][0]["command"]
        moved = self.tmp / "moved"
        shutil.copytree(self.home / ".claude", moved)
        shutil.rmtree(self.home / ".claude")
        env = {**self.env, "CLAUDE_CONFIG_DIR": str(moved)}
        self.cli("install-claude-settings", "--apply", env=env)
        s = (moved / "settings.json").read_text()
        self.assertNotIn(old, s)
        self.cli("uninstall-claude-settings", "--apply", env=env)
        self.assertNotIn("context_guard", (moved / "settings.json").read_text())

    def test_uninstall_leaves_empty_arrays_of_a_profile_never_installed(self):
        s = json.loads(self.settings.read_text())
        s["hooks"]["Stop"] = []
        self.settings.write_text(json.dumps(s))
        self.cli("uninstall-claude-settings", "--apply")
        self.assertEqual(json.loads(self.settings.read_text())["hooks"]["Stop"], [])

    def test_user_values_are_kept_and_never_removed(self):
        s = json.loads(self.settings.read_text())
        s["model"] = "sonnet"
        s["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "150000"
        self.settings.write_text(json.dumps(s))
        code, out = self.cli("install-claude-settings", "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertIn("model: kept your value 'sonnet'", out)
        after = json.loads(self.settings.read_text())
        self.assertEqual(after["model"], "sonnet")
        self.assertEqual(after["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "150000")
        self.cli("uninstall-claude-settings", "--apply")
        after = json.loads(self.settings.read_text())
        self.assertEqual(after["model"], "sonnet")
        self.assertEqual(after["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "150000")
        self.assertNotIn("UserPromptSubmit", after.get("hooks", {}))
        self.assertNotIn("Stop", after.get("hooks", {}))

    def test_an_edited_guard_callback_refuses_install_and_survives_uninstall(self):
        self.cli("install-claude-settings", "--apply")
        for edit in (lambda s: s["hooks"]["Stop"][-1]["hooks"][0].update(timeout=45),
                     lambda s: s["hooks"]["Stop"][-1]["hooks"][0].update({"async": True}),
                     lambda s: s["hooks"]["PostToolUse"][-1].update(matcher="Bash")):
            self.cli("install-claude-settings", "--apply")
            s = json.loads(self.settings.read_text())
            edit(s)
            self.settings.write_text(json.dumps(s))
            self.assertIn("modified", self.cli("check-global", "--targets", "claude",
                                               "--skip-skills")[1])
            before = self.settings.read_text()
            self.assertEqual(self.cli("install-claude-settings", "--apply")[0], wf.REFUSED)
            self.assertEqual(self.settings.read_text(), before)
            self.assertEqual(self.cli("uninstall-claude-settings", "--apply")[0], wf.OK)
            self.assertTrue((self.home / ".claude" / "agent-workflow" / "context_guard.py").is_file(),
                            "a kept callback must not lose its script")
            self.assertIn("context_guard", self.settings.read_text())
            self.settings.write_text("{}")

    def test_upgrade_from_the_first_installer_keeps_manual_callbacks(self):
        self.cli("install-claude-settings", "--apply")
        d = self.home / ".claude" / "agent-workflow"
        s = json.loads(self.settings.read_text())
        mine = s["hooks"]["Stop"][-1]["hooks"][0]["command"]
        del s["hooks"]["Stop"]                       # the first installer had no Stop hook
        s["hooks"]["PostToolUse"].append({"hooks": [{"type": "command", "command": "echo manual"}]})
        self.settings.write_text(json.dumps(s))
        owned = json.loads((d / wf.OWNED_FILE).read_text())
        del owned[wf.COMMANDS_KEY]                   # and recorded no commands
        (d / wf.OWNED_FILE).write_text(json.dumps(owned))
        code, out = self.cli("install-claude-settings", "--apply")
        self.assertEqual(code, wf.OK, out)
        h = json.loads(self.settings.read_text())["hooks"]
        for ev in ("PostToolUse", "UserPromptSubmit", "Stop"):
            self.assertEqual(sum(x["command"] == mine for e in h[ev] for x in e["hooks"]), 1, ev)
        self.assertEqual(sum(x["command"] == "echo manual" for e in h["PostToolUse"]
                             for x in e["hooks"]), 1)
        self.assertNotIn("outside this profile", out)

    def test_alias_collisions_bad_ownership_files_and_odd_event_values_are_refused(self):
        self.cli("install-claude-settings", "--apply")
        real = self.home / ".claude" / "agent-workflow"
        alias = self.tmp / "alias"
        alias.symlink_to(real.parent)
        s = json.loads(self.settings.read_text())
        s["hooks"]["Stop"].append({"hooks": [{"type": "command", "timeout": 5,
                                              "command": f"python3 {alias / 'agent-workflow' / 'context_guard.py'}"}]})
        self.settings.write_text(json.dumps(s))
        env = {**self.env, "CLAUDE_CONFIG_DIR": str(alias)}
        self.assertEqual(self.cli("install-claude-settings", "--apply", env=env)[0], wf.REFUSED)
        for bad in ({}, None):
            s["hooks"]["Stop"] = bad
            self.settings.write_text(json.dumps(s))
            self.assertEqual(self.cli("install-claude-settings")[0], wf.REFUSED)
        del s["hooks"]["Stop"]
        self.settings.write_text(json.dumps(s))
        for bad in ([], {wf.COMMANDS_KEY: None}, {wf.COMMANDS_KEY: [1]}):
            (real / wf.OWNED_FILE).write_text(json.dumps(bad))
            self.assertEqual(self.cli("install-claude-settings")[0], wf.REFUSED, bad)

    def test_adopt_claims_a_first_installer_profile_and_events_are_scoped(self):
        self.cli("install-claude-settings", "--apply")
        d = self.home / ".claude" / "agent-workflow"
        s = json.loads(self.settings.read_text())
        mine = s["hooks"]["Stop"][-1]["hooks"][0]["command"]
        del s["hooks"]["Stop"]
        self.settings.write_text(json.dumps(s))
        (d / wf.OWNED_FILE).unlink()                 # the first installer could leave no record
        code, out = self.cli("install-claude-settings", "--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("--adopt", out)
        code, out = self.cli("install-claude-settings", "--apply", "--adopt")
        self.assertEqual(code, wf.OK, out)
        h = json.loads(self.settings.read_text())["hooks"]
        for ev in ("PostToolUse", "UserPromptSubmit", "Stop"):
            self.assertEqual(sum(x["command"] == mine for e in h[ev] for x in e["hooks"]), 1, ev)
        # a record without an event list (older install) still only claims the events it managed
        o = json.loads((d / wf.OWNED_FILE).read_text()); o.pop(wf.EVENTS_KEY); o.pop(wf.COMMANDS_KEY)
        (d / wf.OWNED_FILE).write_text(json.dumps(o))
        s = json.loads(self.settings.read_text())
        s["hooks"]["PreCompact"] = [{"hooks": [{"type": "command", "timeout": 5, "command": mine}]}]
        self.settings.write_text(json.dumps(s))
        self.assertEqual(self.cli("install-claude-settings", "--apply", "--adopt")[0], wf.OK)
        self.assertIn(mine, json.dumps(json.loads(self.settings.read_text())["hooks"]["PreCompact"]))
        (d / wf.OWNED_FILE).write_text(json.dumps({wf.EVENTS_KEY: None}))
        self.assertEqual(self.cli("uninstall-claude-settings", "--apply")[0], wf.REFUSED)
        self.assertIn(mine, json.dumps(json.loads(self.settings.read_text())["hooks"]["PreCompact"]))
        self.cli("install-claude-settings", "--apply", "--adopt")
        # a copy of the command in an event the toolkit never installed is not ours
        h["PreCompact"] = [{"hooks": [{"type": "command", "timeout": 5, "command": mine}]}]
        self.settings.write_text(json.dumps({**json.loads(self.settings.read_text()), "hooks": h}))
        self.cli("uninstall-claude-settings", "--apply")
        self.assertIn(mine, json.dumps(json.loads(self.settings.read_text())["hooks"]["PreCompact"]))

    def test_any_other_spelling_of_the_command_is_the_users_and_refuses_install(self):
        self.cli("install-claude-settings", "--apply")
        real = self.home / ".claude" / "agent-workflow"
        g = real / "context_guard.py"
        alias = self.tmp / "alias"
        alias.symlink_to(real)
        forms = [f"python3 -B {g}", f"python3 {alias / 'context_guard.py'}",
                 "python3 $HOME/.claude/agent-workflow/context_guard.py",
                 f"python3 -cpass {g}", f"python3 -V {g}", f"test -f {g}",
                 "python3 '$HOME/.claude/agent-workflow/context_guard.py'",
                 "bash -c 'python3 \"$HOME/.claude/agent-workflow/context_guard.py\"'"]
        for form in forms:
            s = json.loads(self.settings.read_text())
            s["hooks"]["Stop"] = [{"hooks": [{"type": "command", "command": form}]}]
            self.settings.write_text(json.dumps(s))
            before = self.settings.read_text()
            self.assertEqual(self.cli("install-claude-settings", "--apply")[0], wf.REFUSED, form)
            self.assertEqual(self.settings.read_text(), before)
            self.cli("uninstall-claude-settings", "--apply")
            self.assertEqual(json.loads(self.settings.read_text())["hooks"]["Stop"][0]["hooks"][0]["command"],
                             form)
            self.assertTrue(g.is_file(), form)  # any mention keeps the script
            self.cli("uninstall-claude-settings", "--apply")
            s["hooks"]["Stop"] = []
            self.settings.write_text(json.dumps(s))
            self.cli("install-claude-settings", "--apply")
        self.settings.write_text(json.dumps({"hooks": [1]}))
        self.assertNotEqual(self.cli("uninstall-claude-settings")[0], wf.REFUSED)
        self.assertEqual(self.cli("install-claude-settings")[0], wf.REFUSED)
        self.settings.write_text(json.dumps({"env": None}))
        self.assertEqual(self.cli("install-claude-settings", "--compact-window", "0")[0], wf.REFUSED)

    def test_a_manual_identical_callback_without_a_record_is_never_claimed(self):
        d = self.home / ".claude" / "agent-workflow"
        d.mkdir(parents=True)
        g = d / "context_guard.py"
        g.write_text("# mine\n")
        before = {"hooks": {"Stop": [{"hooks": [{"type": "command", "timeout": 5,
                                                 "command": f"python3 {g}"}]}]}}
        self.settings.write_text(json.dumps(before))
        self.cli("uninstall-claude-settings", "--apply")
        self.assertEqual(json.loads(self.settings.read_text()), before)
        self.assertEqual(g.read_text(), "# mine\n")
        self.assertEqual(self.cli("install-claude-settings", "--apply")[0], wf.REFUSED)
        self.assertEqual(json.loads(self.settings.read_text()), before)
        # a record that holds only the model does not make the callback ours either
        (d / wf.OWNED_FILE).write_text(json.dumps({"model": "opusplan"}))
        self.cli("uninstall-claude-settings", "--apply")
        self.assertEqual(json.loads(self.settings.read_text())["hooks"], before["hooks"])

    def test_status_reports_a_stray_guard_callback_as_modified(self):
        self.cli("install-claude-settings", "--apply")
        s = json.loads(self.settings.read_text())
        s["hooks"]["PostToolUse"].append({**s["hooks"]["PostToolUse"][-1], "matcher": "Bash"})
        self.settings.write_text(json.dumps(s))
        self.assertIn("modified", self.cli("check-global", "--targets", "claude", "--skip-skills")[1])
        s["hooks"]["PostToolUse"].pop()
        s["hooks"]["Stop"].append({"hooks": [{"type": "command", "async": True,
                                              "command": "python3 -B context_guard.py"}]})
        self.settings.write_text(json.dumps(s))
        self.assertIn("modified", self.cli("check-global", "--targets", "claude", "--skip-skills")[1])

    def test_status_notices_a_missing_workflow_script_setting(self):
        self.cli("install-claude-settings", "--apply")
        s = json.loads(self.settings.read_text())
        del s["env"]["AW_WORKFLOW_SCRIPT"]
        self.settings.write_text(json.dumps(s))
        out = self.cli("check-global", "--targets", "claude", "--skip-skills")[1]
        self.assertIn("AW_WORKFLOW_SCRIPT is unset", out)

    def test_relative_claude_config_dir_installs_absolute_commands(self):
        alt = self.tmp / "relcfg"
        alt.mkdir()
        env = {**self.env, "CLAUDE_CONFIG_DIR": "relcfg"}
        cwd = os.getcwd()
        os.chdir(self.tmp)
        try:
            self.assertEqual(self.cli("install-claude-settings", "--apply", env=env)[0], wf.OK)
            out = self.cli("check-global", "--targets", "claude", "--skip-skills", env=env)[1]
        finally:
            os.chdir(cwd)
        cmd = json.loads((alt / "settings.json").read_text())["hooks"]["Stop"][0]["hooks"][0]["command"]
        self.assertIn(str(alt.resolve()), cmd.replace("'", ""))
        self.assertIn(": current", out.split("[claude settings]")[1])

    def test_hand_edit_after_install_is_kept_on_uninstall(self):
        self.cli("install-claude-settings", "--apply")
        s = json.loads(self.settings.read_text())
        s["model"] = "opus"
        self.settings.write_text(json.dumps(s))
        code, out = self.cli("uninstall-claude-settings", "--apply")
        self.assertIn("changed by hand", out)
        self.assertEqual(json.loads(self.settings.read_text())["model"], "opus")

    def test_options_config_dir_and_refusals(self):
        alt = self.tmp / "cfg"
        alt.mkdir()
        env = {**self.env, "CLAUDE_CONFIG_DIR": str(alt)}
        code, out = self.cli("install-claude-settings", "--apply", "--model", "none",
                             "--compact-window", "0", env=env)
        self.assertEqual(code, wf.OK, out)
        s = json.loads((alt / "settings.json").read_text())
        self.assertEqual(set(s), {"hooks", "env"})
        self.assertEqual(s["env"], {"AW_WORKFLOW_SCRIPT": str(WORKFLOW_PATH)})
        self.assertIn(str(alt / "agent-workflow" / "context_guard.py"),
                      s["hooks"]["PostToolUse"][0]["hooks"][0]["command"].replace("'", ""))
        self.assertEqual(self.cli("install-claude-settings", "--compact-window", "5000")[0],
                         wf.REFUSED)
        self.settings.write_text("{not json")
        code, out = self.cli("install-claude-settings", "--apply")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("not valid JSON", out)

    def test_backup_restores_settings(self):
        before = self.settings.read_bytes()
        code, out = self.cli("install-claude-settings", "--apply")
        bid = re.search(r"Backup id: (\S+)", out).group(1)
        code, out = self.cli("restore", bid, "--apply")
        self.assertEqual(code, wf.OK, out)
        self.assertEqual(self.settings.read_bytes(), before)
        self.assertFalse((self.home / ".claude" / "agent-workflow" / "context_guard.py").exists())


class ContextGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aw-guard-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.transcript = self.tmp / "t.jsonl"

    def run_guard(self, event=None, **env):
        ev = {"session_id": "s1", "transcript_path": str(self.transcript),
              "hook_event_name": "PostToolUse", **(event or {})}
        # a fake HOME, so a real ~/.config/agent-workflow/context.json cannot leak in
        full = {"PATH": os.environ.get("PATH", ""), "TMPDIR": str(self.tmp),
                "HOME": str(self.tmp / "home"), "XDG_CONFIG_HOME": str(self.tmp / "home" / ".config"),
                **env}
        r = subprocess.run([sys.executable, "-I", str(GUARD_PATH)], input=json.dumps(ev),
                           capture_output=True, text=True,
                           env={k: v for k, v in full.items() if v is not None})
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout) if r.stdout.strip() else None

    def write(self, *tokens, sidechain_last=False):
        lines = ['{"cut line\n'] + [usage_line(t) for t in tokens]
        if sidechain_last:
            lines.append(usage_line(900_000, sidechain=True))
        self.transcript.write_text("".join(lines) + '{"type": "user"}\n')

    def test_warns_once_per_step_and_resets_after_compaction(self):
        self.write(50_000)
        self.assertIsNone(self.run_guard())
        self.write(50_000, 155_000, sidechain_last=True)
        out = self.run_guard()
        ctx = out["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "PostToolUse")
        self.assertIn("about 155k tokens", ctx["additionalContext"])
        self.assertIn("task-handoff", ctx["additionalContext"])
        self.write(180_000)
        self.assertIsNone(self.run_guard({"hook_event_name": "UserPromptSubmit"}))
        self.write(205_000)
        self.assertIn("205k", self.run_guard()["hookSpecificOutput"]["additionalContext"])
        self.write(30_000)  # after /compact
        self.assertIsNone(self.run_guard())
        self.write(125_000)
        self.assertIsNone(self.run_guard())
        self.write(150_000)
        self.assertIsNotNone(self.run_guard())

    def test_stop_blocks_once_past_the_line_and_lets_the_handoff_finish(self):
        stop = {"hook_event_name": "Stop"}
        self.write(170_000)
        self.assertIsNone(self.run_guard(stop))
        self.write(190_000)
        out = self.run_guard(stop)
        self.assertEqual(out["decision"], "block")
        self.assertIn("task-handoff", out["reason"])
        self.assertIn("190k", out["reason"])
        self.assertIn("aw switch <ID> <agent>", out["reason"])
        self.assertIsNone(self.run_guard(stop))  # same step: no second block
        self.write(220_000)
        self.assertIsNone(self.run_guard(stop))  # still the same step
        self.write(190_000)  # a dip above the line is jitter, not a compaction
        self.assertIsNone(self.run_guard(stop))
        self.write(245_000)
        self.assertIsNotNone(self.run_guard(stop))  # next step
        self.write(40_000)  # after /compact the step resets
        self.assertIsNone(self.run_guard(stop))
        self.write(185_000)
        self.assertIsNotNone(self.run_guard(stop))

    def test_a_forced_stop_below_the_line_resets_the_step(self):
        stop = {"hook_event_name": "Stop"}
        self.write(190_000)
        self.assertIsNotNone(self.run_guard(stop))
        self.write(204_000, 42_000)  # compacted, then a forced stop
        self.assertIsNone(self.run_guard({**stop, "stop_hook_active": True}))
        self.write(190_000)
        self.assertIsNotNone(self.run_guard(stop))

    def test_block_starts_the_fresh_session_itself_and_falls_back(self):
        self.write(190_000)
        stop = {"hook_event_name": "Stop"}
        script = self.tmp / "workflow.py"
        script.write_text("")
        out = self.run_guard(stop, AW_WORKFLOW_SCRIPT=str(script))
        self.assertIn(f"{script} switch <ID> claude --worktree", out["reason"])
        self.assertIn('"path:$(git rev-parse --show-toplevel)"', out["reason"])  # survives spaces
        self.assertIn("in your chat reply", out["reason"])
        self.assertIn("no leading zero", out["reason"])
        self.assertIn("`issue/abc`, `task/#42`", out["reason"])
        self.assertIn("at most 10 digits", out["reason"])
        self.assertIn("`issue/<n>` with <n> a positive plain number", out["reason"])
        self.assertIn("issue/<n>", out["reason"])
        self.assertIn("do not retry", out["reason"])
        out = self.run_guard({**stop, "session_id": "b"},
                             AW_WORKFLOW_SCRIPT=str(self.tmp / "gone.py"))
        self.assertNotIn("switch <ID> claude", out["reason"])
        self.assertIn("give the user the exact command", out["reason"])

    def test_block_message_releases_before_switching_and_never_forces(self):
        self.write(190_000)
        script = self.tmp / "workflow.py"
        script.write_text("")
        reason = self.run_guard({"hook_event_name": "Stop"}, AW_WORKFLOW_SCRIPT=str(script))["reason"]
        self.assertIn(f"{script} release <ID> --worktree", reason)
        self.assertLess(reason.index("release <ID>"), reason.index("switch <ID> claude"))
        self.assertLess(reason.index("--apply"), reason.index("switch <ID> claude"))
        self.assertIn("Only if you are this task's writer", reason)
        self.assertIn("A reviewer or planner writes its report and does not release or switch",
                      reason)
        self.assertIn("don't retry and don't use --force", reason)
        self.assertIn("If either exits 2", reason)
        fallback = self.run_guard({"hook_event_name": "Stop", "session_id": "c"},
                                  AW_WORKFLOW_SCRIPT=str(self.tmp / "gone.py"))["reason"]
        self.assertLess(fallback.index("aw release <ID>"), fallback.index("aw switch <ID>"))

    def test_the_hook_imports_only_the_standard_library_it_always_did(self):
        text = (Path(wf.__file__).resolve().parent.parent / "hooks" / "context_guard.py"
                ).read_text(encoding="utf-8")
        found = sorted(set(re.findall(r"^\s*(?:import|from)\s+([a-z_]+)", text, re.M)))
        self.assertEqual(found, ["__future__", "contextlib", "fcntl", "json", "msvcrt", "os",
                                 "pathlib", "re", "shlex", "stat", "subprocess", "sys",
                                 "tempfile"])
        for banned in ("workflow", "wfowner", "wfgraph", "wfbudget"):
            self.assertNotIn(banned, found)
        self.assertNotIn("owners/", text)  # it never reads the ownership records

    def test_a_relative_workflow_script_falls_back_to_telling_the_user(self):
        self.write(190_000)
        (self.tmp / "workflow.py").write_text("")
        out = self.run_guard({"hook_event_name": "Stop"}, AW_WORKFLOW_SCRIPT="workflow.py")
        self.assertNotIn("switch <ID> claude", out["reason"])

    def test_the_launch_targets_the_project_dir_even_with_spaces(self):
        self.write(190_000)
        script = self.tmp / "workflow.py"
        script.write_text("")
        out = self.run_guard({"hook_event_name": "Stop"}, AW_WORKFLOW_SCRIPT=str(script),
                             CLAUDE_PROJECT_DIR="/work/My Project")
        self.assertIn("--worktree 'path:/work/My Project'", out["reason"])
        self.assertIn("cd '/work/My Project' && python3", out["reason"])
        self.assertIn("make no more changes", out["reason"])
        self.assertIn("Only read-only commands", out["reason"])
        self.assertNotIn("make no more tool calls", out["reason"])
        self.assertIn("do not launch another", out["reason"])
        # #101 review 3: a coordinator with no ID launches directly and waits for a message
        self.assertIn("If there is no ID (see above) and you are a coordinator", out["reason"])
        self.assertIn("with no release, switch, task record or claim: `orca agent launch "
                      "--worktree 'path:/work/My Project' --agent claude", out["reason"])
        self.assertIn("compare both HEAD and status with those values", out["reason"])
        self.assertIn("send `## Takeover` with the HEAD and status it read to that address before "
                      "editing", out["reason"])
        self.assertIn("Otherwise, with no ID, do not launch: write the handoff in your chat",
                      out["reason"])
        self.assertIn("a section in the local HANDOFF.md, or, as a coordinator, a message to your "
                      "session address", out["reason"])
        self.assertNotIn("TAKEOVER", out["reason"])
        # #101 re-review: an earlier receipt at the same HEAD must not end the wait
        self.assertIn("count the `## Takeover` receipts naming your HEAD already there",
                      out["reason"])
        self.assertIn("one more than that count", out["reason"])
        self.assertIn("never list the handoff file itself as dirty", out["reason"])

    def test_the_launch_targets_the_git_root_of_the_current_directory(self):
        repo = self.tmp / "other wt" / "sub"
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo.parent)], check=True)
        script = self.tmp / "workflow.py"
        script.write_text("")
        self.write(190_000)
        env = {"AW_WORKFLOW_SCRIPT": str(script), "CLAUDE_PROJECT_DIR": "/start/dir"}
        out = self.run_guard({"hook_event_name": "Stop", "cwd": str(repo)}, **env)
        top = str(repo.parent.resolve())
        self.assertIn(f"--worktree 'path:{top}'", out["reason"])  # not the start dir
        out = self.run_guard({"hook_event_name": "Stop", "cwd": str(self.tmp / "nogit"),
                              "session_id": "n"}, **env)
        self.assertIn("--worktree path:/start/dir", out["reason"])  # not a repo: project dir

    def test_an_unrelated_checkout_and_odd_names_are_handled(self):
        task, other = self.tmp / "task", self.tmp / "oth er "
        for d in (task, other):
            d.mkdir()
            subprocess.run(["git", "init", "-q", str(d)], check=True)
        script = self.tmp / "workflow.py"
        script.write_text("")
        self.write(190_000)
        out = self.run_guard({"hook_event_name": "Stop", "cwd": str(other)},
                             AW_WORKFLOW_SCRIPT=str(script), CLAUDE_PROJECT_DIR=str(task))
        self.assertIn(f"path:{task.resolve()}", out["reason"])  # not the unrelated checkout
        self.assertNotIn("oth er", out["reason"])
        out = self.run_guard({"hook_event_name": "Stop", "cwd": str(other), "session_id": "o"},
                             AW_WORKFLOW_SCRIPT=str(script))  # no project dir: trailing space kept
        self.assertIn(f"'path:{other.resolve()}'", out["reason"])

    def test_two_overlapping_stops_block_once(self):
        self.write(190_000)
        results = []

        def go():
            results.append(self.run_guard({"hook_event_name": "Stop"}))

        threads = [threading.Thread(target=go) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(r is not None for r in results), 1)

    def _guard_module(self, name):
        import importlib.util
        spec = importlib.util.spec_from_file_location(name, GUARD_PATH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_windows_locking_is_used_without_fcntl_and_failure_means_silence(self):
        mod = self._guard_module("guard_win")
        calls = []

        class FakeMsvcrt:
            LK_LOCK, LK_UNLCK, fail = 1, 0, False

            def locking(self, fd, mode, n):
                calls.append(mode)
                if self.fail and mode == self.LK_LOCK:
                    raise OSError("busy")

        mod.fcntl, mod.msvcrt = None, FakeMsvcrt()
        with mod.locked(self.tmp / "l1") as got:
            self.assertTrue(got)
        self.assertEqual(calls, [1, 0])  # locked, then unlocked
        mod.msvcrt.fail = True
        with mod.locked(self.tmp / "l1") as got:
            self.assertFalse(got)  # the caller stays silent

    def test_a_failed_common_dir_lookup_is_not_a_match(self):
        mod = self._guard_module("guard_git")
        a, b = self.tmp / "a", self.tmp / "b"
        for d in (a, b):
            d.mkdir()
            subprocess.run(["git", "init", "-q", str(d)], check=True)
        mod.git_out = lambda cwd, *args: "" if "--git-common-dir" in args else str(cwd)
        os.environ["CLAUDE_PROJECT_DIR"] = str(a)
        self.addCleanup(os.environ.pop, "CLAUDE_PROJECT_DIR", None)
        self.assertEqual(mod.task_root({"cwd": str(b)}), str(a))  # the project dir, not b

    def test_the_repo_root_keeps_a_trailing_space(self):
        d = self.tmp / "repo "
        d.mkdir()
        subprocess.run(["git", "init", "-q", str(d)], check=True)
        self.assertEqual(wf.git_toplevel(d), str(d.resolve()))

    def test_a_bad_warning_setting_stays_silent(self):
        self.write(190_000)
        for name in ("AW_CONTEXT_WARN", "AW_CONTEXT_STEP"):
            self.assertIsNone(self.run_guard(**{name: "oops"}))

    def test_a_forced_stop_does_not_use_up_the_step(self):
        stop = {"hook_event_name": "Stop"}
        self.write(190_000)
        self.assertIsNotNone(self.run_guard(stop))
        self.write(245_000)
        self.assertIsNone(self.run_guard({**stop, "stop_hook_active": True}))
        self.assertIsNotNone(self.run_guard(stop))  # the next ordinary stop still blocks

    def test_a_corrupt_marker_is_silent_once_then_healed(self):
        stop = {"hook_event_name": "Stop"}
        self.write(190_000)
        self.assertIsNotNone(self.run_guard(stop))
        marker = next((self.tmp / f"aw-context-{getattr(os, 'getuid', lambda: 'user')()}").glob("block-*"))
        marker.write_text("x1")
        self.assertIsNone(self.run_guard(stop))
        self.assertIsNotNone(self.run_guard(stop))

    def test_state_lives_in_a_private_directory(self):
        self.write(190_000)
        self.run_guard({"hook_event_name": "Stop"})
        d = self.tmp / f"aw-context-{getattr(os, 'getuid', lambda: 'user')()}"
        self.assertEqual(d.stat().st_mode & 0o777, 0o700)
        shutil.rmtree(d)
        d.symlink_to(self.tmp)  # a planted link must stop the hook, not be followed
        self.assertIsNone(self.run_guard({"hook_event_name": "Stop"}))
        self.assertEqual([p.name for p in self.tmp.glob("block-*")], [])

    def test_a_bad_setting_does_not_disable_the_others(self):
        self.write(190_000)
        out = self.run_guard({"hook_event_name": "Stop"}, AW_CONTEXT_WARN="oops")
        self.assertEqual(out["decision"], "block")
        self.write(160_000)
        self.assertIsNotNone(self.run_guard(AW_CONTEXT_BLOCK="x"))  # the warning still works
        self.write(300_000)  # a malformed block setting itself keeps the block silent
        self.assertIsNone(self.run_guard({"hook_event_name": "Stop", "session_id": "z"},
                                         AW_CONTEXT_BLOCK="oops"))
        for bad in ("oops", "0", "-5"):  # a bad step keeps the block silent too
            self.assertIsNone(self.run_guard({"hook_event_name": "Stop", "session_id": "q" + bad},
                                             AW_CONTEXT_STEP=bad))

    def test_warning_restarts_after_a_small_compaction(self):
        self.write(170_000)
        self.assertIsNotNone(self.run_guard())
        self.write(149_000)
        self.assertIsNone(self.run_guard())
        self.write(151_000)
        self.assertIsNotNone(self.run_guard())

    def test_stop_exemptions_each_suppress_a_block_that_would_fire(self):
        stop = {"hook_event_name": "Stop"}
        self.write(300_000)
        # Each case uses a fresh session id, so only the exemption under test can silence it.
        self.assertIsNotNone(self.run_guard({**stop, "session_id": "control"}))
        self.assertIsNone(self.run_guard({**stop, "session_id": "a", "stop_hook_active": True}))
        self.assertIsNone(self.run_guard({**stop, "session_id": "b"}, AW_CONTEXT_BLOCK="0"))
        self.assertIsNone(self.run_guard({**stop, "session_id": "c", "agent_id": "a1"}))

    def test_thresholds_subagents_and_bad_input_stay_silent(self):
        self.write(90_000)
        self.assertIsNotNone(self.run_guard(AW_CONTEXT_WARN="80000"))
        self.write(500_000)
        self.assertIsNone(self.run_guard({"agent_id": "a1"}))
        self.assertIsNone(self.run_guard({"transcript_path": str(self.tmp / "missing")}))
        r = subprocess.run([sys.executable, "-I", str(GUARD_PATH)], input="not json",
                           capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout), (0, ""))

    # ---- context.json policy
    def policy_file(self, doc, where="global", raw=None):
        path = (self.tmp / "home" / ".config" / "agent-workflow" if where == "global"
                else self.tmp / "proj" / ".agent-workflow") / "context.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(raw if raw is not None else json.dumps(doc))
        return path

    def write_model(self, tokens, model):
        line = json.loads(usage_line(tokens))
        line["message"]["model"] = model
        self.transcript.write_text(json.dumps(line) + "\n")

    def warns(self, tokens, model=None, sid="p", **env):
        self.write_model(tokens, model or "m-0")
        return self.run_guard({"session_id": sid}, CLAUDE_PROJECT_DIR=str(self.tmp / "proj"),
                              **env) is not None

    def blocks(self, tokens, model=None, sid="b", **env):
        self.write_model(tokens, model or "m-0")
        out = self.run_guard({"session_id": sid, "hook_event_name": "Stop"},
                             CLAUDE_PROJECT_DIR=str(self.tmp / "proj"), **env)
        return bool(out and out.get("decision") == "block")

    def test_policy_precedence_global_levels_project_and_env(self):
        doc = {"version": 1, "default": {"warn": 100_000},
               "providers": {"claude": {"warn": 120_000,
                                        "models": {"m-1": {"warn": 130_000}}}}}
        self.policy_file(doc)
        self.assertTrue(self.warns(125_000, "m-0", sid="a"))   # provider level, 120k
        self.assertFalse(self.warns(125_000, "m-1", sid="b"))  # model level, 130k
        self.assertTrue(self.warns(135_000, "m-1", sid="c"))
        self.policy_file({"version": 1, "default": {"warn": 100_000}})
        self.assertTrue(self.warns(105_000, sid="d"))          # global default beats built-in
        self.policy_file({"version": 1, "default": {"warn": 160_000}})
        self.policy_file({"version": 1, "default": {"warn": 100_000}}, "project")
        self.assertTrue(self.warns(110_000, sid="e"))          # project tightens
        self.assertFalse(self.warns(110_000, sid="f", AW_CONTEXT_WARN="300000"))  # env wins
        self.assertTrue(self.warns(110_000, sid="g", AW_CONTEXT_WARN="100000"))

    def test_policy_model_comes_from_the_transcript(self):
        self.policy_file({"version": 1, "providers": {"claude": {
            "models": {"m-1": {"compact": 250_000}}}}})
        self.assertFalse(self.blocks(190_000, "m-1", sid="m1"))
        self.assertTrue(self.blocks(190_000, "m-2", sid="m2"))
        self.assertTrue(self.blocks(190_000, None, sid="m3"))

    def test_policy_project_may_only_tighten(self):
        self.policy_file({"version": 1, "default": {"warn": 150_000}}, "project")
        self.assertTrue(self.warns(155_000, sid="a"))  # still 150k
        self.policy_file({"version": 1, "default": {"warn": 200_000}}, "project")
        self.assertTrue(self.warns(155_000, sid="b"))  # a raise is ignored
        self.policy_file({"version": 1, "default": {"warn": 50_000}}, "project")
        self.assertFalse(self.warns(100_000, sid="c"))  # below the floor (75k): ignored
        self.policy_file({"version": 1, "default": {"warn": 90_000}}, "project")
        self.assertTrue(self.warns(100_000, sid="d"))   # a valid tighten

    def test_policy_bad_layers_are_skipped_and_the_guard_still_works(self):
        bad = ['{"version": 1, "default": {"warn": 1, "warn": 2}}', "{nope", "[]",
               '{"version": 1, "default": {"warn": 9e9}}', '{"version": 1, "x": 1}',
               '{"version": 1, "default": {"warn": true}}',
               '{"version": 1, "providers": {"claude": {"models": {"m": {"models": {}}}}}}',
               "x" * 70_000]
        for i, raw in enumerate(bad):
            self.policy_file(None, raw=raw)
            self.assertTrue(self.warns(155_000, sid=f"w{i}"), raw[:40])
            self.assertTrue(self.blocks(190_000, sid=f"s{i}"), raw[:40])
        path = self.policy_file(None, raw="")
        path.unlink()
        os.mkfifo(path)  # a named pipe must neither hang nor count
        self.assertTrue(self.warns(155_000, sid="fifo"))
        path.unlink()
        # a bad global layer does not stop a good project layer
        self.policy_file(None, raw="{nope")
        self.policy_file({"version": 1, "default": {"warn": 100_000}}, "project")
        self.assertTrue(self.warns(110_000, sid="mix"))

    def test_policy_project_symlinks_are_not_followed(self):
        real = self.tmp / "elsewhere"
        real.mkdir()
        (real / "context.json").write_text('{"version": 1, "default": {"warn": 100000}}')
        proj = self.tmp / "proj"
        (proj / ".agent-workflow").mkdir(parents=True)
        (proj / ".agent-workflow" / "context.json").symlink_to(real / "context.json")
        self.assertFalse(self.warns(110_000, sid="file"))
        (proj / ".agent-workflow" / "context.json").unlink()
        (proj / ".agent-workflow").rmdir()
        (proj / ".agent-workflow").symlink_to(real)
        self.assertFalse(self.warns(110_000, sid="dir"))
        self.assertTrue(self.warns(155_000, sid="still"))

    def test_policy_global_symlink_is_followed(self):
        real = self.tmp / "dotfiles.json"
        real.write_text('{"version": 1, "default": {"warn": 100000}}')
        link = self.tmp / "home" / ".config" / "agent-workflow" / "context.json"
        link.parent.mkdir(parents=True)
        link.symlink_to(real)
        self.assertTrue(self.warns(110_000))

    def test_policy_env_still_isolates_per_setting(self):
        self.policy_file({"version": 1, "default": {"compact": 300_000}})
        self.assertFalse(self.blocks(190_000, sid="a"))
        self.assertTrue(self.blocks(190_000, sid="b", AW_CONTEXT_BLOCK="100000"))
        self.assertFalse(self.blocks(190_000, sid="c", AW_CONTEXT_BLOCK="0"))
        self.assertTrue(self.warns(155_000, sid="d", AW_CONTEXT_BLOCK="x"))  # a bad BLOCK
        self.assertFalse(self.blocks(190_000, sid="e", AW_CONTEXT_WARN="x"))  # bad WARN is Stop-safe

    def test_policy_no_home_means_no_global_layer(self):
        self.policy_file({"version": 1, "default": {"warn": 100_000}})
        self.assertFalse(self.warns(110_000, sid="a", HOME=None, XDG_CONFIG_HOME=None))
        self.policy_file({"version": 1, "default": {"warn": 100_000}}, "project")
        self.assertTrue(self.warns(110_000, sid="b", HOME=None, XDG_CONFIG_HOME=None))

    def test_policy_providers_match_the_capability_table(self):
        guard = wf._guard()
        self.assertEqual(guard.POLICY_PROVIDERS, tuple(wf.wfgraph.providers.PROVIDERS))
        self.assertEqual(set(guard.POLICY_DEFAULTS), set(guard.POLICY_RANGES))

    def test_policy_relative_or_tilde_global_path_is_ignored(self):
        proj = self.tmp / "proj"
        (proj / "local" / "agent-workflow").mkdir(parents=True)
        (proj / "local" / "agent-workflow" / "context.json").write_text(
            '{"version": 1, "default": {"warn": 10000000, "compact": 10000000}}')
        self.write_model(190_000, "m-0")
        ev = {"session_id": "rel", "transcript_path": str(self.transcript),
              "hook_event_name": "PostToolUse"}
        for xdg in ("local", "~/local"):
            ev["session_id"] = "rel" + str(len(xdg))
            r = subprocess.run([sys.executable, "-I", str(GUARD_PATH)], input=json.dumps(ev),
                               capture_output=True, text=True, cwd=proj,
                               env={"PATH": os.environ.get("PATH", ""), "TMPDIR": str(self.tmp),
                                    "XDG_CONFIG_HOME": xdg, "HOME": str(proj)})
            self.assertEqual(r.returncode, 0)
            self.assertIn("about 190k", r.stdout, xdg)  # the built-in warn still applies

    def test_malformed_usage_is_silent_in_the_hook(self):
        for bad in ("PRIVATE_MARKER", -5, True):
            line = json.loads(usage_line(900_000))
            line["message"]["usage"]["input_tokens"] = bad
            self.transcript.write_text(json.dumps(line) + "\n")
            r = subprocess.run([sys.executable, "-I", str(GUARD_PATH)], capture_output=True,
                               text=True, input=json.dumps({
                                   "session_id": "mal", "transcript_path": str(self.transcript),
                                   "hook_event_name": "PostToolUse"}),
                               env={"PATH": os.environ.get("PATH", ""), "TMPDIR": str(self.tmp)})
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))

    def test_last_usage_returns_tokens_and_model(self):
        self.write_model(155_000, "m-9")
        guard = wf._guard()
        self.assertEqual(guard.last_usage(self.transcript), (155_000, "m-9"))
        self.assertEqual(guard.context_tokens(self.transcript), 155_000)



# --------------------------------------------------------------------------- workflow graphs

def wf_task(tid, deps=(), **kw):
    t = {"id": tid, "objective": f"do {tid}", "depends_on": list(deps)}
    t.update(kw)
    return t


def wf_data(*tasks, **kw):
    d = {"version": 1, "tasks": list(tasks)}
    d.update(kw)
    return d


@unittest.skipUnless(shutil.which("git"), "git is required")
class ContextCommandTests(Base):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "proj"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "one")
        self.tpath = self.tmp / "sess.jsonl"

    def ctx(self, *argv, env=None):
        code, out = self.cli("context", "--repo", str(self.repo), *argv, env=env)
        return code, out, dict(l.split(": ", 1) for l in out.splitlines() if ": " in l
                               and not l.startswith("why"))

    def put(self, doc, where="global", raw=None):
        path = (self.home / ".config" / "agent-workflow" if where == "global"
                else self.repo / ".agent-workflow") / "context.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(raw if raw is not None else json.dumps(doc))

    def state_file(self, key="k"):
        return self.tmp / "state" / "context" / f"{key}.json"

    def test_resolution_and_sources(self):
        self.put({"version": 1, "providers": {"codex": {"warn": 120_000, "models": {
            "gpt-x": {"compact": 250_000}}}}})
        self.put({"version": 1, "default": {"warn": 100_000, "handoff": 400_000}}, "project")
        code, out, kv = self.ctx("--provider", "codex", "--model", "gpt-x", "--tokens", "110000")
        self.assertEqual(code, 0, out)
        self.assertEqual(kv["model"], "gpt-x")
        self.assertIn("warn=100000 (project)", kv["thresholds"])
        self.assertIn("compact=250000 (global)", kv["thresholds"])
        self.assertIn("handoff=200000 (builtin)", kv["thresholds"])
        self.assertIn("handoff=400000 (project): weaker than 200000", kv["ignored"])
        self.assertEqual(kv["strategy"], "continue")
        self.assertIn("Dry run: observation not recorded", out)

    def test_env_applies_to_claude_only(self):
        env = dict(self.env, AW_CONTEXT_WARN="90000")
        _, _, kv = self.ctx("--provider", "claude", "--tokens", "100000", env=env)
        self.assertIn("warn=90000 (env)", kv["thresholds"])
        _, _, kv = self.ctx("--provider", "codex", "--tokens", "100000", env=env)
        self.assertIn("warn=150000 (builtin)", kv["thresholds"])

    def test_unavailable_tokens_exit_0(self):
        code, out, kv = self.ctx("--provider", "codex")
        self.assertEqual(code, 0, out)
        self.assertTrue(kv["tokens"].startswith("unavailable ("))
        for key in ("idle", "head_drift", "base_drift", "task_switch"):
            self.assertTrue(kv[key].startswith("unavailable ("), key)
        self.assertEqual(kv["strategy"], "continue")
        self.assertIn("pass --tokens", out)

    def test_transcript_reads_tokens_and_model(self):
        line = json.loads(usage_line(185_000))
        line["message"]["model"] = "m-7"
        line["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 600))
        self.tpath.write_text(json.dumps(line) + "\n")
        self.put({"version": 1, "providers": {"claude": {"models": {"m-7": {"warn": 111_111}}}}})
        code, out, kv = self.ctx("--provider", "claude", "--transcript", str(self.tpath))
        self.assertEqual(code, 1, out)
        self.assertEqual((kv["tokens"], kv["model"], kv["strategy"]), ("185000", "m-7", "compact"))
        self.assertIn("warn=111111 (global)", kv["thresholds"])
        self.assertTrue(kv["idle"].startswith("no (10 minutes"), kv["idle"])
        self.assertNotIn("usage", out)

    def test_idle_makes_a_fresh_session(self):
        line = json.loads(usage_line(1_000))
        line["timestamp"] = "2020-01-01T00:00:00Z"
        self.tpath.write_text(json.dumps(line) + "\n")
        code, out, kv = self.ctx("--provider", "claude", "--transcript", str(self.tpath))
        self.assertEqual((code, kv["strategy"]), (1, "checkpoint_fresh"), out)
        self.assertIn("why: idle", out)

    def test_exit_1_for_each_pending_strategy(self):
        code, _, kv = self.ctx("--provider", "codex", "--tokens", "190000")
        self.assertEqual((code, kv["strategy"]), (1, "compact"))
        code, _, kv = self.ctx("--provider", "codex", "--tokens", "250000")
        self.assertEqual((code, kv["strategy"]), (1, "checkpoint_fresh"))
        code, _, kv = self.ctx("--provider", "antigravity", "--tokens", "190000")
        self.assertEqual((code, kv["strategy"]), (1, "checkpoint_fresh"))
        code, _, kv = self.ctx("--provider", "gemini", "--tokens", "190000")
        self.assertEqual((code, kv["strategy"]), (1, "checkpoint_fresh"))  # no compaction command

    def test_exit_2_cases(self):
        for argv in (("--provider", "nope", "--tokens", "1"),
                     ("--provider", "codex", "--tokens", "1", "--transcript", str(self.tpath)),
                     ("--provider", "codex", "--transcript", str(self.tpath)),
                     ("--provider", "codex", "--tokens", "1", "--session", "a/b"),
                     ("--provider", "codex", "--tokens", "1", "--apply"),
                     ("--provider", "claude", "--transcript", str(self.tmp / "missing"))):
            self.assertEqual(self.ctx(*argv)[0], 2, argv)
        self.put(None, raw="{bad")
        code, out, _ = self.ctx("--provider", "codex", "--tokens", "1")
        self.assertEqual(code, 2)
        self.assertIn("context.json", out)
        self.assertNotIn("{bad", out)  # no file content in the message
        self.put(None, raw="{}")  # version missing
        self.assertEqual(self.ctx("--provider", "codex", "--tokens", "1")[0], 2)
        self.put({"version": 1})
        self.put(None, "project", raw='{"version": 1, "default": {"warn": 0}}')
        self.assertEqual(self.ctx("--provider", "codex", "--tokens", "1")[0], 2)

    def test_apply_writes_a_private_state_file_and_dry_run_writes_nothing(self):
        self.ctx("--provider", "codex", "--tokens", "1000", "--session", "k")
        self.assertFalse(self.state_file().exists())
        code, out, _ = self.ctx("--provider", "codex", "--tokens", "1000", "--session", "k",
                                "--apply")
        self.assertEqual(code, 0, out)
        self.assertIn(f"Recorded: {self.state_file()}", out)
        self.assertEqual(stat.S_IMODE(self.state_file().stat().st_mode), 0o600)
        doc = json.loads(self.state_file().read_text())
        self.assertEqual((doc["tokens"], doc["provider"], doc["branch"], doc["compactions"]),
                         (1000, "codex", "main", 0))
        self.state_file().write_text("{nope")
        code, out, _ = self.ctx("--provider", "codex", "--tokens", "1", "--session", "k")
        self.assertEqual(code, 2)
        self.assertIn("remove it", out)

    def test_compaction_is_counted_across_observations(self):
        args = ("--provider", "codex", "--session", "k", "--apply")
        self.assertEqual(self.ctx(*args, "--tokens", "185000")[2]["strategy"], "compact")
        self.assertEqual(self.ctx(*args, "--tokens", "186000")[2]["strategy"], "checkpoint_fresh")
        code, _, kv = self.ctx(*args, "--tokens", "30000")
        self.assertEqual((code, kv["compactions"]), (0, "1 of 1"))

    def test_task_switch_head_drift_and_base_drift(self):
        args = ("--provider", "codex", "--tokens", "1000", "--session", "k")
        self.ctx(*args, "--apply")
        code, _, kv = self.ctx(*args)
        self.assertEqual((code, kv["task_switch"], kv["head_drift"]), (0, "no", "no"))
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "two")  # a fast-forward is fine
        self.assertEqual(self.ctx(*args)[2]["head_drift"], "no")
        self.ctx(*args, "--apply")
        git(self.repo, "checkout", "-q", "--orphan", "other")  # unrelated history, same branch name
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "x")
        git(self.repo, "branch", "-q", "-M", "main")
        code, out, kv = self.ctx(*args)
        self.assertEqual((code, kv["head_drift"], kv["strategy"]), (1, "yes", "checkpoint_fresh"))
        self.assertIn("why: head_drift", out)
        git(self.repo, "checkout", "-q", "-b", "elsewhere")
        code, out, kv = self.ctx(*args)
        self.assertEqual((code, kv["task_switch"]), (1, "yes"))
        self.assertIn("why: task_switch", out)

    def test_base_drift_counts_local_commits_behind(self):
        git(self.repo, "checkout", "-q", "-b", "feature")
        for i in range(3):
            git(self.repo, "checkout", "-q", "main")
            git(self.repo, "commit", "-q", "--allow-empty", "-m", f"m{i}")
        git(self.repo, "checkout", "-q", "feature")
        base = ("--provider", "codex", "--tokens", "1000", "--base", "main")
        code, out, kv = self.ctx(*base)
        self.assertEqual((code, kv["base_drift"]), (0, "no (3 commits behind main)"), out)
        self.put({"version": 1, "default": {"base_drift": 4}})
        self.put({"version": 1, "default": {"base_drift": 2}}, "project")
        code, out, kv = self.ctx(*base)
        self.assertEqual((code, kv["base_drift"].startswith("yes")), (1, True), out)
        self.assertIn("why: base_drift", out)
        self.assertEqual(self.ctx("--provider", "codex", "--tokens", "1", "--base=-x")[0], 2)
        for bad in ("-1", "1_000", "0x10", "1.5", ""):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.ctx("--provider", "codex", f"--tokens={bad}")

    def test_quota_transfer_and_fresh(self):
        usage = self.tmp / "state" / "budget" / "usage.json"
        usage.parent.mkdir(parents=True)
        usage.write_text(json.dumps({"authorized": ["codex", "claude"], "providers": {
            "codex": {"limit": 10, "used": 10}, "claude": {"limit": 10, "used": 1}}}))
        code, out, kv = self.ctx("--provider", "codex", "--tokens", "1000")
        self.assertEqual((code, kv["strategy"]), (1, "provider_transfer"), out)
        self.assertEqual(kv["quota"], "exhausted, alternative claude")
        usage.write_text(json.dumps({"authorized": ["codex", "claude"], "providers": {
            "codex": {"limit": 10, "used": 10}, "claude": {"limit": 10, "used": 9}}}))
        code, out, kv = self.ctx("--provider", "codex", "--tokens", "1000")
        self.assertEqual((code, kv["strategy"]), (1, "checkpoint_fresh"), out)
        usage.write_text("{bad")
        self.assertEqual(self.ctx("--provider", "codex", "--tokens", "1")[0], 2)

    def test_hook_and_cli_resolve_the_same_values(self):
        self.put({"version": 1, "default": {"warn": 140_000},
                  "providers": {"claude": {"models": {"m-1": {"compact": 170_000}}}}})
        self.put({"version": 1, "default": {"warn": 100_000}}, "project")
        guard = wf._guard()
        env = {"HOME": str(self.home), "CLAUDE_PROJECT_DIR": str(self.repo)}
        with mock.patch.dict(os.environ, env, clear=False):
            os.environ.pop("XDG_CONFIG_HOME", None)
            hook = guard.policy_values("m-1")
        _, _, kv = self.ctx("--provider", "claude", "--model", "m-1", "--tokens", "1")
        cli = {m[0]: m[1] for m in re.findall(r"(\w+)=(\d+) \(", kv["thresholds"])}
        self.assertEqual({k: int(v) for k, v in cli.items()}, hook)

    def test_launch_prompts_carry_the_one_session_sentence(self):
        for text in (wf.START_PROMPT, wf.ISSUE_START_PROMPT, wf.SWITCH_NOTE):
            self.assertIn("Use this session for this task only: start a fresh one for unrelated "
                          "work, and pass state between workers through the task record or "
                          "handoff, not shared chat.", text)

    # ---- review round 1
    def test_git_signals_never_lazy_fetch(self):
        origin = self.tmp / "origin"
        origin.mkdir()
        git(origin, "init", "-q", "-b", "main")
        git(origin, "commit", "-q", "--allow-empty", "-m", "only-there")
        sha = subprocess.run(["git", "-C", str(origin), "rev-parse", "HEAD"], capture_output=True,
                             text=True).stdout.strip()
        git(self.repo, "remote", "add", "origin", str(origin))
        git(self.repo, "config", "extensions.partialClone", "origin")
        git(self.repo, "config", "remote.origin.promisor", "true")
        git(self.repo, "config", "remote.origin.partialclonefilter", "blob:none")
        has = lambda: subprocess.run(  # noqa: E731 - the check itself must not fetch either
            ["git", "-C", str(self.repo), "cat-file", "-e", sha], capture_output=True,
            env={**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}).returncode == 0
        self.assertFalse(has())
        code, out, kv = self.ctx("--provider", "codex", "--tokens", "1", "--base", sha)
        self.assertEqual(code, 0, out)
        self.assertTrue(kv["base_drift"].startswith("unavailable"), out)
        self.assertFalse(has(), "a dry run fetched an object")

    def test_stale_session_stays_stale_after_recording(self):
        args = ("--provider", "codex", "--tokens", "1000", "--session", "k")
        self.ctx(*args, "--apply")
        git(self.repo, "checkout", "-q", "-b", "elsewhere")
        for _ in range(3):
            code, _, kv = self.ctx(*args, "--apply")
            self.assertEqual((code, kv["task_switch"]), (1, "yes"))
        self.assertEqual(json.loads(self.state_file().read_text())["branch"], "main")
        git(self.repo, "checkout", "-q", "main")
        self.assertEqual(self.ctx(*args)[0], 0)  # back on the recorded branch
        # a backward HEAD reset stays stale too
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "two")
        self.ctx(*args, "--apply")
        git(self.repo, "reset", "-q", "--hard", "HEAD~1")
        for _ in range(2):
            code, _, kv = self.ctx(*args, "--apply")
            self.assertEqual((code, kv["head_drift"]), (1, "yes"))
        git(self.repo, "checkout", "-q", "-B", "main", "HEAD@{1}") if False else None

    def test_recording_outside_git_keeps_the_baseline(self):
        args = ("--provider", "codex", "--tokens", "1000", "--session", "k")
        self.ctx(*args, "--apply")
        before = json.loads(self.state_file().read_text())
        outside = self.tmp / "nogit"
        outside.mkdir()
        code, out = self.cli("context", "--repo", str(outside), *args, "--apply")
        self.assertEqual(code, 0, out)
        after = json.loads(self.state_file().read_text())
        self.assertEqual((after["branch"], after["head"]), (before["branch"], before["head"]))
        self.assertTrue(after["head"])

    def test_global_path_must_be_absolute(self):
        (self.repo / "local" / "agent-workflow").mkdir(parents=True)
        (self.repo / "local" / "agent-workflow" / "context.json").write_text(
            '{"version": 1, "default": {"warn": 10000000, "compact": 10000000}}')
        env = dict(self.env, XDG_CONFIG_HOME="local")
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)
        code, out, kv = self.ctx("--provider", "codex", "--tokens", "190000", env=env)
        self.assertIn("compact=180000 (builtin)", kv["thresholds"])
        self.assertEqual(kv["strategy"], "compact")
        env = dict(self.env, XDG_CONFIG_HOME="~/x")
        self.assertIn("warn=150000 (builtin)", self.ctx("--provider", "codex", env=env)[2]["thresholds"])
        guard = wf._guard()
        self.assertIsNone(guard.global_policy_path("local", None))
        self.assertIsNone(guard.global_policy_path("~/x", "rel"))
        self.assertEqual(guard.global_policy_path("local", "/h"),
                         Path("/h/.config/agent-workflow/context.json"))
        self.assertEqual(guard.global_policy_path("/x", "/h"),
                         Path("/x/agent-workflow/context.json"))

    def test_state_paths_are_refused_not_followed(self):
        args = ("--provider", "codex", "--tokens", "1000", "--session", "k", "--apply")
        root = self.tmp / "state"
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        root.mkdir()
        (root / "context").symlink_to(elsewhere)
        self.assertEqual(self.ctx(*args)[0], 2)
        self.assertEqual(list(elsewhere.iterdir()), [])
        (root / "context").unlink()
        (root / "context").mkdir()
        (elsewhere / "t.json").write_text("{}")
        (root / "context" / "k.json").symlink_to(elsewhere / "t.json")
        self.assertEqual(self.ctx(*args)[0], 2)
        self.assertEqual((elsewhere / "t.json").read_text(), "{}")
        (root / "context" / "k.json").unlink()
        os.mkfifo(root / "context" / "k.json")
        self.assertEqual(self.ctx(*args)[0], 2)  # no hang
        (root / "context" / "k.json").unlink()
        (root / "context").rmdir()
        root.rmdir()
        root.write_text("not a directory")
        code, out, _ = self.ctx(*args)
        self.assertEqual(code, 2, out)
        self.assertNotIn("Traceback", out)

    def test_corrupt_state_is_refused(self):
        self.ctx("--provider", "codex", "--tokens", "1", "--session", "k", "--apply")
        good = json.loads(self.state_file().read_text())
        bads = [dict(good, compactions=-1), dict(good, head="a\x00b"), dict(good, head="main"),
                dict(good, compact_pending="no"), dict(good, version=True),
                dict(good, strategy="bogus"), dict(good, extra=1), dict(good, tokens=-5)]
        raws = [json.dumps(b) for b in bads] + ["[" * 3000 + "]" * 3000,
                '{"version": 1, "version": 1}', "[]", "x" * 70_000]
        for raw in raws:
            self.state_file().write_text(raw)
            code, out, _ = self.ctx("--provider", "codex", "--tokens", "1", "--session", "k")
            self.assertEqual(code, 2, raw[:60])
            self.assertIn("remove it", out)
            self.assertNotIn("Traceback", out)

    def test_malformed_transcript_is_unavailable_and_content_free(self):
        for bad in ("PRIVATE_MARKER", -5, True, 1.5, [1], {"a": "PRIVATE_MARKER"}):
            line = json.loads(usage_line(1000))
            line["message"]["usage"]["input_tokens"] = bad
            self.tpath.write_text(json.dumps(line) + "\n")
            code, out, kv = self.ctx("--provider", "claude", "--transcript", str(self.tpath))
            self.assertEqual(code, 0, out)
            self.assertTrue(kv["tokens"].startswith("unavailable"), (bad, out))
            self.assertNotIn("PRIVATE_MARKER", out)
        self.assertIsNone(wf._guard().last_usage(self.tpath))
        self.tpath.write_text('[ "usage" ]\n' + "[" * 3000 + '"usage"' + "]" * 3000 + "\n"
                              '{"timestamp": {"PRIVATE_MARKER": 1}, "x": "usage"}\n'
                              '{"timestamp": "9999-12-31T23:59:59-23:59"}\n')
        code, out, kv = self.ctx("--provider", "claude", "--transcript", str(self.tpath))
        self.assertEqual(code, 0, out)
        self.assertNotIn("PRIVATE_MARKER", out)

    def test_transcript_implies_claude(self):
        self.tpath.write_text(usage_line(1000))
        code, out, kv = self.ctx("--transcript", str(self.tpath))
        self.assertEqual((code, kv["provider"], kv["tokens"]), (0, "claude", "1000"), out)
        self.assertEqual(self.ctx("--tokens", "1")[0], 2)

    def test_refusals_are_content_free_and_paths_escaped(self):
        self.put(None, raw=json.dumps({"version": 1, "default": {"K" * 64_000: 1}}))
        code, out, _ = self.ctx("--provider", "codex", "--tokens", "1")
        self.assertEqual(code, 2)
        self.assertLess(len(out), 1000)
        self.put(None, raw='{"version": 1, "providers": {"%s": {}}}' % ("Z" * 5000))
        code, out, _ = self.ctx("--provider", "codex", "--tokens", "1")
        self.assertLess(len(out), 1000)
        self.put({"version": 1})
        env = dict(self.env, AGENT_WORKFLOW_STATE_DIR=str(self.tmp / "st\x1b[31mx"))
        code, out, _ = self.ctx("--provider", "codex", "--tokens", "1", "--session", "k",
                                "--apply", env=env)
        self.assertEqual(code, 0, out)
        self.assertNotIn("\x1b", out)
        self.assertIn("Recorded:", out)

    def test_branch_with_undecodable_bytes_is_unavailable(self):
        (self.repo / ".git" / "HEAD").write_bytes(b"ref: refs/heads/\xff\xfe\n")
        code, out, _ = self.ctx("--provider", "codex", "--tokens", "1")
        self.assertNotIn("Traceback", out)
        self.assertIn(code, (0, 1))

    def test_unordered_thresholds_still_count_compactions(self):
        self.put({"version": 1, "default": {"warn": 200_000, "compact": 180_000,
                                            "handoff": 400_000, "max_compactions": 2}})
        args = ("--provider", "codex", "--session", "k", "--apply")
        self.assertEqual(self.ctx(*args, "--tokens", "185000")[2]["strategy"], "compact")
        _, _, kv = self.ctx(*args, "--tokens", "20000")
        self.assertEqual(kv["compactions"], "1 of 2")
        self.assertEqual(self.ctx(*args, "--tokens", "185000")[2]["strategy"], "compact")
        self.assertEqual(json.loads(self.state_file().read_text())["compactions"], 1)

    def test_project_file_swapped_for_a_symlink_after_the_check(self):
        real = self.tmp / "alt"
        real.mkdir()
        (real / "context.json").write_text('{"version": 1, "default": {"warn": 100000}}')
        (self.repo / ".agent-workflow").symlink_to(real)
        guard = wf._guard()
        with mock.patch.object(os.path, "islink", return_value=False):  # the race, simulated
            with self.assertRaises(ValueError):
                guard.read_policy(self.repo / ".agent-workflow" / "context.json", True)
    # ---- round 2
    def test_descriptor_path_is_selected_on_posix(self):
        if os.name != "posix" or not hasattr(os, "O_NOFOLLOW"):
            self.skipTest("posix only")
        self.assertTrue(wf._DIRFD)  # was False on macOS: os.replace is not in supports_dir_fd

    def doc(self, **kw):
        return dict({"version": 1, "provider": "codex", "model": None, "branch": "main",
                     "head": "a" * 40, "strategy": "continue", "compactions": 0,
                     "compact_pending": False, "observed_at": 1, "tokens": 5}, **kw)

    def test_state_dir_swapped_after_validation_stays_inside(self):
        if not wf._DIRFD:
            self.skipTest("descriptor path unavailable")
        root = self.tmp / "st"
        root.mkdir()
        elsewhere = self.tmp / "elsewhere"
        elsewhere.mkdir()
        real = root / "context"

        def swap(n):  # runs after the directory descriptor is open
            os.rename(real, root / "moved")
            real.symlink_to(elsewhere)
            return b"\x01" * n

        with mock.patch.object(wf.os, "urandom", swap):
            wf._write_context_state(root, "k", self.doc())
        self.assertEqual(list(elsewhere.iterdir()), [])
        self.assertTrue((root / "moved" / "k.json").is_file())

    def test_state_dir_vanishing_on_create_is_refused(self):
        root = self.tmp / "st"
        real_mkdir = os.mkdir

        def mkdir_then_vanish(path, *a, **k):
            real_mkdir(path, *a, **k)
            os.rmdir(path)

        cwd = Path.cwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        with mock.patch.object(wf.os, "mkdir", mkdir_then_vanish):
            with self.assertRaises(wf.Refused):
                wf._write_context_state(root, "k", self.doc())
        self.assertFalse((self.tmp / "k.json").exists())  # nothing written in the cwd
        self.assertEqual([p.name for p in root.rglob("*") if p.is_file()], [])

    def test_state_fallback_path_writes_and_refuses_symlinks(self):
        args = ("--provider", "codex", "--tokens", "1000", "--session", "k", "--apply")
        with mock.patch.object(wf, "_DIRFD", False):
            self.assertEqual(self.ctx(*args)[0], 0)
            self.assertEqual(self.ctx(*args)[0], 0)
            self.assertTrue(self.state_file().is_file())
            elsewhere = self.tmp / "elsewhere"
            elsewhere.mkdir()
            self.state_file().unlink()
            (self.tmp / "state" / "context").rmdir()
            (self.tmp / "state" / "context").symlink_to(elsewhere)
            self.assertEqual(self.ctx(*args)[0], 2)
            self.assertEqual(list(elsewhere.iterdir()), [])

    def test_detached_head_can_be_recorded_repeatedly(self):
        git(self.repo, "checkout", "-q", "--detach")
        args = ("--provider", "codex", "--tokens", "1000", "--session", "k", "--apply")
        for _ in range(3):
            code, out, _ = self.ctx(*args)
            self.assertEqual(code, 0, out)
        self.assertIsNone(json.loads(self.state_file().read_text())["branch"])

    def test_every_recordable_observation_is_readable(self):
        long_branch = "a" * 200 + "/" + "b" * 100
        git(self.repo, "checkout", "-q", "-b", long_branch)
        model = "m" * 200
        args = ("--provider", "codex", "--tokens", "1000", "--session", "k", "--apply")
        for _ in range(2):
            code, out, _ = self.ctx(*args, "--model", model)
            self.assertEqual(code, 0, out)
        code, out, _ = self.ctx(*args, "--model", "m" * 201)
        self.assertEqual(code, 2, out)
        self.assertEqual(json.loads(self.state_file().read_text())["model"], model)

    def test_switch_to_a_branch_with_new_commits_keeps_the_whole_baseline(self):
        args = ("--provider", "codex", "--tokens", "1000", "--session", "k")
        self.ctx(*args, "--apply")
        before = json.loads(self.state_file().read_text())
        git(self.repo, "checkout", "-q", "-b", "other")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "child")
        self.assertEqual(self.ctx(*args, "--apply")[0], 1)
        after = json.loads(self.state_file().read_text())
        self.assertEqual((after["branch"], after["head"]), (before["branch"], before["head"]))
        git(self.repo, "checkout", "-q", "main")
        self.assertEqual(self.ctx(*args)[0], 0)

    def test_incomplete_state_is_refused(self):
        self.ctx("--provider", "codex", "--tokens", "1", "--session", "k", "--apply")
        good = json.loads(self.state_file().read_text())
        bads = [{"version": 1, "compact_pending": True}, {"compact_pending": True},
                {k: v for k, v in good.items() if k != "branch"},
                dict(good, model="m" * 201), dict(good, version=1.0), dict(good, version=2.0)]
        for bad in bads:
            self.state_file().write_text(json.dumps(bad))
            code, out, _ = self.ctx("--provider", "codex", "--tokens", "190000", "--session", "k")
            self.assertEqual(code, 2, bad)
        good.pop("tokens")  # tokens is the one optional field
        self.state_file().write_text(json.dumps(good))
        self.assertEqual(self.ctx("--provider", "codex", "--tokens", "1", "--session", "k")[0], 0)

    def test_project_policy_fails_closed_without_a_safe_open(self):
        self.put({"version": 1, "default": {"warn": 100_000}}, "project")
        guard = wf._guard()
        path = self.repo / ".agent-workflow" / "context.json"
        for patches in ({"supports_dir_fd": set()}, {"O_NOFOLLOW": 0}):
            with mock.patch.multiple(os, create=True, **patches):
                with self.assertRaises(ValueError):
                    guard.read_policy(path, True)
                self.assertIsNone(guard.read_policy(self.repo / "nothing.json", True))
                code, out, _ = self.ctx("--provider", "codex", "--tokens", "1000")
                self.assertEqual(code, 2, out)  # a clean refusal, the file is not consumed
                self.assertIn("no safe way to open", out)
        code, out, kv = self.ctx("--provider", "codex", "--tokens", "1000")
        self.assertEqual(code, 0, out)  # with the capability back it is read normally
        # a static symlink is not followed when the descriptor path is gone
        real = self.tmp / "alt.json"
        real.write_text('{"version": 1, "default": {"warn": 100000}}')
        path.unlink()
        path.symlink_to(real)
        with mock.patch.object(os, "supports_dir_fd", set()):
            with self.assertRaises(ValueError):
                guard.read_policy(path, True)

    def test_unreadable_usage_line_does_not_fall_back_to_an_older_record(self):
        guard = wf._guard()
        self.tpath.write_text(usage_line(190_000) + '["usage"]\n')
        self.assertIsNone(guard.last_usage(self.tpath))
        self.tpath.write_text(usage_line(190_000) + json.dumps(
            {"type": "assistant", "message": ["usage"]}) + "\n")
        self.assertIsNone(guard.last_usage(self.tpath))
        self.tpath.write_text(usage_line(190_000) + '{"cut usage\n')  # a cut line is skipped
        self.assertEqual(guard.last_usage(self.tpath)[0], 190_000)

    def test_one_model_id_rule(self):
        guard = wf._guard()
        for model, ok in (("m" * 200, True), ("m" * 201, False), ("a b", False), ("", False),
                          ("x\x1b", False), (None, False)):
            self.assertEqual(guard.valid_model(model), ok, repr(model))
        with self.assertRaises(ValueError):
            guard.validate_policy({"version": 1, "providers": {"codex": {"models": {
                "m" * 201: {"warn": 1000}}}}})
        line = json.loads(usage_line(1000))
        line["message"]["model"] = "m" * 201
        self.tpath.write_text(json.dumps(line) + "\n")
        self.assertEqual(guard.last_usage(self.tpath), (1000, None))
        code, out, _ = self.ctx("--provider", "codex", "--model", "m" * 201)
        self.assertEqual(code, 2, out)

    def rec(self):
        return self.ctx("--provider", "codex", "--tokens", "1000", "--session", "k", "--apply")

    def test_detached_first_record_then_another_branch_is_detected(self):
        git(self.repo, "checkout", "-q", "--detach")
        self.rec()
        git(self.repo, "checkout", "-q", "main")
        self.assertEqual(self.rec()[0], 0)
        self.assertEqual(json.loads(self.state_file().read_text())["branch"], "main")
        git(self.repo, "checkout", "-q", "-b", "other")
        git(self.repo, "commit", "-q", "--allow-empty", "-m", "b")
        code, _, kv = self.rec()
        self.assertEqual((code, kv["task_switch"]), (1, "yes"))

    def test_unborn_first_record_then_reset_is_detected(self):
        fresh = self.tmp / "fresh"
        fresh.mkdir()
        git(fresh, "init", "-q", "-b", "main")
        self.repo = fresh
        self.rec()
        self.assertIsNone(json.loads(self.state_file().read_text())["head"])
        git(fresh, "commit", "-q", "--allow-empty", "-m", "a")
        git(fresh, "commit", "-q", "--allow-empty", "-m", "b")
        self.assertEqual(self.rec()[0], 0)
        git(fresh, "reset", "-q", "--hard", "HEAD~1")
        code, _, kv = self.rec()
        self.assertEqual((code, kv["head_drift"].split(" ")[0]), (1, "yes"))

    def test_first_record_outside_git_then_inside(self):
        outside = self.tmp / "nogit"
        outside.mkdir()
        args = ("--provider", "codex", "--tokens", "1000", "--session", "k", "--apply")
        self.assertEqual(self.cli("context", "--repo", str(outside), *args)[0], 0)
        self.assertEqual(self.rec()[0], 0)
        st = json.loads(self.state_file().read_text())
        self.assertEqual(st["branch"], "main")
        self.assertTrue(st["head"])


class SchedulerStartTests(unittest.TestCase):
    def test_start_honours_the_skip_ready_used(self):
        s = wf.wfgraph.Scheduler(wf_data(wf_task("21"), wf_task("h"), wf_task("z")), 2)
        s.start("h")
        s.held.add("h")
        s.finish("h", False, retry=False)
        self.assertEqual(s.ready({"21"}), ["z"])
        s.start("z", {"21"})
        self.assertEqual(s.status["z"], "running")


class WorkflowValidateTests(Base):
    def errors(self, data, **kw):
        return wf.wfgraph.validate(data, **kw)

    def test_valid_graph(self):
        self.assertEqual(self.errors(wf_data(wf_task("a"), wf_task("b", ["a"]))), [])

    def test_cycle(self):
        errs = self.errors(wf_data(wf_task("a", ["c"]), wf_task("b", ["a"]), wf_task("c", ["b"])))
        self.assertEqual(errs, ["dependency cycle: a -> c -> b -> a"])

    def test_self_dependency(self):
        self.assertIn("task a: depends on itself", self.errors(wf_data(wf_task("a", ["a"]))))

    def test_missing_dependency(self):
        self.assertIn("task a: missing dependency 'zz'",
                      self.errors(wf_data(wf_task("a", ["zz"]))))

    def test_duplicate_id(self):
        self.assertIn("duplicate task id 'a'", self.errors(wf_data(wf_task("a"), wf_task("a"))))

    def test_shared_file(self):
        errs = self.errors(wf_data(wf_task("a", files=["src/x.py"]),
                                   wf_task("b", files=["./src/x.py"])))
        self.assertEqual(errs, ["tasks a and b both own 'src/x.py'"])

    def test_directory_overlaps_file(self):
        errs = self.errors(wf_data(wf_task("a", files=["src"]), wf_task("b", files=["src/x.py"])))
        self.assertEqual(len(errs), 1)
        self.assertIn("tasks a and b both own", errs[0])

    def test_sibling_paths_do_not_overlap(self):
        self.assertEqual(self.errors(wf_data(wf_task("a", files=["src/a"]),
                                             wf_task("b", files=["src/ab"]))), [])

    def test_unknown_provider(self):
        self.assertIn("task a: unknown provider 'gpt'",
                      self.errors(wf_data(wf_task("a", provider="gpt")))[0])

    def test_command_outside_allowlist(self):
        errs = self.errors(wf_data(wf_task("a", validation=[["rm", "-rf", "/"]])))
        self.assertEqual(len(errs), 1)
        self.assertIn("'rm' is outside the allowlist", errs[0])

    def test_command_with_path_or_shell_string_refused(self):
        for cmd in (["/usr/bin/python3", "x"], "python3 -m unittest", []):
            errs = self.errors(wf_data(wf_task("a", validation=[cmd])))
            self.assertEqual(len(errs), 1, cmd)

    def test_launch_cap(self):
        data = wf_data(wf_task("a"), wf_task("b"), wf_task("c", retry={"max_attempts": 2}))
        self.assertEqual(wf.wfgraph.planned_launches(data), 4)
        self.assertEqual(self.errors(data, max_launches=4), [])
        self.assertEqual(self.errors(data, max_launches=3),
                         ["planned launches 4 exceed the cap 3"])
        data["max_launches"] = 2
        self.assertEqual(self.errors(data), ["planned launches 4 exceed the cap 2"])

    def test_schema_shape_errors(self):
        self.assertIn("version must be 1 or 2, got 3", self.errors({"version": 3, "tasks": [wf_task("a")]}))
        self.assertIn("task a: unknown field 'x'", self.errors(wf_data(wf_task("a", x=1))))
        self.assertTrue(self.errors(wf_data(wf_task("a", files=["../etc/passwd"]))))
        self.assertTrue(self.errors(wf_data(wf_task("a", retry={"max_attempts": 9}))))
        self.assertTrue(self.errors(wf_data(wf_task("a", budget={"max_minutes": 0}))))
        self.assertTrue(self.errors(wf_data(wf_task("a", status="weird"))))
        self.assertTrue(self.errors(wf_data()))
        self.assertTrue(self.errors([]))

    def test_all_problems_reported_together(self):
        errs = self.errors(wf_data(wf_task("a", ["zz"], provider="gpt"), wf_task("a")))
        self.assertGreaterEqual(len(errs), 3)


    def test_running_is_not_an_initial_status(self):
        errs = self.errors(wf_data(wf_task("a", status="running"), wf_task("b", status="running")))
        self.assertEqual(len(errs), 2)
        self.assertTrue(all("status 'running'" in e for e in errs))

    def test_long_chain_neither_recurses_nor_hides_the_launch_cap(self):
        chain = [wf_task("t0")] + [wf_task(f"t{i}", [f"t{i - 1}"]) for i in range(1, 1100)]
        self.assertEqual(self.errors(wf_data(*chain)),
                         ["planned launches 1100 exceed the cap 10"])
        self.assertEqual(self.errors(wf_data(*chain, max_launches=1100)), [])
        looped = [wf_task("t0", ["t1099"])] + chain[1:]
        self.assertIn("dependency cycle", self.errors(wf_data(*looped, max_launches=1100))[0])

    def test_ownership_compares_names_ignoring_case_and_unicode_form(self):
        two = lambda a, b: wf_data(wf_task("a", files=[a]), wf_task("b", files=[b]))
        self.assertEqual(len(self.errors(two("src/main.py", "SRC/main.py"))), 1)
        self.assertEqual(len(self.errors(two("caf\u00e9.py", "cafe\u0301.py"))), 1)
        self.assertEqual(len(self.errors(two("src/", "src/./main.py"))), 1)

    def test_ownership_is_by_name_only_and_dotdot_is_refused(self):
        """Documented limit: a symlink or hard link aliasing two names is not seen."""
        (self.tmp / "src").mkdir()
        (self.tmp / "alias").symlink_to(self.tmp / "src")
        two = lambda a, b: wf_data(wf_task("a", files=[a]), wf_task("b", files=[b]))
        self.assertEqual(self.errors(two("src/main.py", "alias/main.py")), [])
        for bad in ("../x.py", "src/../x.py", "/etc/x", "src/.."):
            errs = self.errors(wf_data(wf_task("a", files=[bad])))
            self.assertEqual(len(errs), 1, bad)
            self.assertIn("relative and inside the repo", errs[0])

    def test_control_characters_and_odd_ids_and_versions(self):
        self.assertEqual(len(self.errors(wf_data(wf_task("a", files=["src/a\x00.py"])))), 1)
        self.assertEqual(len(self.errors(wf_data(wf_task("a", validation=[["python3", "x\x00"]])))), 1)
        self.assertEqual(len(self.errors(wf_data(wf_task("a\n")))), 1)
        for bad in (True, 1.0, "1"):
            self.assertEqual(len(self.errors(wf_data(wf_task("a"), version=bad))), 1, bad)

    def test_many_unique_keys_do_not_take_quadratic_time(self):
        f = self.tmp / "keys.json"
        f.write_text("{" + ",".join(f'"k{i}": 1' for i in range(100000)) + "}")
        start = time.monotonic()
        wf.wfgraph.load(f)
        self.assertLess(time.monotonic() - start, 3)

    def test_invalid_dependency_status_does_not_crash_the_message(self):
        data = wf_data(wf_task("a", status="\ud800"), wf_task("b", ["a"], status="done"))
        self.assertTrue(any("initial status done but dependency 'a' is" in e
                            for e in self.errors(data)))
        f = self.tmp / "s.json"
        f.write_text(json.dumps(data))  # ensure_ascii keeps the lone surrogate as an escape
        self.assertEqual(self.cli("workflow", "validate", str(f))[0], 2)

    def test_drive_qualified_paths_are_refused(self):
        for bad in ("C:/outside/file.py", "D:outside.py", "c:x"):
            self.assertEqual(len(self.errors(wf_data(wf_task("a", files=[bad])))), 1, bad)

    def test_ownership_check_is_not_quadratic(self):
        tasks = [wf_task(f"t{i}", files=[f"d{i}/f{n}.py" for n in range(2000)]) for i in range(10)]
        start = time.monotonic()
        self.assertEqual(self.errors(wf_data(*tasks, max_launches=10)), [])
        self.assertLess(time.monotonic() - start, 2)
        clash = [wf_task("a", files=["src"]), wf_task("b", files=["x/y", "src/deep/f.py"]),
                 wf_task("c", files=["x"])]
        errs = self.errors(wf_data(*clash))
        self.assertEqual(len(errs), 2, errs)

    def test_ownership_message_survives_an_invalid_id_and_repeats_are_cheap(self):
        data = wf_data(wf_task("\ud800", files=["src/f.py"]), wf_task("b", files=["src/f.py"]))
        f = self.tmp / "o.json"
        f.write_text(json.dumps(data))
        self.assertEqual(self.cli("workflow", "validate", str(f))[0], 2)
        n = 3000
        tasks = [wf_task(f"t{i}", files=[f"src/f{i}.py"]) for i in range(n)]
        tasks.append(wf_task("z", files=["src"] * n))
        start = time.monotonic()
        errs = self.errors(wf_data(*tasks, max_launches=n + 1))
        self.assertLess(time.monotonic() - start, 1)
        self.assertEqual(len(errs), n)

    def test_drive_check_sees_the_normalized_name_and_fold_is_renormalized(self):
        for bad in ("./C:/outside/file.py", "./D:outside.py"):
            self.assertEqual(len(self.errors(wf_data(wf_task("a", files=[bad])))), 1, bad)
        two = wf_data(wf_task("a", files=["src/\ufb03\u0301.py"]),
                      wf_task("b", files=["src/ff\u00ed.py"]))
        self.assertEqual(len(self.errors(two)), 1)

    def test_invalid_retry_does_not_distort_the_launch_cap_or_crash(self):
        huge = {"max_attempts": 10 ** 4300 - 1}  # not parsed from a string (digit limit)
        errs = self.errors(wf_data(wf_task("a", retry=huge), wf_task("b", retry=huge)))
        self.assertEqual(len(errs), 2, errs)
        tasks = [wf_task(f"t{i}") for i in range(11)] + [wf_task("x", retry={"max_attempts": -5})]
        errs = self.errors(wf_data(*tasks))
        self.assertTrue(any("exceed the cap" in e for e in errs), errs)

    def test_ownership_message_does_not_forge_lines_from_an_id(self):
        errs = self.errors(wf_data(wf_task("bad\nforged diagnostic", files=["s.py"]),
                                   wf_task("b", files=["s.py"])))
        self.assertTrue(errs and all("\n" not in e for e in errs), errs)

    def test_unencodable_names_exit_2_under_an_ascii_terminal(self):
        data = wf_data(wf_task("a", provider="desconhecid\u00f3"))
        f = self.tmp / "u.json"
        f.write_text(json.dumps(data))
        out = subprocess.run([sys.executable, str(WORKFLOW_PATH), "workflow", "validate", str(f)],
                             capture_output=True, text=True,
                             env={**os.environ, "PYTHONIOENCODING": "ascii"})
        self.assertEqual(out.returncode, 2, out.stderr)
        self.assertNotIn("Traceback", out.stderr)

    def test_fail_option_does_not_forge_lines(self):
        f = self.tmp / "ok.json"
        f.write_text(json.dumps(wf_data(wf_task("a"))))
        code, out = self.cli("workflow", "run", str(f), "--mock", "--fail", "x\nforged")
        self.assertEqual(code, 2)
        self.assertEqual(len(out.strip().splitlines()), 1, out)

    def test_overlong_or_deep_owned_paths_are_refused_before_ownership_runs(self):
        for bad in ("a/" * 4000 + "f.py", "x" * 5000):
            errs = self.errors(wf_data(wf_task("a", files=[bad]), wf_task("b", files=[bad])))
            self.assertEqual(len(errs), 2, errs)
            self.assertTrue(all("path is longer" in e for e in errs), errs)

    def test_filename_with_a_newline_does_not_forge_output_lines(self):
        f = self.tmp / "w\nforged.json"
        f.write_text(json.dumps(wf_data(wf_task("a"))))
        code, out = self.cli("workflow", "validate", str(f))
        self.assertEqual((code, len(out.strip().splitlines())), (0, 1), out)
        f.write_text("{")
        code, out = self.cli("workflow", "validate", str(f))
        self.assertEqual(code, 2)
        self.assertFalse(any(l.startswith("forged") for l in out.splitlines()), out)

    def test_callers_stdout_error_policy_is_kept(self):
        d = self.tmp / "caf\u00e9"
        d.mkdir()
        out = subprocess.run([sys.executable, str(WORKFLOW_PATH), "check-project", str(d)],
                             capture_output=True, text=True,
                             env={**os.environ, "PYTHONIOENCODING": "ascii:ignore"})
        self.assertIn("caf", out.stdout)
        self.assertNotIn("\\xe9", out.stdout)
        out = subprocess.run([sys.executable, str(WORKFLOW_PATH), "check-project", str(d)],
                             capture_output=True, text=True,
                             env={**os.environ, "PYTHONIOENCODING": "ascii:strict"})
        self.assertNotIn("\\xe9", out.stdout)  # strict was asked for: other commands keep it

    def test_part_limit_counts_parts_not_slashes_and_unknown_user_name_is_escaped(self):
        ok = "/".join(["d"] * 63) + "/f.md"
        self.assertEqual(self.errors(wf_data(wf_task("a", docs=[ok]))), [])
        self.assertEqual(len(self.errors(wf_data(wf_task("a", docs=[ok + "/g"])))), 1)
        self.assertEqual(self.errors(wf_data(wf_task("a", files=["src" + "/" * 70 + "f.md"]))), [])
        code, out = self.cli("workflow", "validate", "~aw-no-such-user-20/x\nforged.json")
        self.assertEqual(code, 2)
        self.assertFalse(any(l.startswith("forged") for l in out.splitlines()), out)

    def test_backslash_in_a_path_is_refused_not_rewritten(self):
        errs = self.errors(wf_data(wf_task("a", files=["src\\x.py"])))
        self.assertEqual(len(errs), 1)
        self.assertIn("must use / as the separator", errs[0])

    def test_initial_terminal_states_must_fit_their_dependencies(self):
        both_failed = wf_data(wf_task("a", status="failed"), wf_task("b", ["a"], status="failed"))
        self.assertEqual(self.errors(both_failed),
                         ["task b: initial status failed but dependency 'a' is failed"])
        self.assertEqual(self.errors(wf_data(wf_task("a", status="blocked"))),
                         ["task a: initial status blocked needs a failed or blocked dependency"])
        lonely = wf_data(wf_task("a"), wf_task("b", ["a"], status="blocked"))
        self.assertEqual(self.errors(lonely), ["task b: initial status blocked needs a failed "
                                               "or blocked dependency"])
        ok = wf_data(wf_task("a", status="failed"), wf_task("b", ["a"], status="blocked"))
        self.assertEqual(self.errors(ok), [])

    def test_done_task_cannot_hide_a_failed_dependency(self):
        errs = self.errors(wf_data(wf_task("a", status="failed"),
                                   wf_task("b", ["a"], status="done"), wf_task("c", ["b"])))
        self.assertEqual(errs, ["task b: initial status done but dependency 'a' is failed"])

    def test_bad_characters_refused_through_the_cli(self):
        for bad in ("src/a\x00.py", "src/\ud800.py"):
            f = self.tmp / "bad.json"
            f.write_text(json.dumps(wf_data(wf_task("a", files=[bad]))))
            self.assertEqual(self.cli("workflow", "validate", str(f))[0], 2, bad)

    def test_unknown_home_user_in_the_path_is_refused(self):
        code, out = self.cli("workflow", "validate", "~no-such-user-aw20/x.json")
        self.assertEqual(code, 2, out)

    def test_non_regular_file_and_deep_nesting_refused(self):
        fifo = self.tmp / "pipe.json"
        os.mkfifo(fifo)
        with self.assertRaises(wf.wfgraph.WorkflowError):
            wf.wfgraph.load(fifo)
        for name, text in (("deep.json", '{"version": 1, "budget": ' + "[" * 100000 + "]" * 100000 + "}"),
                           ("deep2.json", '{"version": ' + "[" * 200 + "]" * 200 + ', "tasks": []}')):
            f = self.tmp / name
            f.write_text(text)
            with self.assertRaises(wf.wfgraph.WorkflowError, msg=name):
                wf.wfgraph.load(f)
        code, out = self.cli("workflow", "validate", str(self.tmp / "deep2.json"))
        self.assertEqual(code, 2, out)

    def test_override_does_not_mask_a_bad_max_launches_field(self):
        data = wf_data(wf_task("a"), max_launches="bogus")
        self.assertEqual(self.errors(data, max_launches=5),
                         ["max_launches must be a positive integer"])

    def test_duplicate_json_members_refused(self):
        p = self.tmp / "dup.json"
        p.write_text('{"version": 1, "tasks": [{"id": "a", "objective": "x", '
                     '"files": ["a.py"], "files": []}]}', encoding="utf-8")
        with self.assertRaises(wf.wfgraph.WorkflowError) as cm:
            wf.wfgraph.load(p)
        self.assertIn("duplicate member 'files'", cm.exception.errors[0])


class WorkflowSchedulerTests(Base):
    def test_a_deferred_task_is_ready_again_and_not_counted_as_running(self):
        s = wf.wfgraph.Scheduler(wf_data(wf_task("a"), wf_task("b")), cap=2)
        s.start("a")
        s.defer("a")
        self.assertEqual(s.running(), [])
        self.assertEqual(s.ready(), ["a", "b"])
        self.assertEqual(s.attempts["a"], 0)
        s.start("a")  # a deferred task can launch again
        self.assertEqual(s.running(), ["a"])
        self.assertEqual(s.attempts["a"], 1)

    def test_ready_sorted_and_capped(self):
        s = wf.wfgraph.Scheduler(wf_data(*(wf_task(i) for i in "dbca")), cap=3)
        self.assertEqual(s.ready(), ["a", "b", "c"])
        for i in s.ready():
            s.start(i)
        self.assertEqual(s.ready(), [])  # cap reached
        s.finish("b", True)
        self.assertEqual(s.ready(), ["d"])

    def test_never_exceeds_cap_in_a_run(self):
        data = wf_data(wf_task("root"), *(wf_task(f"t{i}", ["root"]) for i in range(7)))
        for cap in (1, 2, 3):
            res = wf.wfgraph.run_mock(data, cap)
            self.assertTrue(all(len(r["start"]) <= cap for r in res["rounds"]))
            self.assertEqual(set(res["status"].values()), {"done"})

    def test_dependency_order(self):
        data = wf_data(wf_task("c", ["a", "b"]), wf_task("b", ["a"]), wf_task("a"))
        res = wf.wfgraph.run_mock(data, 5)
        self.assertEqual([r["start"] for r in res["rounds"]], [["a"], ["b"], ["c"]])

    def test_failed_dependency_blocks_transitively_and_never_starts(self):
        data = wf_data(wf_task("a"), wf_task("b", ["a"]), wf_task("c", ["b"]), wf_task("d"))
        res = wf.wfgraph.run_mock(data, 5, fail={"a"})
        self.assertEqual(res["status"], {"a": "failed", "b": "blocked", "c": "blocked",
                                         "d": "done"})
        self.assertEqual(res["attempts"], {"a": 1, "b": 0, "c": 0, "d": 1})

    def test_retry_uses_attempts_then_fails(self):
        data = wf_data(wf_task("a", retry={"max_attempts": 3}), wf_task("b", ["a"]))
        res = wf.wfgraph.run_mock(data, 2, fail={"a"})
        self.assertEqual(res["attempts"]["a"], 3)
        self.assertEqual(res["status"], {"a": "failed", "b": "blocked"})

    def test_start_of_unready_task_refused(self):
        s = wf.wfgraph.Scheduler(wf_data(wf_task("a"), wf_task("b", ["a"])), cap=2)
        with self.assertRaises(ValueError):
            s.start("b")


class WorkflowCommandTests(Base):
    def write(self, data, name="wf.json"):
        p = self.tmp / name
        p.write_text(json.dumps(data), encoding="utf-8")
        return str(p)

    def test_run_mock_writes_no_bytecode_next_to_the_toolkit(self):
        copy = self.tmp / "toolkit"
        shutil.copytree(wf.TOOLKIT_ROOT / "scripts", copy / "scripts",
                        ignore=shutil.ignore_patterns("__pycache__"))
        example = wf.TOOLKIT_ROOT / "examples" / "workflow.example.json"
        r = subprocess.run([sys.executable, str(copy / "scripts" / "workflow.py"), "workflow",
                            "run", str(example), "--mock", "--home", str(self.home)],
                           capture_output=True, text=True, cwd=str(self.tmp))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(list(copy.rglob("__pycache__")), [])

    def test_validate_ok_and_refused(self):
        code, out = self.cli("workflow", "validate", self.write(wf_data(wf_task("a"))))
        self.assertEqual(code, 0)
        self.assertIn("valid (1 tasks, 1 planned launches)", out)
        code, out = self.cli("workflow", "validate", self.write(wf_data(wf_task("a", ["a", "x"]))))
        self.assertEqual(code, 2)
        self.assertIn("Refused:", out)
        self.assertIn("missing dependency 'x'", out)

    def test_validate_bad_json_and_missing_file(self):
        bad = self.tmp / "bad.json"
        bad.write_text("{nope", encoding="utf-8")
        self.assertEqual(self.cli("workflow", "validate", str(bad))[0], 2)
        self.assertEqual(self.cli("workflow", "validate", str(self.tmp / "absent.json"))[0], 2)

    def test_validate_max_launches_flag(self):
        path = self.write(wf_data(wf_task("a"), wf_task("b")))
        self.assertEqual(self.cli("workflow", "validate", path, "--max-launches", "1")[0], 2)
        self.assertEqual(self.cli("workflow", "validate", path, "--max-launches", "2")[0], 0)

    def test_run_without_mock_is_a_dry_run(self):
        code, out = self.cli("workflow", "run", self.write(wf_data(wf_task("a"))))
        self.assertEqual(code, 0)
        self.assertIn("Dry run: nothing launched", out)

    def test_run_mock_completes_example_without_subprocess_or_writes(self):
        example = str(Path(__file__).resolve().parent.parent / "examples" / "workflow.example.json")
        before = snapshot(self.tmp)
        with mock.patch("subprocess.run", side_effect=AssertionError("subprocess")), \
                mock.patch("subprocess.Popen", side_effect=AssertionError("subprocess")), \
                mock.patch("socket.socket", side_effect=AssertionError("network")):
            code, out = self.cli("workflow", "run", example, "--mock")
        self.assertEqual(code, 0)
        self.assertIn("round 2: api done, docs done", out)
        self.assertIn("mock run: 4 done", out)
        self.assertEqual(snapshot(self.tmp), before)

    def test_run_mock_failure_blocks_dependents_exit_1(self):
        path = self.write(wf_data(wf_task("a"), wf_task("b", ["a"])))
        code, out = self.cli("workflow", "run", path, "--mock", "--fail", "a")
        self.assertEqual(code, 1)
        self.assertIn("blocked (a dependency failed, never started): b", out)
        self.assertNotIn("b done", out)

    def test_run_mock_option_errors(self):
        path = self.write(wf_data(wf_task("a")))
        self.assertEqual(self.cli("workflow", "run", path, "--mock", "--fail", "zz")[0], 2)
        self.assertEqual(self.cli("workflow", "run", path, "--mock", "--concurrency", "0")[0], 2)
        invalid = self.write(wf_data(wf_task("a", provider="x")), "inv.json")
        self.assertEqual(self.cli("workflow", "run", invalid, "--mock")[0], 2)


class ProviderAdapterTests(Base):
    """Doctor, plan and run --apply against fake orca, claude, codex and agy on a temp PATH."""

    def setUp(self):
        super().setUp()
        self.log = self.tmp / "orca.log"
        self.reply = self.tmp / "reply.json"
        self.reply.write_text('{"ok": true, "result": {"orca_session_id": "s-1", '
                              '"outcome": {"kind": "structured"}}}')
        self.fake("agy")
        self.env["AW_PROFILE"] = "balanced"  # the default (eco) runs one task at a time
        self.installed = self.tmp / "installed.json"
        self.installed.write_text('{"ok": true, "result": {"agents": [{"id": "claude"}, '
                                  '{"id": "codex"}, {"id": "antigravity"}]}}')
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_OK}\n'
                          f'printf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          f'if [ -n "$FAIL_TASK" ]; then echo "boom" >&2; exit 3; fi\n'
                          f'/bin/cat "{self.reply}"')

    def fake(self, name, body="exit 0"):
        exe = self.bin / name
        exe.write_text(f"#!/bin/sh\n{body}\n")
        exe.chmod(0o755)

    def same_checkout(self):
        """Every worktree selector names the runner's own directory (relative docs, aliases)."""
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_SAME}\n'
                          f'printf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          f'if [ -n "$FAIL_TASK" ]; then echo "boom" >&2; exit 3; fi\n'
                          f'/bin/cat "{self.reply}"')

    def linked_checkouts(self):
        """Every worktree name is a linked worktree of the runner's repository: distinct
        checkouts of one repository, as tasks of a run that may run together need."""
        git_exe = shutil.which("git")
        git(self.tmp, "commit", "-q", "--allow-empty", "-m", "i")
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'if [ "$2" = show ]; then d="$PWD/.wt/${{4#*:}}"\n'
                          f'  [ -e "$d" ] || "{git_exe}" worktree add -q --detach "$d" >/dev/null 2>&1\n'
                          f'  printf \'{{"result": {{"worktree": {{"path": "%s"}}}}}}\' "$d"; exit 0; fi\n'
                          f'printf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          f'if [ -n "$FAIL_TASK" ]; then echo "boom" >&2; exit 3; fi\n'
                          f'/bin/cat "{self.reply}"')

    def write(self, data):
        p = self.tmp / "wf.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return str(p)

    def run_apply(self, path, answers, env=None, *extra):
        shutil.rmtree(self.tmp / "state" / "runs", ignore_errors=True)  # each call is a fresh run
        with mock.patch.object(sys, "stdin", io.StringIO(answers)):
            return self.cli("workflow", "run", path, "--apply", *extra, env=env)

    def launches(self):
        text = self.log.read_text() if self.log.exists() else ""
        return ["LAUNCH " + x for x in text.split("LAUNCH ")[1:]]

    # ---- #24: verification, review by risk and selective re-execution through `workflow run`
    def git_repo(self, name="vrepo", files=None):
        d = self.tmp / name
        d.mkdir()
        for rel, text in (files or {}).items():
            (d / rel).write_text(text)
        for argv in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"],
                     ["add", "-A"], ["commit", "-q", "--allow-empty", "-m", "x"]):
            subprocess.run(["git", "-C", str(d), *argv], check=True)
        return d, self.head(d)

    def head(self, d):
        return subprocess.run(["git", "-C", str(d), "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True).stdout.strip()

    PASS, FAIL = "pass.py", "fail.py"
    FILES = {"pass.py": "pass\n", "fail.py": "raise SystemExit(17)\n"}

    def test_run_fails_a_task_whose_validation_fails_and_blocks_its_dependents(self):
        d, head = self.git_repo(files=self.FILES)
        path = self.write(wf_data(wf_task("a", provider="codex", validation=[["python3", "fail.py"]]),
                                  wf_task("b", ["a"], provider="codex")))
        code, out = self.run_apply(path, "done\n", None, "--worktree", f"path:{d}")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("exit 17", out)
        self.assertIn("a: failed", out)
        self.assertIn("blocked (a dependency failed, never started): b", out)

    def test_run_passes_validation_and_a_matching_commit_and_fails_a_wrong_one(self):
        d, head = self.git_repo(files=self.FILES)
        t = lambda: wf_task("a", provider="codex", files=["x.py"], validation=[["python3", "pass.py"]])
        code, out = self.run_apply(self.write(wf_data(t())), f"done {head[:10]}\n", None,
                                   "--worktree", f"path:{d}")
        self.assertEqual(code, 0, out)
        self.assertIn("check python3 pass.py: exit 0", out)
        code, out = self.run_apply(self.write(wf_data(t())), "done 1234567\n", None,
                                   "--worktree", f"path:{d}")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("not the branch head", out)
        code, out = self.run_apply(self.write(wf_data(t())), "done\n", None,
                                   "--worktree", f"path:{d}")  # files owned: a commit is required
        self.assertIn("no commit reported", out)

    def test_a_dirty_checkout_cannot_certify_a_commit(self):
        d, head = self.git_repo(files=self.FILES)
        (d / "fail.py").write_text("pass\n")  # local edit makes the committed failure pass
        path = self.write(wf_data(wf_task("a", provider="codex", validation=[["python3", "fail.py"]])))
        code, out = self.run_apply(path, f"done {head[:10]}\n", None, "--worktree", f"path:{d}")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("uncommitted changes", out)
        self.assertNotIn("check python3", out)

    def test_inline_interpreter_code_in_validation_is_refused_by_the_schema(self):
        for argv in (["python3", "-c", "pass"], ["python3", "-Ic", "pass"], ["node", "-e", "1"]):
            self.assertTrue(wf.wfgraph.validate(wf_data(wf_task("a", validation=[argv]))), argv)
        self.assertEqual(wf.wfgraph.validate(wf_data(wf_task("a", validation=[["python3", "t.py"]]))), [])

    def test_high_risk_task_needs_recorded_independent_review_evidence(self):
        path = self.write(wf_data(wf_task("a", provider="codex", risk="high"),
                                  wf_task("b", ["a"], provider="codex")))
        code, out = self.run_apply(path, "done\nrejected\n")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("a is high risk", out)
        self.assertIn("--worktree", out)
        self.assertIn("a: failed", out)
        d, head = self.git_repo("rrepo", self.FILES)
        code, out = self.run_apply(path, f"done\napproved\napproved codex {head[:9]}\n"
                                         f"approved claude {head[:9]}\ndone\n", None,
                                   "--worktree", f"path:{d}")
        self.assertEqual(code, 0, out)  # a bare 'approved' and the task's own agent are refused
        self.assertIn("other than codex", out)
        low = self.write(wf_data(wf_task("a", provider="codex", risk="low")))
        code, out = self.run_apply(low, "done\n")
        self.assertNotIn("high risk", out)

    def test_review_must_name_the_branch_head(self):
        d, head = self.git_repo(files=self.FILES)
        path = self.write(wf_data(wf_task("a", provider="codex", risk="high", files=["x"])))
        code, out = self.run_apply(path, f"done {head[:9]}\napproved claude 1234567\n"
                                         f"approved claude {head[:9]}\n", None, "--worktree", f"path:{d}")
        self.assertEqual(code, 0, out)
        self.assertIn("must be the branch head", out)

    def test_an_auditor_needs_a_findings_file_and_blocking_findings_fail_it(self):
        finding = {"file": "a.py", "line": 3, "severity": "P1", "evidence": "trace",
                   "failure_scenario": "crashes on empty input"}
        mk = lambda name, doc, verdicts=None: self.git_repo(name, {
            "f.json": json.dumps(doc), **({"v.json": json.dumps(verdicts)} if verdicts else {})})
        t = lambda outs: self.write(wf_data(wf_task("a", provider="codex", role="auditor", outputs=outs),
                                            wf_task("b", ["a"], provider="codex")))
        d, h = mk("r1", {"nothing": []})
        code, out = self.run_apply(t(["f.json"]), f"done {h[:9]}\n", None, "--worktree", f"path:{d}")
        self.assertIn("audit report unusable", out)
        self.assertEqual(code, wf.CHANGES, out)
        d, h = mk("r2", {"findings": [finding]})
        code, out = self.run_apply(t(["f.json"]), f"done {h[:9]}\n", None, "--worktree", f"path:{d}")
        self.assertIn("P1 finding", out)
        self.assertEqual(code, wf.CHANGES, out)
        fid = wf.wfgraph.verify.merge_findings({"auditor": [finding]})[0]["id"]
        d, h = mk("r3", {"findings": [finding]}, {fid: {"claude": "refuted"}})
        code, out = self.run_apply(t(["f.json", "v.json"]), f"done {h[:9]}\ndone\n", None,
                                   "--worktree", f"path:{d}")
        self.assertEqual(code, 0, out)
        d, h = mk("r4", {"findings": []})
        code, out = self.run_apply(t(["f.json"]), f"done {h[:9]}\ndone\n", None, "--worktree", f"path:{d}")
        self.assertEqual(code, 0, out)

    def commit_file(self, d, name, text):
        (d / name).write_text(text)
        subprocess.run(["git", "-C", str(d), "add", "."], check=True)
        subprocess.run(["git", "-C", str(d), "commit", "-qm", name], check=True)

    def test_auditor_reports_merge_across_tasks_and_a_reporter_cannot_verify(self):
        finding = {"file": "a.py", "line": 3, "severity": "P1", "evidence": "t", "failure_scenario": "s"}
        d, h = self.git_repo("m1", {"f1.json": json.dumps({"findings": [finding]}),
                                    "f2.json": json.dumps({"findings": [finding]})})
        fid = wf.wfgraph.verify.merge_findings({"x": [finding]})[0]["id"]
        (d / "v.json").write_text(json.dumps({fid: {"a1": "refuted"}}))
        t2 = {"id": "a2", "role": "auditor", "outputs": ["f2.json", "v.json"]}
        t1 = {"id": "a1", "role": "auditor", "outputs": ["f1.json"]}
        self.assertEqual(wf._audit_problems(t2, d, None), [])  # a1 is only a verifier here
        self.assertTrue(wf._audit_problems(t2, d, {"a1": (t1, d)}))  # a1 also reported it

    def test_contradictory_peer_verdicts_stay_unverified(self):
        finding = {"file": "a.py", "line": 3, "severity": "P1", "evidence": "t", "failure_scenario": "s"}
        fid = wf.wfgraph.verify.merge_findings({"x": [finding]})[0]["id"]
        d, _ = self.git_repo("cv", {"f1.json": json.dumps({"findings": [finding]}),
                                    "v1.json": json.dumps({fid: {"c": "refuted"}}),
                                    "f2.json": json.dumps({"findings": []}),
                                    "v2.json": json.dumps({fid: {"c": "confirmed"}})})
        t1 = {"id": "a1", "role": "auditor", "outputs": ["f1.json", "v1.json"]}
        t2 = {"id": "a2", "role": "auditor", "outputs": ["f2.json", "v2.json"]}
        self.assertTrue(wf._audit_problems(t2, d, {"a1": (t1, d)}))
        self.assertTrue(wf._audit_problems(t1, d, {"a2": (t2, d)}))

    def test_mock_refuses_changed_and_validation_cannot_read_stdin(self):
        path = self.write(wf_data(wf_task("a", provider="codex")))
        code, out = self.cli("workflow", "run", path, "--mock", "--changed", "a")
        self.assertEqual(code, wf.REFUSED, out)
        d, _ = self.git_repo("sin", {"rd.py": "import sys\nsys.exit(0 if sys.stdin.read() == '' else 3)\n"})
        with mock.patch.object(sys, "stdin", io.StringIO("queued\n")):
            r = wf.wfgraph.verify.run_command(["python3", "rd.py"], cwd=d)
        self.assertEqual(r["exit_code"], 0)

    def test_the_review_hint_carries_a_graph_tasks_assignment(self):
        task = {"objective": "write notes", "acceptance": ["it builds"]}
        with mock.patch.object(sys, "stdin", io.StringIO("")), contextlib.redirect_stdout(io.StringIO()) as o:
            self.assertIsNone(wf._ask_review("api", "path:/x", "codex", "abc", task))
        self.assertIn("--scope", o.getvalue())
        self.assertNotIn("--worktree", o.getvalue())
        self.assertIn("write notes", o.getvalue())

    def test_the_evidence_log_keeps_every_run_and_a_review_eof(self):
        d, h = self.git_repo("ev", {"fail.py": "import sys\nsys.exit(17)\n", "pass.py": ""})
        def graph(script):
            return self.write(wf_data(wf_task("a", provider="codex", risk="high", validation=[["python3", script]])))
        with mock.patch.object(wf, "_ask_review", return_value=None):  # input ends at the review
            self.run_apply(graph("pass.py"), f"done {h[:9]}\n", None, "--worktree", f"path:{d}")
        logs = list(self.tmp.rglob("verified/*.json"))
        self.assertTrue(logs)
        self.assertEqual(len(json.loads(logs[0].read_text())["a"]), 1)
        self.run_apply(graph("fail.py"), "done\n", None, "--worktree", f"path:{d}")
        self.assertEqual(len(json.loads(logs[0].read_text())["a"]), 2)

    def test_the_review_guard_covers_a_task_with_no_files(self):
        d, head = self.git_repo(files=self.FILES)

        def approve(tid, selector, agent, head0, *_):
            self.commit_file(d, "late.txt", "l\n")
            return {"reviewer": "claude", "commit": head0}
        path = self.write(wf_data(wf_task("a", provider="codex", risk="high")))
        with mock.patch.object(wf, "_ask_review", side_effect=approve):
            code, out = self.run_apply(path, "done\n", None, "--worktree", f"path:{d}")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("moved during the review", out)

    def test_a_review_needs_a_readable_branch_head(self):
        d, head = self.git_repo(files=self.FILES)
        path = self.write(wf_data(wf_task("a", provider="codex", risk="high"),
                                  wf_task("b", ["a"], provider="codex")))
        with mock.patch.object(wf, "_head_of", return_value=None):
            code, out = self.run_apply(path, "done\napproved claude\n", None, "--worktree", f"path:{d}")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("cannot read the branch head", out)
        self.assertNotIn("b: done", out)

    def test_a_peer_auditors_verifier_results_still_count(self):
        finding = {"file": "a.py", "line": 3, "severity": "P1", "evidence": "t", "failure_scenario": "s"}
        d, h = self.git_repo("m2", {"f1.json": json.dumps({"findings": [finding]}),
                                    "f2.json": json.dumps({"findings": []})})
        fid = wf.wfgraph.verify.merge_findings({"x": [finding]})[0]["id"]
        (d / "v1.json").write_text(json.dumps({fid: {"claude": "refuted"}}))
        t1 = {"id": "a1", "role": "auditor", "outputs": ["f1.json", "v1.json"]}
        t2 = {"id": "a2", "role": "auditor", "outputs": ["f2.json"]}
        self.assertEqual(wf._audit_problems(t2, d, {"a1": (t1, d)}), [])

    def test_failed_checks_are_recorded_and_a_bad_verdict_fails_the_task(self):
        d, head = self.git_repo("f1", self.FILES)
        path = self.write(wf_data(wf_task("a", provider="codex", validation=[["python3", "fail.py"]])))
        self.run_apply(path, "done\n", None, "--worktree", f"path:{d}")
        rec = next((self.tmp / "state" / "verified").glob("*.json"))
        a = json.loads(rec.read_text())["a"][-1]
        self.assertEqual((a["ok"], a["checks"][0]["exit_code"]), (False, 17))
        d, h = self.git_repo("f2", {"f.json": json.dumps({"findings": [{
            "file": "a.py", "line": 1, "severity": "P1", "evidence": "e", "failure_scenario": "s"}]}),
            "v.json": '{"x": {"claude": "maybe"}}'})
        fid = wf.wfgraph.verify.merge_findings({"auditor": json.loads((d / "f.json").read_text())["findings"]})[0]["id"]
        (d / "v.json").write_text(json.dumps({fid: {"claude": "maybe"}}))
        subprocess.run(["git", "-C", str(d), "commit", "-qam", "v"], check=True)
        path = self.write(wf_data(wf_task("a", provider="codex", role="auditor",
                                          outputs=["f.json", "v.json"])))
        code, out = self.run_apply(path, f"done {self.head(d)[:9]}\n", None, "--worktree", f"path:{d}")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("invalid verdict", out)

    def test_a_git_status_error_is_not_a_clean_checkout(self):
        d, head = self.git_repo("g1", self.FILES)
        real = wf._run_git

        def fake_git(cwd, argv, env):  # the status of a task checkout goes through _own_git
            if "status" in argv:
                return subprocess.CompletedProcess(argv, 128, b"", b"fatal")
            return real(cwd, argv, env)
        path = self.write(wf_data(wf_task("a", provider="codex", validation=[["python3", "pass.py"]])))
        with mock.patch.object(wf, "_run_git", side_effect=fake_git):
            code, out = self.run_apply(path, "done\n", None, "--worktree", f"path:{d}")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("git status", out)
        self.assertNotIn("check python3", out)

    def test_changed_reruns_only_the_dependents_of_the_changed_task(self):
        path = self.write(wf_data(
            wf_task("a", provider="codex", status="done"),
            wf_task("b", ["a"], provider="codex", status="done"),
            wf_task("x", provider="codex", status="done")))
        code, out = self.run_apply(path, "done\n", None, "--changed", "a")
        self.assertEqual(code, 0, out)
        self.assertIn("re-running dependents of a: b", out)
        self.assertEqual(len(self.launches()), 1)
        self.assertIn("Workflow task b", self.launches()[0])
        code, out = self.run_apply(path, "", None, "--changed", "zz")
        self.assertEqual(code, wf.REFUSED, out)
    def state_file(self):
        files = list((self.tmp / "state" / "runs").glob("*/state.json"))
        self.assertEqual(len(files), 1)
        return files[0]

    def test_applied_run_is_stored_and_status_reports_it(self):
        path = self.write(wf_data(wf_task("a", provider="codex"),
                                  wf_task("b", ["a"], provider="claude")))
        code, out = self.cli("workflow", "status", path)
        self.assertEqual(code, 1)
        self.assertIn("no run state", out)
        self.assertEqual(self.run_apply(path, "done\ndone\n")[0], 0)
        doc = json.loads(self.state_file().read_text())
        self.assertEqual(doc["version"], 1)
        self.assertEqual({t: v["status"] for t, v in doc["tasks"].items()},
                         {"a": "completed", "b": "completed"})
        self.assertEqual(stat.S_IMODE(self.state_file().stat().st_mode), 0o600)
        code, out = self.cli("workflow", "status", path)
        self.assertEqual(code, 0, out)
        self.assertIn("a: completed (attempts 1)", out)
        self.assertIn("run: 2 completed", out)
        self.assertEqual(list(self.state_file().parent.glob("*.tmp")), [])

    def test_dry_run_and_mock_write_no_state(self):
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.cli("workflow", "run", path)
        self.cli("workflow", "run", path, "--mock")
        self.assertFalse((self.tmp / "state" / "runs").exists())

    def test_second_runner_is_refused_by_the_lock(self):
        path = self.write(wf_data(wf_task("a", provider="codex")))
        R = wf.wfgraph.runstore
        store = R.RunStore(self.tmp / "state" / "runs", R.run_id(Path(path)), wf.atomic_write,
                           R.file_identity(Path(path)))
        with store.lock():
            code, out = self.cli("workflow", "run", path, "--apply")
            with self.assertRaises(R.RunStoreError):
                with store.lock():
                    pass
        self.assertEqual(code, 2)
        self.assertIn("locked by another runner", out)
        self.assertEqual(self.launches(), [])
        with store.lock():  # released on exit
            pass

    def test_failed_task_is_stored_and_status_exits_one(self):
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.assertEqual(self.run_apply(path, "failed\n")[0], 1)
        self.assertEqual(json.loads(self.state_file().read_text())["tasks"]["a"]["status"],
                         "failed")
        code, out = self.cli("workflow", "status", path)
        self.assertEqual(code, 1)
        self.assertIn("a: failed", out)

    def test_stored_running_task_blocks_a_new_run_instead_of_launching_twice(self):
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.run_apply(path, "done\n")
        doc = json.loads(self.state_file().read_text())
        doc["tasks"]["a"]["status"] = "running"  # as left by a crash mid-run
        self.state_file().write_text(json.dumps(doc))
        before = len(self.launches())
        code, out = self.cli("workflow", "run", path, "--apply")
        self.assertEqual(code, 2)
        self.assertIn("still running", out)
        self.assertEqual(len(self.launches()), before)

    def test_other_names_of_the_same_file_meet_the_same_lock(self):
        path = Path(self.write(wf_data(wf_task("a", provider="codex"))))
        R = wf.wfgraph.runstore
        aliases = [self.tmp / "hard.json"]
        os.link(path, aliases[0])
        upper = path.with_name(path.name.upper())
        if upper.exists():  # a case-insensitive filesystem
            aliases.append(upper)
        store = R.RunStore(self.tmp / "state" / "runs", R.run_id(path), wf.atomic_write,
                           R.file_identity(path))
        with store.lock():
            for alias in aliases:
                code, out = self.cli("workflow", "run", str(alias), "--apply")
                self.assertEqual(code, 2, out)
                self.assertIn("locked by another runner", out)
        self.assertEqual(self.launches(), [])

    def test_replaced_file_keeps_its_lock_and_a_vanished_one_is_refused(self):
        path = Path(self.write(wf_data(wf_task("a", provider="codex"))))
        R = wf.wfgraph.runstore
        store = R.RunStore(self.tmp / "state" / "runs", R.run_id(path), wf.atomic_write,
                           R.file_identity(path))
        with store.lock():
            new = self.tmp / "new.json"  # an editor's atomic save: same name, new inode
            new.write_text(path.read_text())
            os.replace(new, path)
            alias = path.with_name(path.name.upper())
            if alias.exists():  # case-insensitive filesystem: the other spelling
                code, out = self.cli("workflow", "run", str(alias), "--apply")
                self.assertEqual(code, 2, out)
                self.assertIn("locked by another runner", out)
        gone = Path(self.write(wf_data(wf_task("a", provider="codex"))))
        with mock.patch.object(wf.wfgraph.runstore, "file_identity", return_value=None):
            code, out = self.cli("workflow", "run", str(gone), "--apply")
        self.assertEqual(code, 2, out)
        self.assertIn("cannot identify", out)
        self.assertEqual(self.launches(), [])

    def in_tmp(self):
        subprocess.run(["git", "init", "-q", str(self.tmp)], check=True)  # the budget needs a repo
        subprocess.run(["git", "-C", str(self.tmp), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "commit", "-q", "--allow-empty", "-m", "i"], check=True, capture_output=True)
        self.env["AW_TEST_LINKED"] = "1"
        old = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, old)

    def resume(self, path, answers, *extra):
        with mock.patch.object(sys, "stdin", io.StringIO(answers)):
            return self.cli("workflow", "run", path, "--apply", "--resume", *extra)

    def test_resume_skips_completed_work_and_settles_a_running_task(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex"),
                                  wf_task("b", ["a"], provider="claude")))
        self.run_apply(path, "done\n")  # a done; input ends while b runs
        doc = json.loads(self.state_file().read_text())
        self.assertEqual(doc["tasks"]["b"]["status"], "running")
        self.assertEqual(doc["tasks"]["b"]["launch"]["state"], "launched")
        self.assertEqual(len(self.launches()), 2)
        code, out = self.resume(path, "done\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.launches()), 2)  # nothing launched again
        self.assertIn("b: done", out)
        code, out = self.resume(path, "")  # everything completed and unchanged
        self.assertEqual((code, len(self.launches())), (0, 2))

    @mock.patch.object(wf, "_verify_done", lambda *a, **k: {"ok": True, "checks": []})  # no real worktree: these test resume hashing
    def test_resume_reruns_a_task_whose_output_changed_and_its_dependents(self):
        self.in_tmp()
        self.same_checkout()
        out = self.tmp / "out.txt"
        out.write_text("one")
        path = self.write(wf_data(wf_task("a", provider="codex", outputs=["out.txt"]),
                                  wf_task("b", ["a"], provider="claude")))
        self.run_apply(path, "done\ndone\n")
        self.assertEqual(len(self.launches()), 2)
        self.assertEqual(self.resume(path, "")[0], 0)
        self.assertEqual(len(self.launches()), 2)
        out.write_text("two")
        code, text = self.resume(path, "done\ndone\n")
        self.assertEqual(code, 0, text)
        self.assertEqual(len(self.launches()), 4)

    def test_crash_between_journal_and_launch_never_launches_twice(self):
        path = self.write(wf_data(wf_task("a", provider="codex")))
        with mock.patch.object(wf, "_launch_task", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_apply(path, "")
        doc = json.loads(self.state_file().read_text())
        self.assertEqual((doc["tasks"]["a"]["status"], doc["tasks"]["a"]["launch"]["state"]),
                         ("running", "launching"))
        self.assertEqual(self.launches(), [])
        self.assertEqual(self.cli("workflow", "run", path, "--apply")[0], 2)  # needs --resume
        code, out = self.resume(path, "done\nfailed\n")  # 'done' is not accepted: unknown launch
        self.assertEqual(code, 1, out)
        self.assertIn("never recorded", out)
        self.assertIn("a: failed", out)
        self.assertEqual(self.launches(), [])  # resume reconciled; it did not launch

    def test_lost_reply_is_retried_with_the_recorded_operation_id(self):
        self.in_tmp()
        lost = '{"ok": false, "error": {"message": "reply lost", "operationId": "op-7"}}'
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_OK}\n'
                          f'printf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          'case "$*" in *--retry-launch*) ;; *) printf \'%s\' \''
                          + lost + f"' ; exit 3;; esac\n/bin/cat \"{self.reply}\"")
        path = self.write(wf_data(wf_task("a", provider="codex")))
        code, out = self.run_apply(path, "")  # unknown launch, input ends
        self.assertIn("launch result unknown", out)
        doc = json.loads(self.state_file().read_text())
        launch = doc["tasks"]["a"]["launch"]
        self.assertEqual((doc["tasks"]["a"]["status"], launch["state"], launch["operation_id"]),
                         ("running", "unknown", "op-7"))
        code, out = self.resume(path, "done\n")
        self.assertEqual(code, 0, out)
        runs = self.launches()
        self.assertEqual(len(runs), 2)
        self.assertNotIn("--retry-launch", runs[0])
        self.assertIn("--retry-launch op-7", runs[1])
        self.assertIn("a: done", out)

    def test_recovered_task_with_retries_left_relaunches(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex", retry={"max_attempts": 2})))
        self.run_apply(path, "")  # launched; input ends while a runs
        code, out = self.resume(path, "failed\ndone\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.launches()), 2)
        self.assertIn("a: done", out)

    def test_a_new_attempt_never_inherits_the_previous_launch_record(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex", retry={"max_attempts": 2})))
        self.run_apply(path, "")
        real = wf._budget_check
        calls = []

        def crash_on_retry(*a, **k):
            calls.append(1)
            if k.get("retry"):
                raise KeyboardInterrupt
            return real(*a, **k)
        with mock.patch.object(wf, "_budget_check", side_effect=crash_on_retry):
            with self.assertRaises(KeyboardInterrupt):
                self.resume(path, "failed\n")
        entry = json.loads(self.state_file().read_text())["tasks"]["a"]
        self.assertEqual((entry["status"], entry["attempts"]), ("running", 2))
        self.assertNotIn("launch", entry)

    def test_task_finished_after_resume_is_stamped_with_its_launch_inputs(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.run_apply(path, "")
        Path(path).write_text(json.dumps(wf_data(wf_task("a", provider="codex",
                                                         objective="a new prompt"))))
        code, out = self.resume(path, "done\ndone\n")  # the edit was never seen: it runs again
        self.assertEqual(code, 0, out)
        self.assertIn("will run again", out)
        self.assertEqual(len(self.launches()), 2)
        self.assertEqual(self.resume(path, "")[0], 0)
        self.assertEqual(len(self.launches()), 2)

    def test_resume_reruns_a_task_whose_declared_doc_changed(self):
        self.in_tmp()
        self.same_checkout()
        (self.tmp / "spec.md").write_text("one")
        path = self.write(wf_data(wf_task("a", provider="codex", docs=["spec.md"])))
        self.run_apply(path, "done\n")
        self.assertEqual(self.resume(path, "")[0], 0)
        self.assertEqual(len(self.launches()), 1)
        (self.tmp / "spec.md").write_text("two")
        self.assertEqual(self.resume(path, "done\n")[0], 0)
        self.assertEqual(len(self.launches()), 2)

    def test_unknown_launch_hold_survives_a_later_resume(self):
        self.in_tmp()
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_OK}\nprintf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          "printf 'connection reset'; exit 3")
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        extra = ("--concurrency", "1", "--worktree", "name:w")
        self.run_apply(path, "", None, *extra)
        self.assertEqual(len(self.launches()), 1, "first run")
        self.resume(path, "failed\n", *extra)
        self.assertEqual(len(self.launches()), 1, "first resume")
        self.resume(path, "", *extra)  # a is failed, but may still be editing the checkout
        self.assertEqual(len(self.launches()), 1)

    def test_replayed_launch_frees_its_slot_for_dependents(self):
        self.in_tmp()
        lost = '{"ok": false, "error": {"message": "reply lost", "operationId": "op-7"}}'
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_OK}\n'
                          f'printf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          'case "$*" in *--retry-launch*|*"task b"*) ;; *) printf \'%s\' \''
                          + lost + f"' ; exit 3;; esac\n/bin/cat \"{self.reply}\"")
        path = self.write(wf_data(wf_task("a", provider="codex"),
                                  wf_task("b", ["a"], provider="codex")))
        self.run_apply(path, "", None, "--concurrency", "1")
        code, out = self.resume(path, "done\ndone\n", "--concurrency", "1")
        self.assertEqual(code, 0, out)
        self.assertIn("b: done", out)

    def test_task_completed_live_keeps_its_launch_inputs(self):
        self.in_tmp()
        self.same_checkout()
        (self.tmp / "spec.md").write_text("one")
        path = self.write(wf_data(wf_task("a", provider="codex", docs=["spec.md"])))

        def edit_then_done(*a, **k):
            (self.tmp / "spec.md").write_text("two")  # edited while the agent ran
            return True
        with mock.patch.object(wf, "_ask_completion", side_effect=edit_then_done):
            self.run_apply(path, "")
        self.assertEqual(self.resume(path, "done\n")[0], 0)
        self.assertEqual(len(self.launches()), 2)

    def test_resume_hashes_declared_files_in_the_tasks_own_checkout(self):
        self.in_tmp()
        wt = self.tmp / "wt"
        subprocess.run(["git", "init", "-q", str(wt)], check=True)
        (wt / "spec.md").write_text("one")
        show = f'[ "$2" = show ] && {{ printf \'{{"result": {{"worktree": {{"path": "%s"}}}}}}\' "{wt}"; exit 0; }}'
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{show}\nprintf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          f'/bin/cat "{self.reply}"')
        path = self.write(wf_data(wf_task("a", provider="codex", docs=["spec.md"])))
        self.run_apply(path, "done\n", None, "--worktree", "name:w")
        self.assertEqual(self.resume(path, "", "--worktree", "name:w")[0], 0)
        self.assertEqual(len(self.launches()), 1)
        (wt / "spec.md").write_text("two")  # changed only in the task's checkout
        self.assertEqual(self.resume(path, "done\n", "--worktree", "name:w")[0], 0)
        self.assertEqual(len(self.launches()), 2)

    def test_recovered_retry_is_checked_for_a_shared_worktree(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex", retry={"max_attempts": 2}),
                                  wf_task("b", provider="codex")))
        self.run_apply(path, "", None, "--concurrency", "1", "--worktree", "name:w")
        code, out = self.resume(path, "failed\n", "--concurrency", "2", "--worktree", "name:w")
        self.assertEqual(code, 2, out)
        self.assertIn("own worktree", out)

    @mock.patch.object(wf, "_verify_done", lambda *a, **k: {"ok": True, "checks": []})  # no real worktree: these test resume hashing
    def test_recovered_task_is_hashed_where_it_was_launched(self):
        self.in_tmp()
        a, b = self.tmp / "wa", self.tmp / "wb"
        for d in (a, b):
            subprocess.run(["git", "init", "-q", str(d)], check=True)
        (a / "out.txt").write_text("x")
        show = ('[ "$2" = show ] && { case "$*" in *name:wa*) d="%s";; *) d="%s";; esac; '
                'printf \'{"result": {"worktree": {"path": "%%s"}}}\' "$d"; exit 0; }') % (a, b)
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{show}\nprintf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          f'/bin/cat "{self.reply}"')
        path = self.write(wf_data(wf_task("a", provider="codex", outputs=["out.txt"])))
        self.run_apply(path, "", None, "--worktree", "name:wa")
        self.assertEqual(self.resume(path, "done\n", "--worktree", "name:wb")[0], 0)
        doc = json.loads(self.state_file().read_text())
        self.assertIsNotNone(doc["tasks"]["a"]["outputs"]["out.txt"])  # read in wa, not wb

    @mock.patch.object(wf, "_verify_done", lambda *a, **k: {"ok": True, "checks": []})  # no real commits
    def test_resume_with_another_worktree_names_the_producer_checkout(self):
        self.in_tmp()
        a, b = self.tmp / "wa", self.tmp / "wb"
        for d in (a, b):
            subprocess.run(["git", "init", "-q", str(d)], check=True)
        (a / "out.txt").write_text("x")
        show = ('[ "$2" = show ] && { case "$*" in */wa|*name:wa*) d="%s";; *) d="%s";; esac; '
                'printf \'{"result": {"worktree": {"path": "%%s"}}}\' "$d"; exit 0; }') % (a, b)
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{show}\nprintf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          f'/bin/cat "{self.reply}"')
        path = self.write(wf_data(wf_task("a", provider="codex", outputs=["out.txt"]),
                                  wf_task("b", ["a"], provider="codex")))
        self.run_apply(path, "", None, "--worktree", "name:wa")
        code, out = self.resume(path, "done\ndone\n", "--worktree", "name:wb")
        self.assertEqual(code, 0, out)
        launch_b = [l for l in self.log.read_text().split("LAUNCH ") if "Workflow task b" in l]
        self.assertEqual(len(launch_b), 1)
        self.assertIn(f"--worktree path:{b.resolve()} ", launch_b[0])  # pinned by the preflight
        self.assertIn(f"a (out.txt; in path:{a.resolve()})", launch_b[0])

    def two_checkouts(self):
        a, b = self.tmp / "wa", self.tmp / "wb"
        for d in (a, b):
            subprocess.run(["git", "init", "-q", str(d)], check=True)
        show = ('[ "$2" = show ] && { case "$*" in *name:wa*) d="%s";; *) d="%s";; esac; '
                'printf \'{"result": {"worktree": {"path": "%%s"}}}\' "$d"; exit 0; }') % (a, b)
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{show}\nprintf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          f'/bin/cat "{self.reply}"')
        return a, b

    def edit_state(self, tid, **fields):
        f = self.state_file()
        doc = json.loads(f.read_text())
        doc["tasks"][tid].update(fields)
        f.write_text(json.dumps(doc))

    @mock.patch.object(wf, "_verify_done", lambda *a, **k: {"ok": True, "checks": []})  # no real worktree: these test resume hashing
    def test_retry_in_another_checkout_is_hashed_there(self):
        self.in_tmp()
        a, b = self.two_checkouts()
        (b / "out.txt").write_text("x")
        path = self.write(wf_data(wf_task("a", provider="codex", outputs=["out.txt"],
                                          retry={"max_attempts": 2})))
        self.run_apply(path, "", None, "--worktree", "name:wa")
        self.assertEqual(self.resume(path, "failed\ndone\n", "--worktree", "name:wb")[0], 0)
        self.assertEqual(self.resume(path, "", "--worktree", "name:wb")[0], 0)
        self.assertEqual(len(self.launches()), 2)

    def test_a_rerun_producer_invalidates_its_consumer(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("p", provider="codex"),
                                  wf_task("c", ["p"], provider="codex")))
        self.run_apply(path, "")  # p running
        Path(path).write_text(json.dumps(wf_data(wf_task("p", provider="codex", objective="new"),
                                                 wf_task("c", ["p"], provider="codex"))))
        self.resume(path, "done\ndone\ndone\n")  # p settles, runs again, then c runs
        self.assertEqual(len(self.launches()), 3)
        self.assertEqual(self.resume(path, "")[0], 0)
        self.assertEqual(len(self.launches()), 3)

    def test_resume_refuses_a_running_task_removed_from_the_graph(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        self.run_apply(path, "", None, "--concurrency", "1", "--worktree", "name:w")
        Path(path).write_text(json.dumps(wf_data(wf_task("b", provider="codex"))))
        code, out = self.resume(path, "", "--concurrency", "1", "--worktree", "name:w")
        self.assertEqual(code, 2, out)
        self.assertIn("no longer in the workflow", out)
        self.assertEqual(len(self.launches()), 1)

    def test_task_marked_done_in_the_graph_stays_skipped_on_resume(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex", status="done"),
                                  wf_task("b", ["a"], provider="codex")))
        self.run_apply(path, "done\n")
        self.assertEqual(self.resume(path, "")[0], 0)
        self.assertEqual(len(self.launches()), 1)

    def test_recovered_task_out_of_attempts_does_not_block_the_shared_worktree_check(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        self.run_apply(path, "", None, "--concurrency", "1", "--worktree", "name:w")
        code, out = self.resume(path, "failed\ndone\n", "--concurrency", "2",
                                "--worktree", "name:w")
        self.assertNotEqual(code, 2, out)
        self.assertIn("b: done", out)

    def test_pending_retry_keeps_the_attempts_it_used(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex", retry={"max_attempts": 2})))
        self.run_apply(path, "")
        self.edit_state("a", status="pending", attempts=1, launch={})  # crashed after a failure
        self.resume(path, "failed\nfailed\nfailed\n")
        self.assertEqual(len(self.launches()), 2)  # one more attempt, not two

    def test_a_journaled_refusal_is_settled_without_a_hold(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        self.run_apply(path, "", None, "--concurrency", "1", "--worktree", "name:w")
        self.edit_state("a", status="running", launch={"state": "refused", "selector": "name:w"})
        code, out = self.resume(path, "done\n", "--concurrency", "1", "--worktree", "name:w")
        self.assertIn("a: failed", out)
        self.assertIn("b: done", out)

    def test_replayed_then_failed_retry_is_in_the_shared_worktree_check(self):
        self.in_tmp()
        lost = '{"ok": false, "error": {"message": "reply lost", "operationId": "op-7"}}'
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_OK}\nprintf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          'case "$*" in *--retry-launch*) ;; *) printf \'%s\' \''
                          + lost + f"' ; exit 3;; esac\n/bin/cat \"{self.reply}\"")
        path = self.write(wf_data(wf_task("a", provider="codex", retry={"max_attempts": 2}),
                                  wf_task("b", provider="codex")))
        self.run_apply(path, "", None, "--concurrency", "1", "--worktree", "name:w")
        code, out = self.resume(path, "failed\n", "--concurrency", "2", "--worktree", "name:w")
        self.assertEqual(code, 2, out)

    def test_resume_settles_running_tasks_even_when_the_budget_cannot_fit_the_rest(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex", retry={"max_attempts": 2}),
                                  wf_task("b", ["a"], provider="codex")))
        (self.tmp / "docs" / "agent").mkdir(parents=True)
        (self.tmp / "docs" / "agent" / "budget.json").write_text(json.dumps({"profiles": {
            n: {"max_launches": 2} for n in ("eco", "balanced", "deep")}}))
        self.run_apply(path, "failed\n")  # a's retry is its second launch: the budget is spent
        code, out = self.resume(path, "done\n")
        self.assertIn("a: done", out)  # the answer was read, not refused up front

    def test_pending_task_with_no_attempts_left_is_failed(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex", retry={"max_attempts": 2})))
        self.run_apply(path, "")
        self.edit_state("a", status="pending", attempts=1, launch={})
        Path(path).write_text(json.dumps(wf_data(wf_task("a", provider="codex"))))  # now 1 attempt
        code, out = self.resume(path, "")
        self.assertEqual(len(self.launches()), 1, out)

    def test_task_removed_from_the_graph_leaves_the_run_state(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        self.run_apply(path, "done\nfailed\n")
        Path(path).write_text(json.dumps(wf_data(wf_task("a", provider="codex"))))
        self.assertEqual(self.resume(path, "")[0], 0)
        self.assertEqual(self.cli("workflow", "status", path)[0], 0)

    def test_removed_then_readded_unknown_launch_is_never_launched_twice(self):
        self.in_tmp()
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_OK}\nprintf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          f'case "$*" in *"task b"*) /bin/cat "{self.reply}"; exit 0;; esac\n'
                          "printf 'connection reset'; exit 3")
        both = wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex"))
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.run_apply(path, "")  # a: unknown launch
        self.resume(path, "failed\n")
        Path(path).write_text(json.dumps(wf_data(wf_task("b", provider="codex"))))
        self.resume(path, "done\n")
        Path(path).write_text(json.dumps(both))
        self.resume(path, "")
        self.assertEqual(sum("task a" in x for x in self.launches()), 1)

    def test_replay_unavailable_from_another_directory_is_not_a_retry_risk(self):
        self.in_tmp()
        lost = '{"ok": false, "error": {"message": "reply lost", "operationId": "op-7"}}'
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_OK}\nprintf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          'case "$*" in *--retry-launch*) ;; *) printf \'%s\' \''
                          + lost + f"' ; exit 3;; esac\n/bin/cat \"{self.reply}\"")
        path = self.write(wf_data(wf_task("a", provider="codex", retry={"max_attempts": 2}),
                                  wf_task("b", provider="codex")))
        self.run_apply(path, "", None, "--concurrency", "1", "--worktree", "name:w")
        other = self.tmp / "elsewhere"
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        os.chdir(other)  # in_tmp restores the original directory afterwards
        code, out = self.resume(path, "failed\ndone\n", "--concurrency", "2",
                                "--worktree", "name:w")
        self.assertNotEqual(code, 2, out)

    def test_edited_running_task_answered_done_does_not_share_a_worktree_with_a_sibling(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.run_apply(path, "", None, "--concurrency", "1", "--worktree", "name:w")
        Path(path).write_text(json.dumps(wf_data(
            wf_task("a", provider="codex", objective="edited"), wf_task("b", provider="codex"))))
        code, out = self.resume(path, "done\ndone\ndone\n", "--concurrency", "2",
                                "--worktree", "name:w")
        self.assertEqual(code, 2, out)  # a may run again beside b: refused before settling
        self.assertEqual(len(self.launches()), 1)

    def test_edited_running_task_that_cannot_be_routed_is_settled_not_crashed(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.run_apply(path, "")
        Path(path).write_text(json.dumps(wf_data(
            wf_task("a", provider="codex", objective="edited", model="two words"))))
        code, out = self.resume(path, "done\ndone\n")
        self.assertNotIn("Traceback", out)
        self.assertNotIn("KeyError", out)
        self.assertEqual(json.loads(self.state_file().read_text())["tasks"]["a"]["status"],
                         "completed")

    def test_status_agrees_with_resume_after_a_failed_unknown_task_leaves_the_graph(self):
        self.in_tmp()
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_OK}\nprintf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          f'case "$*" in *"task b"*) /bin/cat "{self.reply}"; exit 0;; esac\n'
                          "printf 'connection reset'; exit 3")
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        self.run_apply(path, "")
        self.resume(path, "failed\ndone\n")
        Path(path).write_text(json.dumps(wf_data(wf_task("b", provider="codex"))))
        self.assertEqual(self.resume(path, "")[0], 0)
        self.assertEqual(self.cli("workflow", "status", path)[0], 0)

    def test_doc_edited_after_the_preflight_does_not_rerun_beside_a_sibling(self):
        self.in_tmp()
        self.same_checkout()
        (self.tmp / "spec.md").write_text("one")
        path = self.write(wf_data(wf_task("a", provider="codex", docs=["spec.md"])))
        self.run_apply(path, "", None, "--concurrency", "1", "--worktree", "name:w")
        Path(path).write_text(json.dumps(wf_data(
            wf_task("a", provider="codex", docs=["spec.md"]), wf_task("b", provider="codex"))))
        # the doc changes after the shared-worktree preflight, before a is settled
        self.fake("orca", f'if [ "$2" = installed ]; then echo two > "{self.tmp}/spec.md"; '
                          f'/bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_SAME}\nprintf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          f'/bin/cat "{self.reply}"')
        code, out = self.resume(path, "done\ndone\ndone\n", "--concurrency", "2",
                                "--worktree", "name:w")
        self.assertEqual(sum("task a" in x for x in self.launches()), 1, out)
        self.assertIn("next resume", out)

    def test_edited_task_with_a_refused_launch_does_not_block_a_resume(self):
        self.in_tmp()
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_OK}\nprintf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          f'/bin/cat "{self.reply}"')
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.run_apply(path, "", None, "--concurrency", "1", "--worktree", "name:w")
        f = self.state_file()
        doc = json.loads(f.read_text())
        doc["tasks"]["a"]["launch"]["state"] = "refused"
        f.write_text(json.dumps(doc))
        Path(path).write_text(json.dumps(wf_data(
            wf_task("a", provider="codex", objective="edited"), wf_task("b", provider="codex"))))
        code, out = self.resume(path, "done\ndone\n", "--concurrency", "2", "--worktree", "name:w")
        self.assertNotEqual(code, 2, out)

    def test_status_labels_a_removed_task(self):
        self.in_tmp()
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_OK}\nprintf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          f'case "$*" in *"task b"*) /bin/cat "{self.reply}"; exit 0;; esac\n'
                          "printf 'connection reset'; exit 3")
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        self.run_apply(path, "")
        self.resume(path, "failed\ndone\n")
        Path(path).write_text(json.dumps(wf_data(wf_task("b", provider="codex"))))
        self.resume(path, "")
        out = self.cli("workflow", "status", path)[1]
        self.assertIn("removed from the workflow", out)

    def test_unroutable_edited_producer_answered_done_is_flagged(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.run_apply(path, "")
        Path(path).write_text(json.dumps(wf_data(
            wf_task("a", provider="codex", objective="edited", model="two words"))))
        code, out = self.resume(path, "done\n")
        self.assertIn("cannot be routed", out)

    def test_f1_replayed_edited_producer_holds_its_consumer(self):
        self.in_tmp()
        data = lambda obj: wf_data(wf_task("a", provider="codex", objective=obj),
                                   wf_task("b", ["a"], provider="codex"))
        path = self.write(data("do a"))
        self.run_apply(path, "")  # a launched, input ends
        f = self.state_file()
        doc = json.loads(f.read_text())
        doc["tasks"]["a"]["launch"].update(state="unknown", operation_id="op-1")
        f.write_text(json.dumps(doc))
        Path(path).write_text(json.dumps(data("edited")))
        code, out = self.resume(path, "done\ndone\n")
        self.assertFalse(any("do b" in x or "Task b" in x for x in self.launches()), out)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.cli("workflow", "status", path)[0], 1)
        code, out = self.resume(path, "done\ndone\n")  # next resume: a again, then b
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.launches()), 4, out)

    def test_f2_late_doc_edit_holds_the_consumer(self):
        self.in_tmp()
        self.same_checkout()
        (self.tmp / "spec.md").write_text("one")
        data = wf_data(wf_task("a", provider="codex", docs=["spec.md"]),
                       wf_task("b", ["a"], provider="codex"))
        path = self.write(data)
        self.run_apply(path, "")
        self.fake("orca", f'if [ "$2" = installed ]; then echo two > "{self.tmp}/spec.md"; '
                          f'/bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_SAME}\nprintf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          f'/bin/cat "{self.reply}"')
        code, out = self.resume(path, "done\ndone\n")
        self.assertEqual(len(self.launches()), 1, out)
        self.assertEqual(code, 1, out)
        self.assertEqual(self.cli("workflow", "status", path)[0], 1)

    def test_f2_unroutable_producer_holds_the_consumer(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex"),
                                  wf_task("b", ["a"], provider="codex")))
        self.run_apply(path, "")
        Path(path).write_text(json.dumps(wf_data(
            wf_task("a", provider="codex", objective="edited", model="two words"),
            wf_task("b", ["a"], provider="codex"))))
        code, out = self.resume(path, "done\ndone\n")
        self.assertEqual(len(self.launches()), 1, out)
        self.assertEqual(code, 1, out)

    def test_f3_held_alias_does_not_crash_an_independent_start(self):
        self.in_tmp()
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_OK}\nprintf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          f'case "$*" in *UNSURE*) printf "connection reset"; exit 3;; esac\n'
                          f'/bin/cat "{self.reply}"')
        path = self.write(wf_data(wf_task("issue-21", provider="codex", objective="UNSURE")))
        self.run_apply(path, "", None, "--concurrency", "1")
        Path(path).write_text(json.dumps(wf_data(
            wf_task("issue-21", provider="codex", objective="UNSURE"),
            wf_task("21", provider="codex"), wf_task("z", provider="codex"))))
        code, out = self.resume(path, "failed\ndone\n", "--concurrency", "2")
        self.assertNotIn("Traceback", out)
        self.assertNotIn("not ready", out)
        self.assertTrue(any("worktree name:issue-21" not in x for x in self.launches()[1:]), out)
        self.assertIn("not launched", out)

    def test_f4_unknown_launch_held_by_name_holds_its_id_alias(self):
        self.in_tmp()
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_SAME}\nprintf "LAUNCH %s\\n" "$*" >> "{self.log}"\n'
                          f'case "$*" in *UNSURE*) printf "connection reset"; exit 3;; esac\n'
                          f'/bin/cat "{self.reply}"')
        path = self.write(wf_data(wf_task("a", provider="codex", objective="UNSURE")))
        self.run_apply(path, "", None, "--concurrency", "1", "--worktree", "name:w")
        Path(path).write_text(json.dumps(wf_data(
            wf_task("a", provider="codex", objective="UNSURE"), wf_task("b", provider="codex"))))
        code, out = self.resume(path, "failed\ndone\n", "--concurrency", "2", "--worktree", "id:w1")
        self.assertEqual(len(self.launches()), 1, out)  # b shares a's checkout: not launched
        self.assertIn("not launched", out)

    def test_resume_needs_a_stored_run_and_apply(self):
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.assertEqual(self.cli("workflow", "run", path, "--resume")[0], 2)
        code, out = self.resume(path, "")
        self.assertEqual(code, 2)
        self.assertIn("nothing to resume", out)

    def test_malformed_state_and_bad_state_root_are_refused_not_crashes(self):
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.run_apply(path, "done\n")
        f = self.state_file()
        for doc in ({"version": 1, "tasks": {"a": 5}},
                    {"version": 1, "tasks": {"a": {"status": "completed"}}},
                    {"version": 1, "tasks": {"a": {"status": "completed", "attempts": "x"}}},
                    {"version": 1, "tasks": {"a": {"status": ["x"], "attempts": 1}}}):
            f.write_text(json.dumps(doc))
            for argv in (("status", path), ("run", path, "--apply")):
                code, out = self.cli("workflow", *argv)
                self.assertEqual(code, 2, out)
                self.assertIn("run state", out)
        blocker = self.tmp / "afile"
        blocker.write_text("x")
        code, out = self.cli("workflow", "run", path, "--apply",
                             env=dict(self.env, AGENT_WORKFLOW_STATE_DIR=str(blocker)))
        self.assertEqual(code, 2, out)
        self.assertIn("run state directory", out)
        self.assertEqual(self.cli("workflow", "status", path,
                                  env=dict(self.env, AGENT_WORKFLOW_STATE_DIR=str(blocker)))[0], 1)

    def test_unreadable_or_foreign_state_is_refused(self):
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.run_apply(path, "done\n")
        f = self.state_file()
        for text, word in (("{", "unreadable"), (json.dumps({"version": 9, "tasks": {}}), "version"),
                           (json.dumps({"version": 1, "tasks": {"a": {"status": "weird"}}}),
                            "unknown status")):
            f.write_text(text)
            code, out = self.cli("workflow", "status", path)
            self.assertEqual(code, 2, out)
            self.assertIn(word, out)

    def test_doctor_lists_every_provider_and_never_fails_on_a_missing_cli(self):
        code, out = self.cli("doctor")  # gemini is absent
        self.assertEqual(code, 0)
        self.assertIn(f"claude: {self.bin / 'claude'}; orca lists it", out)
        self.assertIn(f"antigravity: {self.bin / 'agy'}; orca lists it", out)
        self.assertIn("gemini: gemini not on PATH; orca does not list it", out)
        self.assertIn("launch supported", out)
        self.assertIn("structured_result manual", out)
        self.assertIn("usage unavailable", out)
        env = dict(self.env, PATH=str(self.tmp / "empty"))
        code, out = self.cli("doctor", env=env)
        self.assertEqual(code, 0)
        self.assertEqual(out.count("not on PATH; no orca agent list"), 4)
        self.assertIn("launches become manual", out)

    def test_doctor_without_orca_makes_launch_manual(self):
        (self.bin / "orca").unlink()
        self.assertIn("launch manual", self.cli("doctor")[1])

    def test_plan_launches_nothing_and_run_defaults_to_a_dry_run(self):
        path = self.write(wf_data(wf_task("a", provider="codex"),
                                  wf_task("b", ["a"], provider="claude", model="m", effort="low")))
        for argv in (("plan", path), ("run", path)):
            code, out = self.cli("workflow", *argv)
            self.assertEqual(code, 0, out)
            self.assertIn("orca agent launch --worktree name:a --agent codex", out)
            self.assertIn("--agent claude --model m --effort low", out)
            self.assertIn("Dry run: nothing launched", out)
        self.assertEqual(self.launches(), [])

    def test_launch_reuses_the_route_table_and_drops_unpassed_effort(self):
        path = self.write(wf_data(wf_task("a", role="reviewer"),
                                  wf_task("b", provider="gemini", effort="high")))
        out = self.cli("workflow", "plan", path)[1]
        self.assertIn("--agent codex --model gpt-6.2-sol --effort high", out)  # ROUTES["review"]
        self.assertIn("--agent gemini", out)
        self.assertNotIn("--agent gemini --model", out)
        self.assertIn("note: effort not passed: advisory", out)

    def test_apply_launches_in_order_and_asks_for_a_manual_completion_signal(self):
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", ["a"], provider="claude")))
        code, out = self.run_apply(path, "done\ndone\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.launches()), 2)
        self.assertIn("--agent codex", self.launches()[0])
        self.assertIn("--agent claude", self.launches()[1])
        self.assertTrue(all("--json" in line for line in self.launches()))
        self.assertIn("a launched (reference s-1", out)
        self.assertIn("run: 2 done", out)

    def test_failed_signal_blocks_dependents(self):
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", ["a"], provider="codex")))
        code, out = self.run_apply(path, "failed\n")
        self.assertEqual(code, 1)
        self.assertEqual(len(self.launches()), 1)
        self.assertIn("blocked (a dependency failed, never started): b", out)

    def test_end_of_input_stops_without_launching_more(self):
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", ["a"], provider="codex")))
        code, out = self.run_apply(path, "")
        self.assertEqual(code, 1)
        self.assertEqual(len(self.launches()), 1)
        self.assertIn("end of input", out)

    def test_unparseable_launch_output_is_a_failed_launch(self):
        # a clear refusal fails the task at once and blocks its dependent
        self.reply.write_text('{"ok": false, "error": {"message": "no worktree"}}')
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", ["a"], provider="codex")))
        code, out = self.run_apply(path, "")
        self.assertEqual(code, 1)
        self.assertIn("a: launch failed", out)
        self.assertEqual(len(self.launches()), 1)
        # an unreadable exit-0 reply may hide a running agent: ask, do not release the task
        for bad in ("not json", "[]", '{"ok": true}', "", '{"ok": true, "result": NaN}',
                    '{"ok": true, "ok": true, "result": {}}', "[" * 3000):
            self.log.unlink(missing_ok=True)
            self.reply.write_text(bad)
            code, out = self.run_apply(path, "failed\n")
            self.assertEqual(code, 1, bad)
            self.assertIn("a: launch result unknown", out)
            self.assertIn("a may have started", out)
            self.assertIn("a: failed", out)
            self.assertEqual(len(self.launches()), 1)  # b blocked, never launched

    def test_orca_nonzero_exit_is_a_failed_launch(self):
        path = self.write(wf_data(wf_task("a", provider="codex")))
        code, out = self.run_apply(path, "failed\n", dict(self.env, FAIL_TASK="a"))
        self.assertEqual(code, 1)
        self.assertIn("launch result unknown: orca exited with status 3", out)  # may have dispatched

    def test_structured_launch_with_no_session_id_or_handle_is_an_unknown_launch(self):
        self.reply.write_text('{"ok": true, "result": {"outcome": {"kind": "structured"}}}')
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", ["a"], provider="codex")))
        code, out = self.run_apply(path, "failed\n")
        self.assertEqual(code, 1, out)
        self.assertIn("a: launch result unknown: orca launch reported no session id or handle", out)
        self.assertEqual(len(self.launches()), 1)  # b never launched
        self.reply.write_text('{"ok": true, "result": {"outcome": {"kind": "structured", '
                              '"handle": "term-2"}}}')  # a handle alone is enough
        out = self.run_apply(self.write(wf_data(wf_task("a", provider="codex"))), "done\n")[1]
        self.assertIn("a launched", out)

    def test_apply_refuses_before_launching_when_a_cli_or_orca_is_missing(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="gemini")))
        code, out = self.run_apply(path, "done\n")
        self.assertEqual(code, 2)
        self.assertIn("orca does not list these agents as installed: gemini", out)
        (self.bin / "orca").unlink()
        code, out = self.run_apply(self.write(wf_data(wf_task("a", provider="codex"))), "")
        self.assertEqual(code, 2)
        self.assertIn("'orca' is not on PATH", out)
        self.assertEqual(self.launches(), [])

    def test_option_combinations_are_refused(self):
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.assertEqual(self.cli("workflow", "run", path, "--mock", "--apply")[0], 2)
        self.assertEqual(self.cli("workflow", "run", path, "--fail", "a")[0], 2)

    def test_capabilities_and_parser_unit(self):
        P = wf.wfgraph.providers
        self.assertEqual(set(P.capabilities("gemini", True, True).values()) - {"unavailable"},
                         {"supported", "advisory", "manual"})
        self.assertEqual(P.capabilities("gemini", True, True)["effort"], "advisory")
        self.assertEqual(P.parse_launch('{"ok": true, "result": {"outcome": {"kind": "structured"}, "agent": {"orca_session_id": "x"}}}')
                         ["session_id"], "x")
        with self.assertRaises(ValueError):
            P.capabilities("nope", True, True)

    # --- regression tests for the Codex review of bd8afff

    def test_a_failed_launch_is_never_retried(self):
        self.reply.write_text("not json")
        path = self.write(wf_data(wf_task("a", provider="codex", retry={"max_attempts": 3})))
        code, out = self.run_apply(path, "failed\n")
        self.assertEqual(code, 1)
        self.assertEqual(len(self.launches()), 1)
        self.assertIn("a: failed", out)

    def test_orca_error_text_and_operation_id_are_kept(self):
        self.reply.write_text('{"ok": false, "error": {"message": "no tab"}, "operationId": "op-9"}')
        out = self.run_apply(self.write(wf_data(wf_task("a", provider="codex"))), "")[1]
        self.assertIn("no tab (operationId op-9; recover with --retry-launch", out)
        out = self.run_apply(self.write(wf_data(wf_task("a", provider="codex"))), "",
                             dict(self.env, FAIL_TASK="1"))[1]
        self.assertIn("status 3: boom", out)

    def test_gemini_gets_no_model_flag(self):
        out = self.cli("workflow", "plan", self.write(wf_data(
            wf_task("a", provider="gemini", model="gemini-2.5-pro", effort="low"))))[1]
        self.assertIn("--agent gemini --prompt", out)
        self.assertIn("model gemini-2.5-pro not passed", out)
        self.assertEqual(wf.wfgraph.providers.capabilities("gemini", True, True)["model"], "advisory")

    def test_session_id_comes_from_outcome_session_id(self):
        self.reply.write_text('{"ok": true, "result": {"outcome": {"kind": "structured", '
                              '"sessionId": "chat-7"}}}')
        out = self.run_apply(self.write(wf_data(wf_task("a", provider="codex"))), "done\n")[1]
        self.assertIn("(reference chat-7;", out)

    def test_undecodable_and_nul_output_are_failed_launches_not_crashes(self):
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_OK}\n'
                          f'printf "LAUNCH\\n" >> "{self.log}"; printf "\\377\\376"')
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", ["a"], provider="codex")))
        code, out = self.run_apply(path, "failed\n")
        self.assertEqual(code, 1)
        self.assertIn("a: launch result unknown: orca output is not valid UTF-8", out)
        self.assertIn("blocked (a dependency failed, never started): b", out)
        self.log.unlink(missing_ok=True)
        shutil.rmtree(self.tmp / "state" / "runs", ignore_errors=True)  # the unknown launch is confirmed gone
        path = self.write(wf_data(wf_task("a", provider="codex"),
                                  wf_task("n", objective="x\u0000y", provider="codex")))
        for argv in (("plan", path), ("run", path, "--apply")):
            code, out = self.cli("workflow", *argv)
            self.assertEqual(code, 2, out)
            self.assertIn("NUL byte", out)
        self.assertEqual(self.launches(), [])  # refused before anything launched

    def test_concurrent_tasks_never_share_a_worktree(self):
        path = self.write(wf_data(wf_task("21", provider="codex"), wf_task("issue-21", provider="codex")))
        for argv in (("plan", path), ("run", path, "--apply")):
            code, out = self.cli("workflow", *argv)
            self.assertEqual(code, 2)
            self.assertIn("would share one worktree", out)
        two = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        self.assertEqual(self.cli("workflow", "plan", two, "--worktree", "path:/x")[0], 2)
        chain = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", ["a"], provider="codex")))
        self.assertEqual(self.cli("workflow", "plan", chain, "--worktree", "path:/x")[0], 0)

    def test_preflight_uses_orcas_installed_list_and_only_pending_tasks(self):
        path = self.write(wf_data(wf_task("a", provider="gemini", status="done"),
                                  wf_task("b", ["a"], provider="codex")))
        code, out = self.run_apply(path, "done\n")  # gemini is only a finished dependency
        self.assertEqual(code, 0, out)
        self.installed.write_text("garbage")  # unreadable list: nothing refused on its account
        code, out = self.run_apply(self.write(wf_data(wf_task("a", provider="gemini"))), "done\n")
        self.assertEqual(code, 0, out)

    def test_prompt_keeps_validation_argument_boundaries(self):
        t = wf_task("a", validation=[["python3", "scripts/check files.py", "a b"]])
        self.assertIn("python3 'scripts/check files.py' 'a b'", wf._task_prompt(t))

    def test_prompt_holds_only_the_task_and_its_dependencies_outputs(self):
        a = wf_task("a", files=["a.py"], outputs=["a.out"], objective="SECRET-A-OBJECTIVE",
                    acceptance=["SECRET-A-ACCEPT"])
        x = wf_task("x", outputs=["x.out"], objective="SECRET-X-OBJECTIVE")  # not a dependency
        b = wf_task("b", ["a"], files=["b.py"], docs=["d.md"], objective="do b",
                    acceptance=["works"], validation=[["python3", "t.py"]], provider="codex")
        c = wf_task("c", ["b"], outputs=["c.out"])
        by_id = {t["id"]: t for t in (a, x, b, c)}
        prompt = wf._task_prompt(b, by_id)
        self.assertEqual(prompt.splitlines(), [
            wf.WORKER_HEAD, "Workflow task b: do b", "Files you own: b.py", "Read first: d.md",
            "Acceptance: works", "Validation: python3 t.py",
            "Outputs of your dependencies: a (a.out; in worktree name:" + wf.worktree_name("a") + ")"])
        for leak in ("SECRET", "x.out", "c.out", "a.py", "do c", "do x"):
            self.assertNotIn(leak, prompt)
        # the constant line is first, so workers share a cacheable prefix; no task value is in it
        for task, graph, where in ((a, by_id, None), (b, by_id, {"a": "path:/w/a"}), (c, {}, None)):
            text = wf._task_prompt(task, graph, None, where)
            self.assertTrue(text.startswith(wf.WORKER_HEAD + "\n"))
            self.assertNotIn(task["id"] + ":", text.splitlines()[0])
            self.assertNotIn(task["objective"], wf.WORKER_HEAD)
        # a task without dependencies or a graph lists no dependency line
        self.assertNotIn("dependencies", wf._task_prompt(a, by_id))
        self.assertNotIn("dependencies", wf._task_prompt(b))
        # one shared checkout: the dependency's outputs are right here, no worktree named
        self.assertIn("a (a.out)", wf._task_prompt(b, by_id, "path:/shared"))

    def test_launch_command_carries_the_selective_prompt(self):
        a = wf_task("a", outputs=["a.out"])
        b = wf_task("b", ["a"], provider="codex")
        launch = wf._task_launch(b, None, by_id={"a": a, "b": b})
        self.assertIn(wf._task_prompt(b, {"a": a, "b": b}), launch["cmd"])
        self.assertIn("a (a.out; in worktree", launch["cmd"][launch["cmd"].index("--prompt") + 1])

    def test_plan_counts_only_launches_it_prints(self):
        out = self.cli("workflow", "plan", self.write(wf_data(wf_task("a", status="done"))))[1]
        self.assertIn("plan: 0 launches", out)

    # --- regression tests for the second Codex review

    def test_invalid_utf8_in_a_reply_is_a_failed_launch(self):
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_OK}\n'
                          'printf \'{"ok": true, "result": {"outcome": {"sessionId": "a\\377b"}}}\'')
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", ["a"], provider="codex")))
        code, out = self.run_apply(path, "failed\n")
        self.assertEqual(code, 1)
        self.assertIn("not valid UTF-8", out)
        self.assertNotIn("a launched", out)

    def test_preflight_asks_orca_about_each_worktrees_host(self):
        self.fake("orca", f'{SHOW_OK}\nif [ "$2" = installed ]; then\n'
                          f'  case "$*" in *name:remote*) echo \'{{"ok": true, "result": {{"agents": [{{"id": "codex"}}]}}}}\';'
                          f' exit 0;; esac\n  /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'/bin/cat "{self.reply}"')
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.assertEqual(self.run_apply(path, "done\n", None, "--worktree", "name:remote")[0], 0)
        path = self.write(wf_data(wf_task("a", provider="claude")))
        code, out = self.run_apply(path, "", None, "--worktree", "name:remote")
        self.assertEqual(code, 2)
        self.assertIn("claude", out)

    def test_doctor_follows_orcas_installed_list_not_only_path(self):
        self.installed.write_text('{"ok": true, "result": {"agents": [{"id": "claude"}]}}')
        out = self.cli("doctor")[1]  # codex is on the fake PATH but orca does not list it
        self.assertIn(f"codex: {self.bin / 'codex'}; orca does not list it", out)
        self.assertIn(f"claude: {self.bin / 'claude'}; orca lists it", out)

    def test_a_provider_behind_a_failed_dependency_does_not_block_other_work(self):
        path = self.write(wf_data(wf_task("a", provider="codex", status="failed"),
                                  wf_task("b", ["a"], provider="gemini"),
                                  wf_task("c", provider="codex")))
        code, out = self.run_apply(path, "done\n")
        self.assertEqual(code, 1, out)  # b blocked, c ran
        self.assertIn("c launched", out)
        self.assertIn("blocked (a dependency failed, never started): b", out)

    def test_deep_chains_do_not_overflow_the_worktree_check(self):
        self.big_budget()
        n = 1100
        tasks = [wf_task(f"t{i}", [f"t{i-1}"] if i else [], provider="codex") for i in range(n)]
        tasks.reverse()
        path = self.write(wf_data(*tasks, max_launches=n))
        code, out = self.cli("workflow", "plan", path)
        self.assertEqual(code, 0, out[-300:])

    def test_shared_worktree_is_fine_when_tasks_cannot_overlap(self):
        two = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        self.assertEqual(self.cli("workflow", "plan", two, "--worktree", "name:s", "--concurrency", "1")[0], 0)
        done = self.write(wf_data(wf_task("a", provider="codex", status="done"),
                                  wf_task("b", provider="codex")))
        self.assertEqual(self.cli("workflow", "plan", done, "--worktree", "name:s")[0], 0)

    # --- regression tests for the third Codex review

    def test_prompt_not_delivered_is_ambiguous_and_unconfirmed_warns(self):
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", ["a"], provider="codex")))
        self.reply.write_text('{"ok": true, "result": {"outcome": {"kind": "structured", "sessionId": "c-1"}, '
                              '"prompt": {"outcome": "not-delivered"}}}')
        code, out = self.run_apply(path, "failed\n")
        self.assertEqual(code, 1)
        self.assertIn("prompt was not delivered (reference c-1)", out)
        self.assertEqual(len(self.launches()), 1)
        self.reply.write_text('{"ok": true, "result": {"outcome": {"kind": "structured", "sessionId": "c-1"}, '
                              '"prompt": {"outcome": "unconfirmed"}}}')
        out = self.run_apply(self.write(wf_data(wf_task("a", provider="codex"))), "done\n")[1]
        self.assertIn("a: warning: orca could not confirm the prompt was delivered", out)
        self.assertIn("a launched", out)

    def test_terminal_handle_is_shown_as_the_reference(self):
        self.reply.write_text('{"ok": true, "result": {"outcome": {"kind": "terminal", "handle": "term-4"}}}')
        out = self.run_apply(self.write(wf_data(wf_task("a", provider="codex"))), "done\n")[1]
        self.assertIn("(terminal handle term-4)", out)
        self.assertNotIn("agent show term-4", out)

    def test_doctor_reports_launch_manual_when_orca_cannot_run(self):
        self.fake("orca", "exit 127")
        out = self.cli("doctor")[1]
        self.assertIn("`orca agent installed` failed", out)
        self.assertIn("launch manual", out)
        self.assertNotIn("launch supported", out)

    def test_ambiguous_failure_keeps_the_worktree_and_slot(self):
        self.reply.write_text("not json")
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        code, out = self.run_apply(path, "", None, "--concurrency", "1", "--worktree", "name:shared")
        self.assertEqual(len(self.launches()), 1, out)  # b waits for a signal on a

    def test_a_completed_task_with_a_bad_model_does_not_block_planning(self):
        path = self.write(wf_data(wf_task("a", status="done", provider="codex", model="display name"),
                                  wf_task("b", provider="codex")))
        code, out = self.cli("workflow", "plan", path)
        self.assertEqual(code, 0, out)
        self.assertIn("name:b", out)

    def big_budget(self):
        cfg = self.tmp / "budget.json"
        cfg.write_text('{"profiles": {"balanced": {"max_launches": 5000}}}')
        self.env["AW_BUDGET_CONFIG"] = str(cfg)

    def test_many_independent_tasks_plan_quickly(self):
        # Smoke check through the CLI; the cost guard is the memory test below, which does not
        # depend on machine load.
        self.big_budget()
        n = 300
        tasks = [wf_task(f"t{i}", provider="codex") for i in range(n)]
        path = self.write(wf_data(*tasks, max_launches=n))
        code, out = self.cli("workflow", "plan", path)
        self.assertEqual(code, 0, out[-300:])
        self.assertEqual(out.count("name:t"), n, out[-300:])

    def test_distinct_selectors_do_not_enumerate_pairs(self):
        import tracemalloc
        ids = {f"t{i}" for i in range(1000)}
        data = wf_data(*[wf_task(i, provider="codex") for i in sorted(ids)])
        tracemalloc.start()
        self.assertEqual(wf._concurrent_pairs(data, ids, {i: f"name:{i}" for i in ids}), [])
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        self.assertLess(peak, 5 * 1024 * 1024)  # all-pairs enumeration needs about 36 MB

    # --- regression tests for the fourth Codex review

    def test_exit_nonzero_with_truncated_json_and_missing_ok_keep_the_slot(self):
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        for body in ('printf \'{"ok": tr\'; exit 1', "printf '{\"result\": {}}'"):
            self.log.unlink(missing_ok=True)
            self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_OK}\n'
                              f'printf "LAUNCH x\\n" >> "{self.log}"\n{body}')
            out = self.run_apply(path, "", None, "--concurrency", "1", "--worktree", "name:shared")[1]
            self.assertEqual(len(self.launches()), 1, out)
            self.assertIn("a: launch result unknown", out)

    def test_installed_probe_rejects_failed_commands(self):
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 127; fi\nexit 0')
        out = self.cli("doctor")[1]
        self.assertIn("`orca agent installed` failed", out)
        self.assertNotIn("launch supported", out)

    def test_an_unknown_launch_cannot_be_counted_done(self):
        self.reply.write_text("not json")
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", ["a"], provider="codex")))
        code, out = self.run_apply(path, "done\ndone\n")  # 'done' is not accepted for a lost launch
        self.assertEqual(code, 1, out)
        self.assertEqual(len(self.launches()), 1)
        self.assertIn("type 'failed'", out)

    # --- regression tests for the fifth Codex review

    def _slot_kept(self, body):
        self.log.unlink(missing_ok=True)
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_OK}\n'
                              f'printf "LAUNCH x\\n" >> "{self.log}"\n{body}')
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        out = self.run_apply(path, "", None, "--concurrency", "1", "--worktree", "name:shared")[1]
        self.assertEqual(len(self.launches()), 1, out)
        self.assertIn("a: launch result unknown", out)

    def test_launch_outcome_unknown_and_nonzero_json_without_ok_keep_the_slot(self):
        self._slot_kept('printf \'{"ok": false, "error": {"code": "agent_session_operation_unknown", '
                        '"data": {"launchOutcome": "unknown"}}}\'; exit 1')
        self._slot_kept("printf '{\"result\": {}}'; exit 1")

    def test_empty_success_result_is_an_unknown_launch(self):
        self._slot_kept("printf '{\"ok\": true, \"result\": {}}'")

    def test_unknown_launch_accepts_only_failed(self):
        self.reply.write_text("not json")
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", ["a"], provider="codex")))
        code, out = self.run_apply(path, "recovered\ndone\nfailed\n")
        self.assertEqual(code, 1, out)
        self.assertEqual(len(self.launches()), 1)
        self.assertNotIn("run: 2 done", out)

    def test_malformed_installed_replies_are_unreadable_not_crashes(self):
        for bad in ("[]", '{"ok":true,"result":{"agents":{}}}', '{"ok":true,"result":{"agents":[1]}}'):
            self.installed.write_text(bad)
            code, out = self.cli("doctor")
            self.assertEqual(code, 0, bad)
            self.assertIn("`orca agent installed` failed", out)

    # --- regression tests for the sixth Codex review

    def test_orca_killed_by_a_signal_keeps_the_slot(self):
        self._slot_kept('kill -TERM $$')

    def test_empty_outcome_is_an_unknown_launch(self):
        self._slot_kept("printf '{\"ok\": true, \"result\": {\"outcome\": {}}}'")

    def test_installed_ids_must_be_strings(self):
        self.installed.write_text('{"ok":true,"result":{"agents":[{"id":null}]}}')
        out = self.cli("doctor")[1]
        self.assertIn("`orca agent installed` failed", out)

    # --- regression tests for the seventh Codex review

    def test_ok_false_without_an_error_object_is_unknown(self):
        self._slot_kept("printf '{\"ok\": false}'")

    def test_failed_answer_keeps_the_worktree_and_slot_of_an_unknown_launch(self):
        self.reply.write_text("not json")
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        code, out = self.run_apply(path, "failed\n", None, "--concurrency", "1",
                                   "--worktree", "name:shared")
        self.assertEqual(len(self.launches()), 1, out)
        self.assertIn("not launched (worktree held by an unknown launch: name:shared by a): b", out)
        # distinct worktrees: the held slot still counts against --concurrency 1
        self.log.unlink(missing_ok=True)
        code, out = self.run_apply(path, "failed\n", None, "--concurrency", "1")
        self.assertEqual(len(self.launches()), 1, out)

    def test_other_worktrees_still_launch_after_a_held_one(self):
        self.in_tmp()
        self.reply.write_text("not json")
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        self.run_apply(path, "failed\n", None, "--concurrency", "2")
        self.assertEqual(len(self.launches()), 2)  # same batch, distinct default worktrees

    def test_invalid_outcome_kind_is_an_unknown_launch(self):
        self._slot_kept("printf '{\"ok\": true, \"result\": {\"outcome\": {\"kind\": \"bogus\"}}}'")

    def test_summary_counts_dependents_blocked_at_end_of_input(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("c", provider="codex"),
                                  wf_task("b", ["a"], provider="codex")))
        out = self.run_apply(path, "failed\n")[1]
        self.assertIn("blocked (a dependency failed, never started): b", out)

    def test_worktree_check_is_linear_in_completed_history(self):
        tasks = [wf_task("t0", status="done", provider="codex")]
        tasks += [wf_task(f"t{i}", [f"t{i-1}"], status="done", provider="codex") for i in range(1, 1500)]
        tasks += [wf_task("x", provider="codex"), wf_task("y", provider="codex")]
        path = self.write(dict(wf_data(*tasks), max_launches=1600))
        code, out = self.cli("workflow", "plan", path, "--worktree", "name:s", "--concurrency", "1")
        self.assertEqual(code, 0, out[-300:])

    def test_serial_chain_preflight_uses_linear_memory_and_finds_real_overlaps(self):
        import tracemalloc
        n = 2000
        chain = [wf_task("t0", provider="codex")] + [
            wf_task(f"t{i}", [f"t{i-1}"], provider="codex") for i in range(1, n)]
        data = dict(wf_data(*chain), max_launches=n)
        ids = {t["id"] for t in data["tasks"]}
        tracemalloc.start()
        self.assertEqual(wf._concurrent_pairs(data, ids, {i: "s" for i in ids}), [])
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        self.assertLess(peak, 20 * 1024 * 1024)
        two = dict(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex"),
                           wf_task("c", ["a"], provider="codex")))
        got = wf._concurrent_pairs(two, {"a", "b", "c"}, {"a": "s", "b": "s", "c": "s"})
        self.assertTrue(got)  # b can run beside a or c

    def test_malformed_error_object_is_unknown(self):
        self._slot_kept("printf '{\"ok\": false, \"error\": 1}'")

    def test_not_delivered_keeps_the_operation_id(self):
        self.reply.write_text('{"ok": true, "operationId": "op-5", "result": {"outcome": '
                              '{"kind": "structured", "sessionId": "c-1"}, '
                              '"prompt": {"outcome": "not-delivered"}}}')
        out = self.run_apply(self.write(wf_data(wf_task("a", provider="codex"))), "failed\n")[1]
        self.assertIn("operationId op-5", out)

    def test_terminal_outcome_needs_a_handle(self):
        self._slot_kept("printf '{\"ok\": true, \"result\": {\"outcome\": {\"kind\": \"terminal\"}}}'")

    def test_doctor_qualifies_session_id_support(self):
        self.assertIn("terminal launch returns a handle", self.cli("doctor")[1])

    # --- regression tests for the ninth Codex review

    def test_signal_death_overrides_refusal_json(self):
        self._slot_kept("printf '{\"ok\": false, \"error\": {\"message\": \"refused\"}}'; kill -TERM $$")

    def test_stderr_control_characters_are_not_printed(self):
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'{SHOW_OK}\n'
                          "printf '\\033[2J' >&2; exit 2")
        out = self.run_apply(self.write(wf_data(wf_task("a", provider="codex"))), "failed\n")[1]
        self.assertNotIn("\x1b", out)

    def test_terminal_handle_comes_only_from_the_outcome(self):
        self._slot_kept("printf '{\"ok\": true, \"result\": {\"outcome\": {\"kind\": \"terminal\"}, "
                        "\"other\": {\"handle\": \"x\"}}}'")

    def test_doctor_says_launch_is_not_probed(self):
        self.assertIn("launch supported: orca agent launch (not probed)", self.cli("doctor")[1])

    # --- regression tests for the tenth Codex review

    def test_dry_run_starts_the_whole_batch_before_finishing_it(self):
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("z", provider="codex"),
                                  wf_task("b", ["a"], provider="codex"), wf_task("c", ["a"], provider="codex")))
        code, out = self.cli("workflow", "plan", path, "--concurrency", "2")
        self.assertEqual(code, 0, out[-300:])
        self.assertIn("plan: 4 launches", out)

    def test_unpaired_surrogate_is_refused_before_anything_launches(self):
        path = self.tmp / "wf.json"
        path.write_text(json.dumps(wf_data(wf_task("a", provider="codex"),
                                           wf_task("b", provider="codex", objective="x\ud800y"))))
        for argv in (("plan", str(path)), ("run", str(path), "--apply")):
            code, out = self.cli("workflow", *argv)
            self.assertEqual(code, 2, out)
        self.assertEqual(self.launches(), [])

    def test_operation_id_survives_a_malformed_result(self):
        for body in ('{"ok": true, "operationId": "op-42", "result": {"outcome": {"kind": "terminal"}}}',
                     '{"ok": true, "operationId": "op-42", "result": {}}'):
            self.reply.write_text(body)
            out = self.run_apply(self.write(wf_data(wf_task("a", provider="codex"))), "failed\n")[1]
            self.assertIn("operationId op-42", out)

    def test_terminal_handle_wins_over_an_unrelated_chat_id(self):
        self.reply.write_text('{"ok": true, "result": {"outcome": {"kind": "terminal", "handle": "term-4"}, '
                              '"receipt": {"orca_session_id": "other-chat"}}}')
        out = self.run_apply(self.write(wf_data(wf_task("a", provider="codex"))), "done\n")[1]
        self.assertIn("terminal handle term-4", out)
        self.assertNotIn("other-chat", out)

    # --- regression tests for the eleventh Codex review

    def test_launch_display_escapes_control_characters(self):
        path = self.write(wf_data(wf_task("a", provider="codex", objective="x\x1b[2Jy\rz")))
        for cmd in (("plan",), ("run",)):
            out = self.cli("workflow", cmd[0], path)[1]
            self.assertNotIn("\x1b", out)
            self.assertNotIn("\r", out)
            self.assertIn("\\x1b[2J", out)

    def test_doctor_and_routing_share_one_effort_table(self):
        import wfgraph.providers as P
        self.assertIs(wf.EFFORT_FLAG_AGENTS, P.EFFORT_PROVIDERS)

    def test_prompt_receipt_accepts_only_orcas_known_shapes(self):
        ok = ('{"outcome": "journaled", "messageId": "m-1"}', '{"outcome": "handed-to-terminal"}',
              '{"outcome": "unconfirmed"}')
        bad = ('{"outcome": "journaled"}', '{"outcome": "journaled", "messageId": 5}',
               '{"outcome": "journaled", "messageId": ""}', '{"outcome": "delivered"}',
               '"journaled"', '7', 'null', '[]', '{}')
        head = '{"ok": true, "result": {"outcome": {"kind": "structured", "sessionId": "c-1"}, "prompt": '
        self.big_budget()  # the loop launches more often than the default profile allows
        for body in ok:
            self.reply.write_text(head + body + '}}')
            out = self.run_apply(self.write(wf_data(wf_task("a", provider="codex"))), "done\n")[1]
            self.assertNotIn("launch result unknown", out, body)
        for body in bad:
            self.reply.write_text(head + body + '}}')
            path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", ["a"], provider="codex")))
            self.log.unlink(missing_ok=True)
            code, out = self.run_apply(path, "failed\n")
            self.assertIn("prompt receipt is not a known shape", out, body)
            self.assertEqual(len(self.launches()), 1, body)

    def test_launch_display_is_one_line_per_task(self):
        path = self.write(wf_data(wf_task("a", provider="codex", objective="one\ntwo")))
        for argv in (("plan", path), ("plan", path, "--worktree", "name:first\nsecond")):
            out = self.cli("workflow", *argv)[1]
            cmd = [ln for ln in out.splitlines() if ln.startswith("$ ")]
            self.assertEqual(len(cmd), 1, out)
            self.assertIn("--agent codex", cmd[0])
            self.assertFalse(any(ln.startswith(("two", "second")) for ln in out.splitlines()), out)

    def test_external_text_is_escaped_in_every_diagnostic(self):
        esc = "\\u001b[2J"
        self.reply.write_text('{"ok": true, "result": {"outcome": {"kind": "structured", '
                              '"sessionId": "c-\\u001b[2J\\r1"}}}')
        out = self.run_apply(self.write(wf_data(wf_task("a", provider="codex"))), "done\n")[1]
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\r", out)
        self.assertIn("c-\\x1b[2J\\x0d1", out)
        self.reply.write_text('{"ok": true, "operationId": "op\\u001b[2J", "result": {"outcome": '
                              '{"kind": "terminal"}}}')
        out = self.run_apply(self.write(wf_data(wf_task("a", provider="codex"))), "failed\n")[1]
        self.assertNotIn("\x1b", out)
        self.reply.write_text('{"ok": true, "result": {"outcome": {"kind": "structured", '
                              '"sessionId": "c-1"}, "prompt": {"outcome": "not-delivered"}}}')
        out = self.run_apply(self.write(wf_data(wf_task("a", provider="codex"))), "failed\n")[1]
        self.assertNotIn("\x1b", out)
        self.reply.write_text('{"ok": false, "error": {"message": "refused\\nrun: 2 done"}}')
        out = self.run_apply(self.write(wf_data(wf_task("a", provider="codex"))), "")[1]
        self.assertIn("refused\\x0arun: 2 done", out)
        self.assertNotIn("\nrun: 2 done", out)
        P = wf.wfgraph.providers
        self.assertNotIn("\x1b", P.error_detail({"error": {"message": "x\x1b[2Jy"}, "operationId": "o\x07"}))

    def test_malformed_prompt_outcome_is_an_unknown_launch(self):
        for bad in ("7", "null", '""', '["x"]'):
            self.reply.write_text('{"ok": true, "result": {"outcome": {"kind": "terminal", "handle": "t-1"}, '
                                  '"prompt": {"outcome": ' + bad + '}}}')
            path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", ["a"], provider="codex")))
            code, out = self.run_apply(path, "done\ndone\n")
            self.assertEqual(code, 1, bad)
            self.assertIn("prompt receipt is not a known shape", out)
            self.assertEqual(len(self.launches()), 1, bad)
            self.log.unlink()


class BudgetPolicyTests(unittest.TestCase):
    """wfbudget is pure: limits, modes, escalation and advisory quotas."""
    B = wf.wfbudget

    def check(self, mode="normal", profile="eco", ledger=None, role="implementer", now=1000.0):
        eff = self.B.effective(self.B.PROFILES[profile], mode)
        self.B.check_launch(eff, mode, ledger or {}, role, now)

    def ledger(self, n, role="implementer", start=1000.0):
        return {"started": start, "launches": [{"role": role}] * n}

    def test_eco_is_the_default_and_the_cap_names_its_limit(self):
        self.assertEqual(self.B.DEFAULT_PROFILE, "eco")
        self.check(ledger=self.ledger(5))
        with self.assertRaisesRegex(self.B.BudgetError, "max_launches 6"):
            self.check(ledger=self.ledger(6))

    def test_every_role_counts_toward_the_cap(self):
        for role in self.B.ROLES:
            with self.assertRaisesRegex(self.B.BudgetError, "max_launches"):
                self.check(ledger=self.ledger(6, role), role="reviewer")

    def test_retry_limit_and_duration(self):
        led = self.ledger(2)
        led["launches"][0] = {"role": "retry"}
        with self.assertRaisesRegex(self.B.BudgetError, "retries 1"):
            self.check(ledger=led, role="retry")
        self.check(ledger=led, role="implementer")
        with self.assertRaisesRegex(self.B.BudgetError, "duration_min 60"):
            self.check(ledger=self.ledger(1), now=1000.0 + 61 * 60)

    def test_mode_effects(self):
        with self.assertRaisesRegex(self.B.BudgetError, "max_launches 3"):
            self.check("economic", ledger=self.ledger(3))
        with self.assertRaisesRegex(self.B.BudgetError, "retries 0"):
            self.check("economic", ledger=self.ledger(1), role="retry")
        with self.assertRaisesRegex(self.B.BudgetError, "reserved"):
            self.check("reserve", ledger=self.ledger(5))
        self.check("reserve", ledger=self.ledger(5), role="reviewer")
        with self.assertRaisesRegex(self.B.BudgetError, "protective"):
            self.check("protective", role="implementer")
        self.check("protective", role="reconciler")

    def test_escalation_needs_approval_and_lowering_does_not(self):
        with self.assertRaisesRegex(self.B.BudgetError, "approval"):
            self.B.check_escalation("eco", "deep", False)
        self.B.check_escalation("eco", "deep", True)
        self.B.check_escalation("deep", "eco", False)
        self.B.check_escalation(None, "deep", False)

    def test_bad_config_is_rejected(self):
        for bad in ({"nope": {}}, {"eco": {"max_launches": 0}}, {"eco": {"x": 1}},
                    {"eco": {"retries": True}}):
            with self.assertRaises(self.B.BudgetError):
                self.B.merge_limits(bad)
        self.assertEqual(self.B.merge_limits({"eco": {"retries": 0}})["eco"]["retries"], 0)

    def test_near_quota_prefers_another_authorized_provider_only(self):
        q = {"providers": {"codex": {"limit": 10, "used": 9}}, "authorized": ["claude"]}
        P = wf.wfgraph.providers.PROVIDERS
        self.assertEqual(self.B.prefer_provider("codex", q, 0, P), "claude")
        self.assertEqual(self.B.prefer_provider("claude", q, 0, P), "claude")
        q["authorized"] = []
        self.assertEqual(self.B.prefer_provider("codex", q, 0, P), "codex")  # not authorized
        q["authorized"] = ["claude"]
        q["providers"]["codex"]["resets_at"] = "2000-01-01T00:00:00Z"  # already reset
        self.assertEqual(self.B.prefer_provider("codex", q, 5e9, P), "codex")


class BudgetCommandTests(Base):
    def in_tmp(self):  # one repository with linked worktrees for tasks that may run together
        subprocess.run(["git", "init", "-q", str(self.tmp)], check=True)
        subprocess.run(["git", "-C", str(self.tmp), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                        "commit", "-q", "--allow-empty", "-m", "i"], check=True, capture_output=True)
        self.env["AW_TEST_LINKED"] = "1"
        old = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, old)

    def setUp(self):
        super().setUp()
        self.log = self.tmp / "orca.log"
        exe = self.bin / "orca"  # one log line per launch; a valid launch reply for workflows
        exe.write_text(f'#!/bin/sh\n[ "$2" = installed ] && exit 1\n{SHOW_OK}\necho LAUNCH >> "{self.log}"\n'
                       'case "$*" in *--json*) echo \'{"ok": true, "result": {"outcome": '
                       '{"kind": "structured", "sessionId": "s-1"}}}\';; esac\n')
        exe.chmod(0o755)
        self.env["AGENT_WORKFLOW_STATE_DIR"] = str(self.tmp / "state")
        self.env.pop("AW_PROFILE", None)
        self.repo = self.tmp / "proj"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "-c", "user.email=t@example.invalid", "-c", "user.name=t",
            "commit", "-q", "--allow-empty", "-m", "init")
        cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, cwd)

    def launches(self):
        return len(self.log.read_text().splitlines()) if self.log.exists() else 0

    def switch(self, *extra, task="22"):
        self.handed_off(task)  # the previous writer's release, so only the budget is under test
        return self.cli("switch", task, "codex", *extra)

    def test_header_comes_first_and_labels_limits(self):
        code, out = self.switch("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("profile: eco, mode: normal\n", out)
        self.assertIn("  max_launches: 6 (enforced)", out)
        self.assertIn("provider codex: no quota entered", out)
        self.assertNotIn("concurrency", out)  # nothing here enforces it
        self.assertLess(out.index("profile:"), out.index("$ orca"))

    def test_dry_run_never_counts_and_the_seventh_launch_is_refused(self):
        for _ in range(3):
            self.switch("--dry-run")
        for _ in range(6):
            code, out = self.switch()
            self.assertEqual(code, 0, out)
        self.assertEqual(self.launches(), 6)
        code, out = self.switch()
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("max_launches 6", out)
        self.assertEqual(self.launches(), 6)  # nothing launched
        code, out = self.switch(task="23")  # another task has its own ledger
        self.assertEqual(code, 0, out)

    def test_review_and_start_also_count(self):
        self.switch()
        code, _ = self.cli("review", "22", "codex")
        self.assertEqual(code, 0)
        code, out = self.cli("usage", "--task", "22")
        self.assertIn("issue-22: 2/6 launches (enforced)", out)
        self.assertIn("implementer 1, reviewer 1", out)

    def test_escalation_is_refused_until_approved(self):
        self.switch()
        code, out = self.switch("--profile", "deep")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("--approve-escalation", out)
        code, out = self.switch("--profile", "deep", "--approve-escalation")
        self.assertEqual(code, 0, out)
        self.assertIn("max_launches: 24 (enforced)", out)
        self.env["AW_PROFILE"] = "bogus"
        code, out = self.switch()
        self.assertEqual(code, wf.REFUSED)

    def test_mode_is_set_with_apply_and_changes_limits(self):
        code, out = self.cli("usage", "--set-mode", "protective")
        self.assertEqual(code, wf.CHANGES)  # dry run
        self.assertEqual(self.cli("usage")[1].count("mode: normal"), 1)
        self.assertEqual(self.cli("usage", "--set-mode", "protective", "--apply")[0], 0)
        code, out = self.switch()  # takeover is an implementer launch
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("mode protective", out)
        code, out = self.cli("review", "22", "codex")
        self.assertEqual(code, 0, out)

    def test_quotas_are_advisory_and_never_invented(self):
        code, out = self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "9",
                             "--resets-at", "2999-01-01T00:00:00Z", "--authorize", "claude",
                             "--apply")
        self.assertEqual(code, 0, out)
        code, out = self.cli("usage")
        self.assertIn("provider codex: quota 9/10 used (soft, reserve 80%), resets 2999-01-01T00:00:00Z (in ", out)
        self.assertIn(") (near)", out)
        self.assertIn("provider claude" if "provider claude" in out else "authorized providers: claude", out)
        self.assertEqual(self.cli("usage", "--quota", "codex", "--limit", "10")[0], wf.REFUSED)
        # the next routed task prefers the authorized provider; an explicit choice is kept
        code, out = self.cli("start", "fix-1", "--kind", "fix", "do it", "--dry-run")
        self.assertEqual(code, 0, out)
        self.assertIn("prefers claude", out)
        self.assertIn("--agent claude", out)
        code, out = self.cli("start", "fix-1", "codex", "do it", "--dry-run")
        self.assertIn("--agent codex", out)
        self.assertNotIn("prefers", out)

    def wf_file(self, *tasks):
        p = self.tmp / "wf.json"
        p.write_text(json.dumps(wf_data(*tasks)))
        return str(p)

    def run_wf(self, path, *extra, answers=""):
        with mock.patch.object(sys, "stdin", io.StringIO(answers)):
            return self.cli("workflow", "run", path, "--apply", *extra)

    def test_workflow_concurrency_is_a_limit(self):
        path = self.wf_file(wf_task("a", provider="codex"))
        code, out = self.cli("workflow", "plan", path, "--concurrency", "2")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("concurrency 1 (enforced)", out)
        code, out = self.cli("workflow", "plan", path, "--concurrency", "2", "--profile", "balanced")
        self.assertEqual(code, 0, out)
        self.assertIn("concurrency: 1 (enforced)" if False else "profile: balanced", out)

    def test_workflow_refuses_before_launching_when_the_plan_exceeds_the_cap(self):
        tasks = [wf_task(f"t{i}", provider="codex") for i in range(7)]
        code, out = self.run_wf(self.wf_file(*tasks), "--concurrency", "1")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("max_launches 6", out)
        self.assertIn("nothing was launched", out)
        self.assertEqual(self.launches(), 0)

    def test_a_template_max_launches_never_raises_the_profile_limit(self):
        d = self.repo / ".agent-workflow" / "workflows"
        d.mkdir(parents=True)
        for n in (6, 7):
            data = wf_data(*[wf_task(f"t{i}", provider="codex") for i in range(n)])
            data["max_launches"] = 1000
            (d / f"t{n}.json").write_text(json.dumps(data))
        out6, out7 = self.tmp / "six.json", self.tmp / "seven.json"
        for n, o in ((6, out6), (7, out7)):
            self.assertEqual(self.cli("workflow", "templates", "use", f"t{n}", str(o), "--apply")[0], 0)
        code, out = self.cli("workflow", "plan", str(out6), "--concurrency", "1")
        self.assertEqual(code, 0, out)
        code, out = self.run_wf(str(out7), "--concurrency", "1")
        self.assertEqual(code, wf.REFUSED)
        self.assertIn("max_launches 6", out)
        self.assertEqual(self.launches(), 0)

    def test_workflow_retries_count_and_stop_at_the_limit(self):
        path = self.wf_file(wf_task("a", provider="codex", retry={"max_attempts": 3}))
        code, out = self.run_wf(path, answers="failed\nfailed\nfailed\n")
        self.assertEqual(code, 1)
        self.assertEqual(self.launches(), 2)  # the first launch and one retry (eco retries: 1)
        self.assertIn("a: budget refused the launch: retries 1 reached", out)
        self.assertIn("a: failed", out)

    # ---- reviewer findings, round 2
    def test_usage_backups_are_unique_and_restorable(self):
        for used in ("9", "8", "7"):
            self.cli("usage", "--quota", "codex", "--limit", "10", "--used", used, "--apply")
        listing = self.cli("backups")[1]
        self.assertEqual(len([ln for ln in listing.splitlines() if "usage.json" in ln]), 3)  # one backup per write, none overwritten
        last = [ln.split()[0] for ln in listing.splitlines() if "usage" in ln][-1]
        self.assertEqual(self.cli("restore", last, "--apply")[0], 0)
        self.assertIn("8/10", self.cli("usage")[1])

    def test_a_start_that_fails_before_orca_runs_gives_the_slot_back(self):
        (self.bin / "orca").write_text("not a program\n")  # no shebang: exec fails with ENOEXEC
        for _ in range(7):
            code, out = self.switch()
            self.assertEqual(code, wf.REFUSED, out)
            self.assertNotIn("reached", out)
        self.assertIn("launches: none recorded", self.cli("usage")[1])

    def test_malformed_state_is_a_refusal_not_a_bypass(self):
        B = wf.wfbudget
        for bad in ({"profile": []}, {"started": float("nan"), "launches": [{}]},
                    {"started": True}):
            with self.assertRaises(B.BudgetError):
                B.check_ledger(bad)
        with self.assertRaises(B.BudgetError):
            B.check_usage({"providers": {"codex": {"used": 9}}})
        with self.assertRaises(B.BudgetError):
            B.check_usage({"providers": {"codex": {"used": 1, "limit": 2, "resets_at": "x"}}})

    def test_relaunch_uses_the_target_repos_budget_and_ledger(self):
        b = self.tmp / "b"
        b.mkdir()
        subprocess.run(["git", "init", "-q", str(b)], check=True)
        (b / "docs" / "agent").mkdir(parents=True)
        (b / "docs" / "agent" / "budget.json").write_text(
            '{"profiles": {"eco": {"max_launches": 1}}}')
        sel = f"path:{b}"
        code, out = self.cli("review", "22", "codex", "--worktree", sel)
        self.assertEqual(code, 0, out)
        self.assertIn("max_launches: 1 (enforced)", out)
        code, out = self.cli("review", "22", "codex", "--worktree", sel)
        self.assertEqual(code, wf.REFUSED, out)  # the target's cap, not the caller's six
        self.assertEqual(self.switch("--dry-run")[0], 0)  # the caller's own ledger is untouched

    def test_preflight_spends_slots_in_the_order_the_run_will(self):
        self.cli("usage", "--set-mode", "reserve", "--apply")
        impl = [wf_task(c, ["r"], provider="codex") for c in "abcde"]
        path = self.wf_file(wf_task("r", provider="codex", role="reviewer"), *impl)
        code, out = self.cli("workflow", "plan", path)
        self.assertEqual(code, wf.REFUSED, out)  # r takes a slot first, so the fifth cannot run
        self.assertIn("nothing was launched", out)

    def test_quota_fallback_skips_providers_not_installed_on_the_host(self):
        self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "9", "--apply")
        self.cli("usage", "--authorize", "claude", "--authorize", "gemini", "--apply")
        ctx = wf._budget_ctx(types.SimpleNamespace(), self.env, self.home)
        with mock.patch.object(wf, "_orca_installed", return_value={"codex", "gemini"}):
            self.assertEqual(wf._prefer_agent(ctx, "codex"), "gemini")
        with mock.patch.object(wf, "_orca_installed", return_value={"codex"}):
            self.assertEqual(wf._prefer_agent(ctx, "codex"), "codex")

    def test_a_pending_task_follows_a_quota_update_made_during_the_run(self):
        path = self.wf_file(wf_task("a"), wf_task("b", ["a"]))
        real = wf._ask_completion

        def ask(tid, *a, **k):
            if tid == "a":
                self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "9", "--apply")
                self.cli("usage", "--authorize", "claude", "--apply")
            return True

        with mock.patch.object(wf, "_ask_completion", side_effect=ask):
            code, out = self.run_wf(path)
        self.assertEqual(code, 0, out)
        self.assertIn("note: b now goes to claude", out)

    def test_a_checker_retry_keeps_its_checker_role(self):
        B = wf.wfbudget
        eff = B.effective(B.PROFILES["balanced"], "protective")
        led = {"started": 1000.0, "launches": [{"role": "reviewer", "agent": "codex"}]}
        B.check_launch(eff, "protective", led, "reviewer", 1000.0, retry=True)
        with self.assertRaises(B.BudgetError):  # an implementer retry is still refused
            B.check_launch(eff, "protective", led, "implementer", 1000.0, retry=True)
        rec = B.record(led, "balanced", "reviewer", "codex", 1000.0, "r", retry=True)
        self.assertTrue(rec["launches"][-1]["retry"])
        self.assertEqual(rec["launches"][-1]["role"], "reviewer")

    def test_a_workflow_ledger_can_be_reset_by_the_name_usage_shows(self):
        path = self.wf_file(wf_task("a", provider="codex"))
        self.run_wf(path, answers="done\n")
        name = [ln.split(":")[0] for ln in self.cli("usage")[1].splitlines()
                if ln.startswith("wf-")][0]
        self.assertEqual(self.cli("usage", "--reset", name, "--apply")[0], 0)
        self.assertIn("launches: none recorded", self.cli("usage")[1])

    def test_the_budget_summary_comes_before_the_route_and_the_switch_note(self):
        out = self.cli("start", "22", "--kind", "fix", "--dry-run")[1]
        self.assertLess(out.index("profile:"), out.index("Route fix"))
        out = self.switch("--dry-run")[1]
        self.assertLess(out.index("profile:"), out.index("ownership:"))  # replaces the old preamble

    # ---- reviewer findings, round 3
    def repo_with_cap(self, name, cap):
        d = self.tmp / name
        d.mkdir()
        for argv in (["init", "-q"], ["config", "user.email", "t@t"], ["config", "user.name", "t"]):
            subprocess.run(["git", "-C", str(d), *argv], check=True)
        (d / "docs" / "agent").mkdir(parents=True)
        (d / "docs" / "agent" / "budget.json").write_text(
            '{"profiles": {"eco": {"max_launches": %d}}}' % cap)
        subprocess.run(["git", "-C", str(d), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(d), "commit", "-qm", "x"], check=True)
        return d

    def test_a_linked_checkout_uses_the_main_checkouts_budget(self):
        main = self.repo_with_cap("main", 1)
        linked = self.tmp / "linked"
        subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", "-b", "x", str(linked)],
                       check=True)
        (linked / "docs" / "agent" / "budget.json").unlink()  # absent in the linked checkout
        sel = f"path:{linked}"
        self.assertEqual(self.cli("review", "22", "codex", "--worktree", sel)[0], 0)
        code, out = self.cli("review", "22", "codex", "--worktree", sel)
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_launches: 1 (enforced)", out)

    def git_in(self, d, *argv):
        subprocess.run(["git", "-C", str(d), "-c", "user.email=t@t", "-c", "user.name=t",
                        "-c", "protocol.file.allow=always", *argv], check=True, capture_output=True)

    def cap_config(self, d, cap):
        (d / "docs" / "agent").mkdir(parents=True, exist_ok=True)
        (d / "docs" / "agent" / "budget.json").write_text(
            '{"profiles": {"eco": {"max_launches": %d}}}' % cap)
        self.git_in(d, "add", "-A")
        self.git_in(d, "commit", "-qm", "cfg")

    def assert_each_counts_alone(self, x, y, own_cap_for=None):
        sx, sy = f"path:{x}", f"path:{y}"
        self.assertNotEqual(wf._task_scope("22", x), wf._task_scope("22", y))
        env = dict(self.env, AW_BUDGET_CONFIG=str(self.tmp / "cap1.json"))
        (self.tmp / "cap1.json").write_text('{"profiles": {"eco": {"max_launches": 1}}}')
        self.assertEqual(self.cli("review", "22", "codex", "--worktree", sx, env=env)[0], 0)
        self.assertEqual(self.cli("review", "22", "codex", "--worktree", sy, env=env)[0], 0)
        code, out = self.cli("review", "22", "codex", "--worktree", sx, env=env)
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_launches: 1 (enforced)", out)

    def super_with_submodules(self):
        sup = self.tmp / "sup"
        sup.mkdir()
        self.git_in(sup, "init", "-q", "-b", "main")
        for n in ("a", "b"):
            src = self.tmp / f"src-{n}"
            src.mkdir()
            self.git_in(src, "init", "-q", "-b", "main")
            self.git_in(src, "commit", "-q", "--allow-empty", "-m", "s")
            self.git_in(sup, "submodule", "add", "-q", str(src), n)
        self.git_in(sup, "commit", "-qm", "mods")
        return sup, sup / "a", sup / "b"

    def test_submodules_have_separate_ledgers_and_configs(self):
        sup, a, b = self.super_with_submodules()
        self.assertEqual(len({wf._task_scope("22", d) for d in (sup, a, b)}), 3)
        self.assert_each_counts_alone(a, b)
        linked = self.tmp / "a-linked"
        self.git_in(a, "worktree", "add", "-q", "-b", "x", str(linked))
        self.assertEqual(wf._task_scope("22", linked), wf._task_scope("22", a))
        self.cap_config(sup, 5)
        self.cap_config(a, 1)
        for sel, want in ((a, "max_launches: 1 (enforced)"), (b, "max_launches: 6 (enforced)")):
            out = self.cli("review", "22", "codex", "--worktree", f"path:{sel}", "--dry-run")[1]
            self.assertIn(want, out)
        linked2 = self.tmp / "a-linked2"  # made after the config was committed
        self.git_in(a, "worktree", "add", "-q", "-b", "y", str(linked2))
        self.assertEqual(self.cli("review", "23", "codex", "--worktree", f"path:{a}")[0], 0)
        self.assertEqual(self.ledger_repos("23"), [str(a.resolve())])  # a checkout, never a git dir
        code, out = self.cli("review", "23", "codex", "--worktree", f"path:{linked2}")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_launches: 1 (enforced)", out)
        self.assertEqual(self.ledger_repos("23"), [str(a.resolve())])

    def ledger_repos(self, task="22"):
        d = self.tmp / "state" / "budget" / "ledgers"
        return [json.loads(f.read_text()).get("repo")
                for f in sorted(d.glob(wf.worktree_name(task) + "@*.json"))]

    def test_an_unreadable_checkout_is_a_refusal_not_the_git_directorys_config(self):
        gd = self.tmp / "gd"
        gd.mkdir()
        r = self.tmp / "r"
        r.mkdir()
        self.git_in(r, "init", "-q", "-b", "main", f"--separate-git-dir={gd / 's.git'}")
        self.git_in(r, "commit", "-q", "--allow-empty", "-m", "i")
        self.cap_config(r, 1)
        self.assertEqual(self.cli("review", "22", "codex", "--worktree", f"path:{r}")[0], 0)
        real = wf.subprocess.run

        def flaky(argv, *a, **kw):
            if "--show-toplevel" in argv:
                raise subprocess.TimeoutExpired(argv, 30)
            return real(argv, *a, **kw)
        with mock.patch.object(wf.subprocess, "run", flaky):
            code, out = self.cli("review", "22", "codex", "--worktree", f"path:{r}")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertEqual(self.launches(), 1)
        self.assertEqual(self.ledger_repos(), [str(r.resolve())])

    def test_a_bare_repository_uses_its_git_directory_as_the_checkout(self):
        bare = self.tmp / "bare.git"
        self.git_in(self.tmp, "init", "-q", "--bare", str(bare))
        self.assertEqual(wf._repo_checkout(bare), bare.resolve())

    def test_a_carriage_return_in_an_ordinary_path_keeps_its_old_ledger_name(self):
        import hashlib
        d = self.tmp / "plain\rcr"
        d.mkdir()
        self.git_in(d, "init", "-q", "-b", "main")
        old = str(d.resolve()).replace("\r", "\n")  # what git() normalized it to
        want = f"{wf.worktree_name('22')}@" + hashlib.sha256(old.encode()).hexdigest()[:8]
        self.assertEqual(wf._task_scope("22", d), want)
        self.assertEqual(wf._repo_checkout(d), d.resolve())  # the config and ctx use the true path

    def test_separate_git_dirs_have_separate_ledgers_and_configs(self):
        gd = self.tmp / "gd"
        gd.mkdir()
        r1, r2 = self.tmp / "r1", self.tmp / "r2"
        for n, r in (("r1", r1), ("r2", r2)):
            r.mkdir()
            self.git_in(r, "init", "-q", "-b", "main", f"--separate-git-dir={gd / (n + '.git')}")
            self.git_in(r, "commit", "-q", "--allow-empty", "-m", "i")
        self.assert_each_counts_alone(r1, r2)
        self.cap_config(r1, 1)
        out = self.cli("review", "22", "codex", "--worktree", f"path:{r1}", "--dry-run")[1]
        self.assertIn("max_launches: 1 (enforced)", out)
        out = self.cli("review", "22", "codex", "--worktree", f"path:{r2}", "--dry-run")[1]
        self.assertIn("max_launches: 6 (enforced)", out)

    def test_an_ordinary_repositorys_ledger_name_is_unchanged(self):
        import hashlib
        r = self.repo_with_cap("plain", 1)
        want = f"{wf.worktree_name('22')}@" + hashlib.sha256(str(r.resolve()).encode()).hexdigest()[:8]
        self.assertEqual(wf._task_scope("22", r), want)
        linked = self.tmp / "plain-linked"
        self.git_in(r, "worktree", "add", "-q", "-b", "x", str(linked))
        self.assertEqual(wf._task_scope("22", linked), want)
        ledger = self.tmp / "state" / "budget" / "ledgers" / (want + ".json")
        ledger.parent.mkdir(parents=True)
        ledger.write_text(json.dumps({"version": 1, "profile": "eco", "started": time.time(), "launches": [
            {"role": "reviewer", "agent": "codex", "task": "22", "at": time.time(), "profile": "eco"}]}))
        code, out = self.cli("review", "22", "codex", "--worktree", f"path:{r}")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_launches: 1 (enforced)", out)

    def test_outside_git_the_scope_tag_is_norepo(self):
        d = self.tmp / "nogit"
        d.mkdir()
        self.assertTrue(wf._task_scope("22", d).endswith("@norepo"))

    def test_a_workflow_aimed_at_another_repo_uses_that_repos_budget(self):
        other = self.repo_with_cap("other", 1)
        path = self.wf_file(wf_task("a", provider="codex"), wf_task("b", provider="codex"))
        code, out = self.cli("workflow", "plan", path, "--worktree", f"path:{other}")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_launches 1", out)

    def test_restore_locks_the_budget_file_it_writes(self):
        self.switch()
        self.cli("usage", "--reset", "22", "--apply")
        bid = [ln.split()[0] for ln in self.cli("backups")[1].splitlines() if "usage" in ln][-1]
        seen = []
        real = wf._locked

        def spy(path):
            seen.append(path.name)
            return real(path)

        with mock.patch.object(wf, "_locked", spy):
            self.assertEqual(self.cli("restore", bid, "--apply")[0], 0)
        self.assertTrue(any(n.startswith("issue-22@") for n in seen), seen)

    def run_two_step(self, hook):
        path = self.wf_file(wf_task("a"), wf_task("b", ["a"]))

        def ask(tid, *a, **k):
            if tid == "a":
                hook()
            return True

        with mock.patch.object(wf, "_ask_completion", side_effect=ask):
            return self.run_wf(path)

    def test_protective_mode_set_mid_run_stops_the_next_implementer(self):
        code, out = self.run_two_step(
            lambda: self.cli("usage", "--set-mode", "protective", "--apply"))
        self.assertIn("b: budget refused the launch: mode protective", out)
        self.assertEqual(self.launches(), 1)

    def test_a_refreshed_route_never_picks_a_provider_the_host_lacks(self):
        self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "9", "--apply")
        self.cli("usage", "--authorize", "claude", "--apply")
        with mock.patch.object(wf, "_orca_installed", return_value={"claude"}):
            code, out = self.run_two_step(
                lambda: self.cli("usage", "--clear-quota", "codex", "--apply"))
        self.assertEqual(code, 0, out)
        # codex is the routed default but not installed: b is routed to claude from the start
        self.assertNotIn("--agent codex", out)
        self.assertIn("--worktree name:b --agent claude", out)

    def test_a_refunded_first_launch_leaves_no_profile_behind(self):
        orca = (self.bin / "orca").read_text()
        (self.bin / "orca").write_text("not a program\n")
        self.assertEqual(self.switch()[0], wf.REFUSED)
        (self.bin / "orca").write_text(orca)
        code, out = self.switch("--profile", "balanced")
        self.assertEqual(code, 0, out)  # not an escalation: nothing was ever launched

    def test_a_ledger_entry_with_a_non_string_role_is_refused(self):
        with self.assertRaises(wf.wfbudget.BudgetError):
            wf.wfbudget.check_ledger({"launches": [{"role": []}]})

    def test_usage_shows_each_ledgers_own_cap_and_names_a_foreign_repo(self):
        other = self.repo_with_cap("other2", 1)
        self.assertEqual(self.cli("review", "22", "codex", "--worktree", f"path:{other}")[0], 0)
        out = self.cli("usage")[1]
        self.assertIn("1/1 launches (enforced)", out)
        self.assertIn(f"(repo {other.resolve()})", out)

    def test_usage_files_follow_the_umask(self):
        old = os.umask(0o077)
        try:
            self.cli("usage", "--set-mode", "protective", "--apply")
        finally:
            os.umask(old)
        mode = (self.tmp / "state" / "budget" / "usage.json").stat().st_mode & 0o777
        self.assertEqual(mode, 0o600)

    # ---- reviewer findings, round 4
    def test_a_name_selector_uses_the_budget_of_the_repo_orca_resolves_it_to(self):
        other = self.repo_with_cap("other3", 1)
        orca = (self.bin / "orca").read_text()
        (self.bin / "orca").write_text(orca.replace(
            SHOW_OK, '[ "$2" = show ] && { echo \'{"result": {"worktree": '
            '{"path": "%s"}}}\'; exit 0; }' % other))
        self.assertEqual(self.cli("review", "22", "codex", "--worktree", "name:x")[0], 0)
        code, out = self.cli("review", "22", "codex", "--worktree", "name:x")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_launches 1", out)

    def test_a_ci_wait_does_not_outlive_a_lowered_cap(self):
        self.assertEqual(self.cli("review", "22", "codex")[0], 0)
        cfg = self.tmp / "cap.json"

        def wait(*a, **k):
            cfg.write_text('{"profiles": {"eco": {"max_launches": 1}}}')
            self.env["AW_BUDGET_CONFIG"] = str(cfg)
            return "abc123"

        with mock.patch.object(wf, "wait_for_ci", wait):
            code, out = self.cli("review", "22", "codex", "--after-ci", "--pr", "7")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertEqual(self.launches(), 1)

    def test_a_lowered_concurrency_limit_applies_to_the_next_batch(self):
        self.in_tmp()
        self.env["AW_PROFILE"] = "balanced"
        path = self.wf_file(wf_task("a"), wf_task("b", ["a"]), wf_task("c", ["a"]))
        cfg = self.tmp / "conc.json"
        asked = []

        def ask(tid, *a, **k):
            asked.append((tid, self.launches()))
            if tid == "a":
                cfg.write_text('{"profiles": {"balanced": {"concurrency": 1}}}')
                self.env["AW_BUDGET_CONFIG"] = str(cfg)
            return True

        with mock.patch.object(wf, "_ask_completion", side_effect=ask):
            self.run_wf(path)
        self.assertEqual(asked[1], ("b", 2), asked)  # b launched alone; c waited for b's answer

    def test_a_dry_run_restore_writes_no_lock_file(self):
        self.switch()
        self.cli("usage", "--reset", "22", "--apply")
        bid = [ln.split()[0] for ln in self.cli("backups")[1].splitlines() if "usage" in ln][-1]
        for f in (self.tmp / "state" / "budget" / "ledgers").glob("*.lock"):
            f.unlink()
        self.cli("restore", bid)
        self.assertEqual(list((self.tmp / "state" / "budget" / "ledgers").glob("*.lock")), [])

    def test_a_refunded_launch_restores_the_earlier_profile(self):
        self.assertEqual(self.switch("--profile", "balanced")[0], 0)
        orca = (self.bin / "orca").read_text()
        (self.bin / "orca").write_text("not a program\n")
        self.assertEqual(self.switch("--profile", "eco")[0], wf.REFUSED)
        (self.bin / "orca").write_text(orca)
        self.assertEqual(self.switch("--profile", "balanced")[0], 0)  # not an escalation

    def test_a_workflow_with_orca_gone_gives_the_slot_back(self):
        err = None
        try:
            wf._launch_task({"cmd": ["orca", "agent", "launch"]}, dict(self.env, PATH="/nonexistent"))
        except wf.wfgraph.providers.LaunchError as exc:
            err = exc
        self.assertTrue(getattr(err, "not_started", False))

    def test_ledger_fields_of_the_wrong_type_are_refusals_not_tracebacks(self):
        self.switch()
        led = next((self.tmp / "state" / "budget" / "ledgers").glob("issue-22@*.json"))
        for field in ({"profile": []}, {"limits": ["oops"]}):
            doc = json.loads(led.read_text())
            led.write_text(json.dumps({**doc, **field}))
            self.assertEqual(self.switch()[0], wf.REFUSED)
            self.assertEqual(self.cli("usage", "--task", "22")[0], wf.REFUSED)
            led.write_text(json.dumps(doc))

    def test_usage_notes_a_cap_that_a_mode_change_moved(self):
        self.switch()
        self.cli("usage", "--set-mode", "economic", "--apply")
        out = self.cli("usage")[1]
        self.assertIn("1/6 launches (cap recorded at the last launch, under mode normal; "
                      "the mode is now economic)", out)

    def test_a_reservation_keeps_a_private_ledger_private(self):
        self.switch()
        led = next((self.tmp / "state" / "budget" / "ledgers").glob("issue-22@*.json"))
        led.chmod(0o600)
        old = os.umask(0o022)
        try:
            self.switch()
        finally:
            os.umask(old)
        self.assertEqual(led.stat().st_mode & 0o777, 0o600)

    # ---- reviewer findings, round 5
    def show_fake(self, path, first_fails=False):
        """Replace the fake orca's `worktree show` answer; count the calls in show.count."""
        count = self.tmp / "show.count"
        orca = (self.bin / "orca").read_text()
        reply = ('echo x >> "%s"; ' % count) + (
            '[ "$(wc -l < "%s")" -le 1 ] && exit 1; ' % count if first_fails else "") + (
            'echo \'{"result": {"worktree": {"path": "%s"}}}\'; exit 0' % path)
        (self.bin / "orca").write_text(orca.replace(SHOW_OK, '[ "$2" = show ] && { %s; }' % reply))
        return count

    def test_one_review_looks_up_its_worktree_once(self):
        other = self.repo_with_cap("other4", 1)
        count = self.show_fake(other, first_fails=True)
        self.cli("review", "22", "codex", "--worktree", "name:x")
        self.assertEqual(len(count.read_text().splitlines()), 1)

    def test_a_workflow_without_worktree_uses_the_budget_of_its_tasks_repo(self):
        other = self.repo_with_cap("other5", 1)
        self.show_fake(other)
        path = self.wf_file(wf_task("a", provider="codex"), wf_task("b", provider="codex"))
        code, out = self.cli("workflow", "plan", path)
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("max_launches 1", out)

    def test_a_refund_keeps_the_profile_of_the_last_remaining_launch(self):
        scope = "t@x"
        bal = wf._budget_ctx(types.SimpleNamespace(profile="balanced"), self.env, self.home)
        eco = wf._budget_ctx(types.SimpleNamespace(profile="eco"), self.env, self.home)
        path = wf._scope_file(self.home, self.env, scope)
        wf._budget_check(bal, scope, "implementer", "codex", "1", record=True)
        first = wf._read_budget_json(path, "l")["launches"][-1]
        wf._budget_check(eco, scope, "implementer", "codex", "2", record=True)
        second = wf._read_budget_json(path, "l")["launches"][-1]
        wf._budget_release(bal, scope, first)  # not the last launch: the ledger stays eco
        led = wf._read_budget_json(path, "l")
        self.assertEqual((led["profile"], len(led["launches"])), ("eco", 1))
        wf._budget_check(eco, scope, "implementer", "codex", "3", record=True)
        wf._budget_release(eco, scope, wf._read_budget_json(path, "l")["launches"][-1])
        self.assertEqual(wf._read_budget_json(path, "l")["profile"], "eco")
        wf._budget_release(eco, scope, second)  # nothing left: no ledger
        self.assertFalse(path.exists())

    def test_an_unresolvable_name_selector_is_refused_on_a_real_launch_only(self):
        orca = (self.bin / "orca").read_text()
        (self.bin / "orca").write_text(orca.replace(SHOW_OK, '[ "$2" = show ] && exit 1;'))
        code, out = self.cli("review", "22", "codex", "--worktree", "name:x")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("orca cannot find the worktree name:x", out)
        self.assertEqual(self.launches(), 0)
        self.assertEqual(self.cli("review", "22", "codex", "--worktree", "name:x", "--dry-run")[0],
                         wf.OK)

    def test_a_refund_on_a_legacy_ledger_keeps_its_profile(self):
        scope = "t@x"
        eco = wf._budget_ctx(types.SimpleNamespace(profile="eco"), self.env, self.home)
        bal = wf._budget_ctx(types.SimpleNamespace(profile="balanced", approve_escalation=True),
                             self.env, self.home)
        bal["approve"] = True
        path = wf._scope_file(self.home, self.env, scope)
        wf._budget_check(eco, scope, "implementer", "codex", "1", record=True)
        led = wf._read_budget_json(path, "l")
        for e in led["launches"]:  # a ledger from before launches carried their own profile
            for k in ("profile", "limits", "mode"):
                e.pop(k, None)
        wf._write_budget_json(path, led)
        wf._budget_check(bal, scope, "implementer", "codex", "2", record=True)
        wf._budget_release(bal, scope, wf._read_budget_json(path, "l")["launches"][-1])
        self.assertEqual(wf._read_budget_json(path, "l")["profile"], "eco")

    def test_a_worktree_orca_finds_but_git_cannot_is_refused_on_a_real_launch(self):
        notrepo = self.tmp / "notrepo"
        notrepo.mkdir()
        self.show_fake(notrepo)
        code, out = self.cli("review", "22", "codex", "--worktree", "name:x")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("its repository cannot be found", out)

    def test_the_last_refund_restores_the_earlier_launchs_profile(self):
        scope = "t@x"
        bal = wf._budget_ctx(types.SimpleNamespace(profile="balanced"), self.env, self.home)
        eco = wf._budget_ctx(types.SimpleNamespace(profile="eco"), self.env, self.home)
        path = wf._scope_file(self.home, self.env, scope)
        wf._budget_check(bal, scope, "implementer", "codex", "1", record=True)
        wf._budget_check(eco, scope, "implementer", "codex", "2", record=True)
        wf._budget_release(eco, scope, wf._read_budget_json(path, "l")["launches"][-1])
        self.assertEqual(wf._read_budget_json(path, "l")["profile"], "balanced")

    def test_a_launch_that_lowers_the_concurrency_holds_back_the_next_task(self):
        self.in_tmp()
        self.env["AW_PROFILE"] = "balanced"
        path = self.wf_file(wf_task("a"), wf_task("b"))
        cfg = self.tmp / "conc2.json"
        real, seen = wf._launch_task, []

        def launch(ln, env):
            got = real(ln, env)
            if not seen:
                cfg.write_text('{"profiles": {"balanced": {"concurrency": 1}}}')
                self.env["AW_BUDGET_CONFIG"] = str(cfg)
            return got

        def ask(tid, *a, **k):
            seen.append((tid, self.launches()))
            return True

        with mock.patch.object(wf, "_launch_task", launch), \
                mock.patch.object(wf, "_ask_completion", side_effect=ask):
            self.run_wf(path)
        self.assertEqual(seen[0], ("a", 1), seen)
        self.assertEqual(self.launches(), 2)  # b still launched, after a finished

    def test_a_ci_wait_that_changes_the_cap_prints_the_new_one(self):
        cfg = self.tmp / "cap2.json"

        def wait(*a, **k):
            cfg.write_text('{"profiles": {"eco": {"max_launches": 2}}}')
            self.env["AW_BUDGET_CONFIG"] = str(cfg)
            return "abc123"

        with mock.patch.object(wf, "wait_for_ci", wait):
            code, out = self.cli("review", "22", "codex", "--after-ci", "--pr", "7")
        self.assertEqual(code, 0, out)
        self.assertIn("max_launches: 2 (enforced)", out)

    def test_a_foreign_ledger_recorded_under_another_mode_is_not_called_enforced(self):
        other = self.repo_with_cap("other6", 6)
        self.cli("review", "22", "codex", "--worktree", f"path:{other}")
        self.cli("usage", "--set-mode", "economic", "--apply")
        out = self.cli("usage")[1]
        self.assertIn("1/6 launches (cap recorded at the last launch", out)

    def test_an_oversized_started_time_is_a_refusal(self):
        self.switch()
        led = next((self.tmp / "state" / "budget" / "ledgers").glob("issue-22@*.json"))
        led.write_text(led.read_text().replace('"started":', '"started": %s, "x":' % (10 ** 400)))
        self.assertEqual(self.switch()[0], wf.REFUSED)
        self.assertEqual(self.cli("usage", "--task", "22")[0], wf.REFUSED)

    def test_the_budget_summary_precedes_the_missing_grilling_note(self):
        out = self.cli("start", "22", "codex", "--grill", "--dry-run")[1]
        if "no grilling skill" in out:
            self.assertLess(out.index("profile:"), out.index("no grilling skill"))

    def test_the_budget_summary_precedes_the_ci_wait_and_routing_notes(self):
        out = self.cli("review", "22", "codex", "--after-ci", "--pr", "7", "--dry-run")[1]
        self.assertLess(out.index("profile:"), out.index("$ gh pr view"))
        self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "9", "--apply")
        self.cli("usage", "--authorize", "claude", "--apply")
        out = self.cli("start", "22", "--kind", "fix", "--dry-run")[1]
        self.assertLess(out.index("profile:"), out.index("note: advisory quota"))

    # ---- reviewer findings, round 1
    def test_concurrent_launches_cannot_both_take_the_last_slot(self):
        ctx = wf._budget_ctx(types.SimpleNamespace(), self.env, self.home)
        scope = "race@x"
        results = []

        def go(i):
            try:
                wf._budget_check(ctx, scope, "implementer", "codex", f"t{i}", record=True)
                results.append(True)
            except wf.wfbudget.BudgetError:
                results.append(False)
        threads = [threading.Thread(target=go, args=(i,)) for i in range(12)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(results.count(True), 6)  # eco cap, never more

    def test_usage_changes_replace_existing_entries(self):
        for used in ("9", "1"):
            self.cli("usage", "--quota", "codex", "--limit", "10", "--used", used, "--apply")
        self.assertIn("quota 1/10 used (soft", self.cli("usage")[1])
        self.cli("usage", "--authorize", "claude", "--apply")
        self.cli("usage", "--authorize", "gemini", "--apply")
        self.assertIn("authorized providers: claude, gemini", self.cli("usage")[1])
        self.cli("usage", "--clear-quota", "codex", "--apply")
        self.assertNotIn("quota 1/10 used", self.cli("usage")[1])

    def test_ledgers_are_per_repository_and_start_reads_the_target_repos_config(self):
        a, b = self.tmp / "a", self.tmp / "b"
        for d in (a, b):
            d.mkdir()
            subprocess.run(["git", "init", "-q", str(d)], check=True)
        self.assertNotEqual(wf._task_scope("22", a), wf._task_scope("22", b))
        (b / "docs" / "agent").mkdir(parents=True)
        (b / "docs" / "agent" / "budget.json").write_text('{"profiles": {"eco": {"max_launches": 1}}}')
        code, out = self.cli("start", "22", "codex", "--repo", str(b), "--dry-run")
        self.assertIn("max_launches: 1 (enforced)", out)

    def test_reset_makes_a_backup(self):
        self.switch()
        code, out = self.cli("usage", "--reset", "22", "--apply")
        self.assertEqual(code, 0, out)
        self.assertIn("backup:", out)
        self.assertIn("usage --reset 22", self.cli("backups")[1])
        self.assertIn("launches: none recorded", self.cli("usage")[1])

    def test_a_launch_that_never_reaches_orca_is_not_counted(self):
        bare = dict(self.env, PATH=str(self.tmp / "empty"))
        for _ in range(8):
            code, out = self.cli("switch", "22", "codex", env=bare)
            self.assertEqual(code, wf.REFUSED)
            self.assertNotIn("budget:", out)
        self.assertEqual(self.switch()[0], 0)

    def test_malformed_budget_files_are_refusals(self):
        cfg = self.tmp / "b.json"
        cfg.write_text('{"profiles": [1]}')
        self.assertEqual(self.cli("usage", env=dict(self.env, AW_BUDGET_CONFIG=str(cfg)))[0], wf.REFUSED)
        usage = self.tmp / "state" / "budget" / "usage.json"
        usage.parent.mkdir(parents=True)
        for bad in ('{"providers": []}', '{"providers": {"codex": 1}}', '{"authorized": [1]}',
                    '{"mode": "x"}'):
            usage.write_text(bad)
            self.assertEqual(self.cli("usage")[0], wf.REFUSED, bad)

    def test_reserve_preflight_runs_checkers_last(self):
        self.cli("usage", "--set-mode", "reserve", "--apply")
        tasks = [wf_task(f"w{i}", provider="codex") for i in range(5)]
        tasks.append(wf_task("a-review", [t["id"] for t in tasks], role="reviewer", provider="codex"))
        code, out = self.cli("workflow", "plan", self.wf_file(*tasks))
        self.assertEqual(code, 0, out)

    def test_pinned_model_keeps_its_provider(self):
        self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "9", "--authorize",
                 "claude", "--apply")
        code, out = self.cli("start", "fix-1", "--kind", "fix", "x", "--model", "gpt-6.2-sol",
                             "--dry-run")
        self.assertIn("--agent codex", out)
        self.assertIn("pins a model", out)
        code, out = self.cli("workflow", "plan", self.wf_file(wf_task("a", model="gpt-6.2-sol")),
                             "--profile", "eco")
        self.assertIn("--agent codex", out)

    def test_reconciler_role_is_a_valid_workflow_task(self):
        self.cli("usage", "--set-mode", "protective", "--apply")
        code, out = self.cli("workflow", "plan", self.wf_file(wf_task("r", role="reconciler",
                                                                      provider="codex")))
        self.assertEqual(code, 0, out)

    def test_usage_shows_each_ledgers_own_cap(self):
        self.switch("--profile", "deep")
        self.assertIn("issue-22: 1/24 launches (enforced), profile deep", self.cli("usage", "--task", "22")[1])


class ReportTests(Base):
    def ledger(self, name, profile, roles):
        d = self.tmp / "state" / "budget" / "ledgers"
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(json.dumps({"version": 1, "profile": profile, "repo": "/secret/repo",
            "launches": [{"role": r, "agent": "codex", "task": "SECRET-7", "at": 1.0} for r in roles]}))

    def test_no_data_prints_not_measured_and_no_saving_claim(self):
        code, out = self.cli("report")
        self.assertEqual(code, 0, out)
        self.assertIn("no launches recorded", out)
        for what in ("tokens", "cost", "elapsed time", "single-agent baseline"):
            self.assertIn(f"{what}: not measured", out)
        self.assertNotRegex(out, r"sav(e|ing)s? of|% (fewer|cheaper|less)")

    def test_counts_per_profile_without_identifiers(self):
        self.ledger("issue-1@a.json", "eco", ["implementer", "reviewer"])
        self.ledger("issue-2@a.json", "deep", ["planner"])
        (self.tmp / "state" / "budget" / "ledgers" / "bad.json").write_text("{nope")
        code, out = self.cli("report")
        self.assertEqual(code, 0, out)
        self.assertIn("eco: 1 task(s), 2 launch(es); implementer 1, reviewer 1", out)
        self.assertIn("deep: 1 task(s), 1 launch(es); planner 1", out)
        self.assertIn("1 ledger(s) unreadable", out)
        self.assertNotIn("SECRET", out)
        self.assertNotIn("/secret", out)

    def test_launches_count_under_the_profile_each_ran_with(self):
        d = self.tmp / "state" / "budget" / "ledgers"
        d.mkdir(parents=True)
        (d / "issue-3@a.json").write_text(json.dumps({"profile": "deep", "launches": [
            {"role": "implementer", "agent": "codex", "profile": "eco"},
            {"role": "reviewer", "agent": "codex", "profile": "deep"},
            {"role": "reviewer", "agent": "codex"}]}))  # legacy entry: the ledger's profile
        _, out = self.cli("report")
        self.assertIn("eco: 1 task(s), 1 launch(es); implementer 1", out)
        self.assertIn("deep: 1 task(s), 2 launch(es); reviewer 2", out)

    def test_unknown_labels_never_print(self):
        d = self.tmp / "state" / "budget" / "ledgers"
        d.mkdir(parents=True)
        (d / "issue-4@a.json").write_text(json.dumps({"profile": "/p/rofile", "launches": [
            {"role": "/synthetic/private/path", "agent": "tok-SECRET", "profile": "/p/rofile"}]}))
        _, out = self.cli("report")
        self.assertIn("other 1", out)
        self.assertNotIn("/synthetic", out)
        self.assertNotIn("SECRET", out)
        self.assertNotIn("/p/rofile", out)

    def test_writes_nothing(self):
        self.ledger("issue-1@a.json", "eco", ["reviewer"])
        before = sorted(p.name for p in (self.tmp / "state").rglob("*"))
        self.cli("report")
        self.assertEqual(before, sorted(p.name for p in (self.tmp / "state").rglob("*")))


class RunControlTests(ProviderAdapterTests):
    """Pause, resume, cancel and failure handling of a durable run (#50), against a fake orca."""

    def two(self, **kw):
        return self.write(wf_data(wf_task("a", provider="codex", **kw),
                                  wf_task("b", ["a"], provider="codex"),
                                  wf_task("c", ["b"], provider="codex")))

    def doc(self):
        return json.loads(self.state_file().read_text())

    def go(self, argv, answers=""):
        with mock.patch.object(sys, "stdin", io.StringIO(answers)):
            return self.cli("workflow", *argv)

    # ---- pause, resume, cancel on a stopped run
    def test_pause_is_idempotent_and_blocks_run_until_resume(self):
        self.in_tmp()
        path = self.two()
        self.run_apply(path, "done\n")  # a done; input ends while b runs
        code, out = self.go(["pause", path])
        self.assertEqual(code, wf.CHANGES, out)  # dry run
        self.assertIn("Dry run", out)
        self.assertNotIn("control", self.doc())
        self.assertEqual(self.go(["pause", path, "--apply", "--reason", "lunch"])[0], 0)
        self.assertEqual(self.doc()["control"], {"state": "paused", "reason": "lunch"})
        code, out = self.go(["pause", path, "--apply"])
        self.assertEqual((code, out), (0, "run already paused\n"))
        self.assertIn("run is paused: lunch", self.cli("workflow", "status", path)[1])
        for argv in (["run", path, "--apply"], ["run", path, "--apply", "--resume"]):
            code, out = self.go(argv)
            self.assertEqual(code, wf.REFUSED, out)
            self.assertIn("paused", out)
        self.assertEqual(len(self.launches()), 2)
        code, out = self.go(["resume", path], "")  # dry run: changes nothing
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("paused", self.doc()["control"]["state"])
        code, out = self.go(["resume", path, "--apply"], "done\ndone\n")
        self.assertEqual(code, 0, out)
        self.assertNotIn("control", self.doc())
        self.assertEqual(len(self.launches()), 3)  # b was settled, c launched: nothing twice

    def test_pausing_a_finished_run_is_refused(self):
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.run_apply(path, "done\n")
        code, out = self.go(["pause", path, "--apply"])
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("nothing left to run", out)
        code, out = self.go(["cancel", path, "--apply"])
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("nothing to cancel", out)
        self.assertEqual(self.go(["pause", self.write(wf_data(wf_task("z"))), "--apply"])[0],
                         wf.REFUSED)  # no run state

    def test_cancel_keeps_a_running_task_and_refuses_resume(self):
        self.in_tmp()
        path = self.two()
        self.run_apply(path, "done\n")  # a done, b running, c pending
        code, out = self.go(["cancel", path, "--apply"])
        self.assertEqual(code, 0, out)
        self.assertIn("still running", out)
        self.assertEqual({t: v["status"] for t, v in self.doc()["tasks"].items()},
                         {"a": "completed", "b": "running", "c": "cancelled"})
        self.assertEqual(self.go(["cancel", path, "--apply"])[1], "run already cancelled\n")
        code, out = self.go(["pause", path, "--apply"])
        self.assertEqual(code, wf.REFUSED, out)
        for argv in (["run", path, "--apply", "--resume"], ["resume", path, "--apply"]):
            code, out = self.go(argv)
            self.assertEqual(code, wf.REFUSED, out)
            self.assertIn("cancelled", out)
        code, out = self.go(["run", path, "--apply"])  # an agent may be behind b
        self.assertEqual(code, wf.REFUSED, out)
        self.assertEqual(len(self.launches()), 2)

    def test_a_cancelled_run_with_nothing_running_can_start_over(self):
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", ["a"], provider="codex")))
        self.run_apply(path, "failed\n")  # a failed (no retry left), b blocked
        self.go(["cancel", path, "--apply"])
        self.assertEqual(self.doc()["tasks"]["b"]["status"], "cancelled")
        self.assertEqual(self.go(["run", path, "--apply"], "done\ndone\n")[0], 0)
        self.assertNotIn("control", self.doc())

    # ---- a live runner is asked through the control file
    def test_live_pause_stops_after_the_task_in_flight_and_resume_continues(self):
        self.in_tmp()
        path = self.two()
        seen = []

        def ask(tid, *a, **k):
            if tid == "a":
                seen.append(self.go(["pause", path, "--apply", "--reason", "meeting"]))
            return True

        with mock.patch.object(wf, "_ask_completion", side_effect=ask):
            code, out = self.run_apply(path, "")
        self.assertEqual(seen[0][0], 0, seen)
        self.assertIn("a runner is live", seen[0][1])
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("run paused (meeting)", out)
        self.assertEqual(len(self.launches()), 1)  # b never launched
        doc = self.doc()
        self.assertEqual(doc["tasks"]["a"]["status"], "completed")
        self.assertEqual(doc["tasks"]["b"]["status"], "pending")
        self.assertEqual(doc["control"]["state"], "paused")
        self.assertFalse((self.state_file().parent / "control.json").exists())
        code, out = self.go(["resume", path, "--apply"], "done\ndone\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.launches()), 3)

    def test_live_cancel_cancels_what_has_not_started(self):
        self.in_tmp()
        path = self.two()

        def ask(tid, *a, **k):
            self.go(["cancel", path, "--apply"])
            return True

        with mock.patch.object(wf, "_ask_completion", side_effect=ask):
            code, out = self.run_apply(path, "")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("run cancelled: 2 task(s) cancelled", out)
        self.assertEqual({t: v["status"] for t, v in self.doc()["tasks"].items()},
                         {"a": "completed", "b": "cancelled", "c": "cancelled"})
        self.assertEqual(len(self.launches()), 1)

    def test_a_request_left_by_a_crashed_runner_is_applied_by_the_next_command(self):
        self.in_tmp()
        path = self.two()
        self.run_apply(path, "done\n")
        R = wf.wfgraph.runstore
        store = R.RunStore(self.tmp / "state" / "runs", R.run_id(Path(path)), wf.atomic_write)
        store.request("cancel", "left behind")
        self.assertIn("a cancel request is waiting", self.cli("workflow", "status", path)[1])
        code, out = self.go(["run", path, "--apply", "--resume"])
        self.assertEqual(code, wf.REFUSED, out)
        self.assertEqual(self.doc()["control"]["state"], "cancelled")
        self.assertFalse(store.control_path.exists())

    def test_runstore_control_rules(self):
        R = wf.wfgraph.runstore
        store = R.RunStore(self.tmp / "runs", "r", wf.atomic_write)
        doc = {"version": 1, "tasks": {"a": {"status": "pending", "attempts": 0}}}
        store.request("cancel", "x")
        store.request("pause", "y")  # a cancel is never downgraded
        self.assertEqual(store.peek_request(), {"request": "cancel", "reason": "x"})
        store.control_path.write_text("{not json")  # unreadable: safest reading is a cancel
        self.assertEqual(store.peek_request()["request"], "cancel")
        self.assertEqual(store.take_request(doc), "cancel")
        self.assertEqual(doc["tasks"]["a"]["status"], "cancelled")
        self.assertFalse(store.control_path.exists())
        store.request("pause")  # moot after a cancel
        self.assertIsNone(store.take_request(doc))
        self.assertEqual(doc["control"]["state"], "cancelled")
        store.record(doc, {"a": "pending"}, {"a": 0})  # the scheduler cannot undo a cancel
        self.assertEqual(doc["tasks"]["a"]["status"], "cancelled")

    # ---- failures
    def test_agent_failure_retries_are_bounded_and_the_reason_is_kept(self):
        path = self.write(wf_data(wf_task("a", provider="codex", retry={"max_attempts": 2})))
        self.env["AW_PROFILE"] = "deep"
        code, out = self.run_apply(path, "failed\nfailed\n")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertEqual(len(self.launches()), 2)
        self.assertEqual(self.doc()["tasks"]["a"]["failure"], "the agent reported failed")
        self.assertIn("last failure: the agent reported failed", self.cli("workflow", "status", path)[1])

    def test_a_task_past_its_time_limit_fails_without_a_retry_and_holds_its_worktree(self):
        path = self.write(wf_data(wf_task("a", provider="codex", budget={"max_minutes": 1},
                                          retry={"max_attempts": 3}),
                                  wf_task("b", ["a"], provider="codex")))
        self.env["AW_PROFILE"] = "deep"
        with mock.patch.object(wf, "_ask_completion", side_effect=wf.AnswerTimeout()):
            code, out = self.run_apply(path, "")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("no answer within 1 minute(s)", out)
        self.assertEqual(len(self.launches()), 1)  # an agent may still run: no second launch
        doc = self.doc()
        self.assertEqual((doc["tasks"]["a"]["status"], doc["tasks"]["b"]["status"]), ("failed", "blocked"))
        self.assertEqual(doc["tasks"]["a"]["failure"], "timed out after 1 minute(s)")

    def test_read_line_times_out_without_losing_a_late_line(self):
        r, w = os.pipe()
        self.addCleanup(lambda: [os.close(fd) for fd in (w,) if fd >= 0])
        with os.fdopen(r) as stream, mock.patch.object(sys, "stdin", stream):
            with self.assertRaises(wf.AnswerTimeout):
                wf._read_line(0.05)
            os.write(w, b"done\n")
            self.assertEqual(wf._read_line(5), "done\n")
            os.close(w)
            w = -1
            self.assertEqual(wf._read_line(5), "")
            self.assertEqual(wf._read_line(5), "")  # end of input stays end of input
        wf._READER = None

    def test_five_unrecognised_answers_count_as_failed(self):
        path = self.write(wf_data(wf_task("a", provider="codex")))
        code, out = self.run_apply(path, "maybe\n" * 5)
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("5 answers that were neither", out)
        self.assertEqual(self.doc()["tasks"]["a"]["status"], "failed")

    # ---- round-1 review of #50
    def test_a_dry_run_pause_leaves_a_queued_cancel_alone(self):
        self.in_tmp()
        path = self.two()
        self.run_apply(path, "done\n")  # a done; input ends while b runs
        store = wf._control_store(types.SimpleNamespace(file=path), Path(self.env["HOME"]), self.env)
        store.request("cancel", "stop")
        code, out = self.go(["pause", path])
        self.assertNotEqual(self.doc().get("control", {}).get("state"), "cancelled", out)
        self.assertTrue(store.control_path.exists())

    def test_a_request_waits_for_the_mailbox_lock(self):
        self.in_tmp()
        path = self.two()
        self.run_apply(path, "done\n")
        store = wf._control_store(types.SimpleNamespace(file=path), Path(self.env["HOME"]), self.env)
        with store._mailbox():
            t = threading.Thread(target=store.request, args=("cancel", ""))
            t.start()
            t.join(0.3)
            self.assertTrue(t.is_alive())  # blocked while the runner folds a request in
            self.assertFalse(store.control_path.exists())
        t.join(5)
        self.assertEqual(store.peek_request()["request"], "cancel")

    def test_resume_verifies_a_recovered_agent_in_the_checkout_it_was_launched_in(self):
        self.in_tmp()
        a, _ = self.git_repo("ckA")
        b, _ = self.git_repo("ckB")
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.env["AW_PROFILE"] = "deep"
        self.run_apply(path, "", None, "--worktree", f"path:{a}")
        seen = []
        def fake(task, commit, selector, env, peers=None):
            seen.append(selector)
            return {"ok": True, "commit": None, "checks": [], "reasons": []}
        with mock.patch.object(wf, "_verify_done", side_effect=fake):
            self.resume(path, "done\n", "--worktree", f"path:{b}")
        self.assertEqual(seen, [f"path:{a}"])

    def test_a_vanished_worktree_fails_verification_even_without_checks(self):
        res = wf._verify_done({"id": "a"}, None, f"path:{self.tmp}/gone", self.env)
        self.assertFalse(res["ok"])
        self.assertIn("not found", res["reasons"][0])

    def test_a_timed_out_task_stops_the_run_and_a_late_reply_settles_no_other_task(self):
        self.in_tmp()
        self.linked_checkouts()
        path = self.write(wf_data(wf_task("a", provider="codex", budget={"max_minutes": 1}),
                                  wf_task("b", provider="codex")))
        self.env["AW_PROFILE"] = "deep"
        with mock.patch.object(wf, "_ask_completion", side_effect=[wf.AnswerTimeout(), True]):
            code, out = self.run_apply(path, "", None, "--concurrency", "2")
        self.assertIn("late", out)
        doc = self.doc()
        self.assertEqual((doc["tasks"]["a"]["status"], doc["tasks"]["b"]["status"]), ("failed", "running"))

    def test_resume_keeps_the_worktree_of_a_timed_out_task_held(self):
        self.in_tmp()
        d, _ = self.git_repo("shared")
        path = self.write(wf_data(wf_task("a", provider="codex", budget={"max_minutes": 1}),
                                  wf_task("b", provider="codex")))
        self.env["AW_PROFILE"] = "deep"
        with mock.patch.object(wf, "_ask_completion", side_effect=wf.AnswerTimeout()):
            self.run_apply(path, "", None, "--worktree", f"path:{d}", "--concurrency", "1")
        self.assertEqual(len(self.launches()), 1)
        code, out = self.resume(path, "", "--worktree", f"path:{d}", "--concurrency", "1")
        self.assertEqual(len(self.launches()), 1, out)  # b never shares a's possibly busy checkout

    def test_unrecognised_answers_never_start_a_duplicate_agent(self):
        path = self.write(wf_data(wf_task("a", provider="codex", retry={"max_attempts": 2})))
        self.env["AW_PROFILE"] = "deep"
        code, out = self.run_apply(path, "maybe\n" * 5)
        self.assertEqual(len(self.launches()), 1, out)
        self.assertEqual(self.doc()["tasks"]["a"]["failure"], "no valid answer")

    def test_an_interrupt_right_after_the_quota_pause_leaves_no_phantom_launch(self):
        self.in_tmp()
        path = self.two()
        self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "10", "--apply")
        real = wf.wfgraph.runstore.RunStore.save
        def save(store, doc):
            real(store, doc)
            if doc.get("control", {}).get("state") == "paused":
                raise KeyboardInterrupt()
        with mock.patch.object(wf.wfgraph.runstore.RunStore, "save", save):
            with self.assertRaises(KeyboardInterrupt):
                self.run_apply(path, "")
        self.assertEqual(self.doc()["tasks"]["a"], {"status": "pending", "attempts": 0})

    # ---- round-2 review of #50
    def test_the_launch_journal_names_a_relative_checkout_absolutely(self):
        self.in_tmp()
        self.git_repo("rel")
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.run_apply(path, "", None, "--worktree", "path:rel")
        sel = self.doc()["tasks"]["a"]["launch"]["selector"]
        self.assertEqual(sel, f"path:{Path.cwd() / 'rel'}")

    def test_invalid_replies_stop_the_run_like_a_timeout(self):
        self.in_tmp()
        self.linked_checkouts()
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        self.env["AW_PROFILE"] = "deep"
        code, out = self.run_apply(path, "maybe\n" * 5 + "done\n", None, "--concurrency", "2")
        doc = self.doc()
        self.assertEqual((doc["tasks"]["a"]["status"], doc["tasks"]["b"]["status"]), ("failed", "running"))

    def test_an_unconfirmed_agent_survives_graph_edits_and_a_plain_rerun(self):
        self.in_tmp()
        d, _ = self.git_repo("held")
        both = wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex"))
        path = self.write(both)
        self.env["AW_PROFILE"] = "deep"
        self.run_apply(path, "maybe\n" * 5, None, "--worktree", f"path:{d}", "--concurrency", "1")
        self.assertTrue(self.doc()["tasks"]["a"]["unstopped"])
        code, out = self.go(["run", path, "--apply"], "done\n")  # a plain rerun starts over
        self.assertEqual(code, wf.REFUSED, out)
        self.assertEqual(len(self.launches()), 1)
        Path(path).write_text(json.dumps(wf_data(wf_task("b", provider="codex"))))  # a leaves the graph
        self.resume(path, "done\n", "--worktree", f"path:{d}", "--concurrency", "1")
        self.assertEqual(len(self.launches()), 1)  # b never shares a's possibly busy checkout
        self.assertTrue(self.doc()["tasks"]["a"].get("removed"))

    def test_an_unroutable_recovered_task_can_still_be_answered_badly(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.run_apply(path, "")
        Path(path).write_text(json.dumps(wf_data(wf_task("a", provider="codex", model="has whitespace"))))
        code, out = self.resume(path, "maybe\n" * 5)  # must not raise
        self.assertNotIn("Traceback", out)

    def test_a_null_checkpoint_does_not_survive_a_missing_checkout(self):
        self.in_tmp()
        d, _ = self.git_repo("gone")
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.env["AW_PROFILE"] = "deep"
        with mock.patch.object(wf, "_verify_done", return_value={"ok": True, "commit": None, "checks": [], "reasons": []}), \
                mock.patch.object(wf, "_head_of", return_value=None):
            self.run_apply(path, "done\n", None, "--worktree", f"path:{d}")
        self.assertEqual(self.doc()["tasks"]["a"]["checkpoint"], {"commit": None})
        shutil.rmtree(d)
        code, out = self.resume(path, "", "--worktree", f"path:{d}")
        self.assertIn("runs again", out)

    def test_a_mailbox_that_cannot_be_locked_refuses_a_request(self):
        self.in_tmp()
        path = self.two()
        self.run_apply(path, "done\n")
        store = wf._control_store(types.SimpleNamespace(file=path), Path(self.env["HOME"]), self.env)
        (store.dir / "control.lock").unlink(missing_ok=True)
        (store.dir / "control.lock").mkdir()
        with self.assertRaises(wf.wfgraph.runstore.RunStoreError):
            store.request("cancel", "")

    def test_a_cancel_accepted_during_the_last_wait_is_applied_when_the_wait_times_out(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex", budget={"max_minutes": 1}),
                                  wf_task("b", provider="codex")))
        self.env["AW_PROFILE"] = "deep"
        def wait(*a, **k):
            store = wf._control_store(types.SimpleNamespace(file=path), Path(self.env["HOME"]), self.env)
            store.request("cancel", "late")
            raise wf.AnswerTimeout()
        with mock.patch.object(wf, "_ask_completion", side_effect=wait):
            self.run_apply(path, "", None, "--concurrency", "1")
        self.assertEqual(self.doc()["control"]["state"], "cancelled")
        self.assertFalse(list((self.tmp / "state" / "runs").glob("*/control.json")))

    # ---- round-3 review of #50
    def test_marking_an_unstopped_task_done_releases_its_hold(self):
        self.in_tmp()
        d, _ = self.git_repo("rel3")
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        self.env["AW_PROFILE"] = "deep"
        self.run_apply(path, "maybe\n" * 5, None, "--worktree", f"path:{d}", "--concurrency", "1")
        Path(path).write_text(json.dumps(wf_data(wf_task("a", provider="codex", status="done"),
                                                 wf_task("b", provider="codex"))))
        self.resume(path, "done\n", "--worktree", f"path:{d}", "--concurrency", "1")
        doc = self.doc()
        self.assertEqual(len(self.launches()), 2)  # b launched once a was confirmed stopped
        self.assertNotIn("unstopped", doc["tasks"]["a"])

    def test_a_recovered_task_that_cannot_be_routed_is_still_verified(self):
        self.in_tmp()
        d, _ = self.git_repo("unr")
        path = self.write(wf_data(wf_task("a", provider="codex")))
        self.run_apply(path, "", None, "--worktree", f"path:{d}")
        Path(path).write_text(json.dumps(wf_data(wf_task("a", provider="codex", model="has whitespace"))))
        seen = []
        def fake(task, commit, selector, env, peers=None):
            seen.append(selector)
            return {"ok": False, "commit": None, "checks": [], "reasons": ["check failed"]}
        with mock.patch.object(wf, "_verify_done", side_effect=fake):
            self.resume(path, "done\n", "--worktree", f"path:{d}")
        self.assertEqual(seen, [f"path:{d.resolve()}"])
        self.assertEqual(self.doc()["tasks"]["a"]["status"], "failed")

    def test_a_mailbox_lock_error_is_a_run_store_error(self):
        self.in_tmp()
        path = self.two()
        self.run_apply(path, "done\n")
        store = wf._control_store(types.SimpleNamespace(file=path), Path(self.env["HOME"]), self.env)
        import fcntl
        with mock.patch.object(fcntl, "flock", side_effect=OSError(45, "unsupported")):
            with self.assertRaises(wf.wfgraph.runstore.RunStoreError):
                store.request("cancel", "")

    # ---- round-4 review of #50
    def test_a_symlink_alias_meets_the_held_checkout(self):
        self.in_tmp()
        d, _ = self.git_repo("real4")
        alias = self.tmp / "alias4"
        alias.symlink_to(d)
        path = self.write(wf_data(wf_task("a", provider="codex", budget={"max_minutes": 1}),
                                  wf_task("b", provider="codex")))
        self.env["AW_PROFILE"] = "deep"
        with mock.patch.object(wf, "_ask_completion", side_effect=wf.AnswerTimeout()):
            self.run_apply(path, "", None, "--worktree", f"path:{alias}", "--concurrency", "1")
        self.resume(path, "done\n", "--worktree", f"path:{alias}", "--concurrency", "2")
        self.assertEqual(len(self.launches()), 1)  # b is not launched into a's held checkout

    def test_the_first_wait_verifies_in_the_checkout_the_task_was_launched_in(self):
        self.in_tmp()
        x, _ = self.git_repo("x4")
        y, _ = self.git_repo("y4")
        alias = self.tmp / "alias5"
        alias.symlink_to(x)
        path = self.write(wf_data(wf_task("a", provider="codex")))
        seen = []
        def fake(task, commit, selector, env, peers=None):
            seen.append(selector)
            return {"ok": True, "commit": None, "checks": [], "reasons": []}
        def wait(*a, **k):
            alias.unlink()
            alias.symlink_to(y)  # the mapping moves while the agent works
            return True
        with mock.patch.object(wf, "_ask_completion", side_effect=wait), \
                mock.patch.object(wf, "_verify_done", side_effect=fake):
            self.run_apply(path, "", None, "--worktree", f"path:{alias}")
        self.assertEqual(seen, [f"path:{x.resolve()}"])

    # ---- final review of #50
    def test_a_launch_whose_lookup_fails_is_pinned_to_the_checkout_the_preflight_resolved(self):
        self.in_tmp()
        cnt = self.tmp / "cnt"
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'if [ "$2" = show ]; then\n'
                          f'  c=$(/bin/cat "{cnt}" 2>/dev/null || echo 0); c=$((c+1)); echo $c > "{cnt}"\n'
                          f'  echo "SHOW $c" >> "{self.log}"\n'
                          f'  if [ "$c" = "$FAIL_SHOW" ]; then exit 1; fi\n'
                          f'  d="$PWD/.wt/${{4#*:}}"; /bin/mkdir -p "$d"\n'
                          f'  printf \'{{"result": {{"worktree": {{"path": "%s"}}}}}}\' "$d"; exit 0\n'
                          f'fi\n'
                          f'printf "LAUNCH %s\\n" "$*" >> "{self.log}"\n/bin/cat "{self.reply}"')
        first = self.write(wf_data(wf_task("a", provider="codex")))
        self.run_apply(first, "done\n")
        lines = self.log.read_text().splitlines()
        before = [x for x in lines[:lines.index(next(x for x in lines if x.startswith("LAUNCH")))]
                  if x.startswith("SHOW")]
        self.log.write_text("")
        second = self.write(wf_data(wf_task("b", provider="codex")))
        cnt.write_text("0")
        self.env["FAIL_SHOW"] = str(len(before))  # the last lookup before the launch fails
        self.run_apply(second, "done\n")
        launch = [x for x in self.log.read_text().splitlines() if x.startswith("LAUNCH")]
        self.assertEqual(len(launch), 1)
        self.assertIn("--worktree path:", launch[0])
        self.assertNotIn("name:b", launch[0])

    def test_two_selectors_resolving_to_one_checkout_are_refused_at_concurrency_two(self):
        self.in_tmp()
        real, _ = self.git_repo("real6")
        alias = self.tmp / "alias6"
        alias.symlink_to(real)
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'if [ "$2" = show ]; then\n'
                          f'  case "$4" in name:a) p="{real}";; *) p="{alias}";; esac\n'
                          f'  printf \'{{"result": {{"worktree": {{"path": "%s"}}}}}}\' "$p"; exit 0\n'
                          f'fi\n'
                          f'printf "LAUNCH %s\\n" "$*" >> "{self.log}"\n/bin/cat "{self.reply}"')
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        code, out = self.run_apply(path, "done\ndone\n", None, "--concurrency", "2")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("would share one worktree", out)
        self.assertEqual(len(self.launches()), 0)

    def test_a_root_and_its_subdirectory_are_one_checkout_at_concurrency_two(self):
        self.in_tmp()
        real, _ = self.git_repo("root7")
        sub = real / "sub"
        sub.mkdir()
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'if [ "$2" = show ]; then\n'
                          f'  case "$4" in name:a) p="{real}";; *) p="{sub}";; esac\n'
                          f'  printf \'{{"result": {{"worktree": {{"path": "%s"}}}}}}\' "$p"; exit 0\n'
                          f'fi\n'
                          f'printf "LAUNCH %s\\n" "$*" >> "{self.log}"\n/bin/cat "{self.reply}"')
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        code, out = self.run_apply(path, "done\ndone\n", None, "--concurrency", "2")
        self.assertEqual(code, wf.REFUSED, out)
        self.assertIn("would share one worktree", out)
        self.assertEqual(len(self.launches()), 0)

    def test_an_alias_moved_after_the_pair_check_cannot_reach_the_other_checkout(self):
        self.in_tmp()
        ra, _ = self.git_repo("pairA")
        rb = self.tmp / "pairB"  # a linked worktree: the same repository, a distinct checkout
        git(ra, "worktree", "add", "-q", "-b", "pair-b", str(rb))
        moved = self.tmp / "alias-moved"  # once present, b's selector names a's checkout
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'if [ "$2" = show ]; then\n'
                          f'  p="{ra}"\n'
                          f'  if [ "$4" = name:b ] && [ ! -e "{moved}" ]; then p="{rb}"; fi\n'
                          f'  printf \'{{"result": {{"worktree": {{"path": "%s"}}}}}}\' "$p"; exit 0\n'
                          f'fi\n'
                          f'printf "LAUNCH %s\\n" "$*" >> "{self.log}"\n/bin/cat "{self.reply}"')
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        real = wf._concurrent_pairs

        def pairs(*args):
            out = real(*args)
            moved.write_text("")  # the alias moves right after the pair check
            return out

        with mock.patch.object(wf, "_concurrent_pairs", pairs):
            code, out = self.run_apply(path, "done\ndone\n", None, "--concurrency", "2")
        targets = [x.split("--worktree ")[1].split()[0] for x in self.launches()]
        self.assertEqual(len(set(targets)), len(targets), (targets, out))  # never two into one checkout
        self.assertEqual(sorted(targets), sorted([f"path:{os.path.realpath(ra)}", f"path:{os.path.realpath(rb)}"]),
                         (targets, out))

    def show_script(self, shown, count_file):
        """A fake orca whose `worktree show` answers per task: `shown` maps a name: selector to
        the list of paths it returns on its 1st, 2nd... call (the last repeats), None being an
        exit 1; every other command launches."""
        arms = []
        for sel, answers in shown.items():
            calls = "\n".join(
                f'    {n}) {f"exit 1" if a is None else "p=" + shlex.quote(str(a))};;'
                for n, a in enumerate(answers, 1))
            arms.append(f'  {sel}) n=$(($(/bin/cat "{count_file}.{sel[5:]}" 2>/dev/null || echo 0) + 1))\n'
                        f'  echo $n > "{count_file}.{sel[5:]}"\n'
                        f'  case $n in\n{calls}\n    *) p={shlex.quote(str(answers[-1] or ""))};;\n  esac;;')
        self.fake("orca", f'if [ "$2" = installed ]; then /bin/cat "{self.installed}"; exit 0; fi\n'
                          f'if [ "$2" = show ]; then\n case "$4" in\n' + "\n".join(arms) +
                          '\n esac\n'
                          f' printf \'{{"result": {{"worktree": {{"path": "%s"}}}}}}\' "$p"; exit 0\nfi\n'
                          f'printf "LAUNCH %s\\n" "$*" >> "{self.log}"\n/bin/cat "{self.reply}"')

    def test_a_task_whose_checkout_could_not_be_pinned_is_failed_not_launched_by_name(self):
        """Review round 4, finding 4: show answers the root for a and the subdirectory for b,
        except that b's second lookup (the pin) fails once. b has no identity to compare, so it
        fails; the old fallback compared the subdirectory's inode and launched both into one
        checkout."""
        self.in_tmp()
        real, _ = self.git_repo("root8")
        sub = real / "sub"
        sub.mkdir()
        self.show_script({"name:a": [real], "name:b": [sub, None, sub]}, self.tmp / "n")
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        code, out = self.run_apply(path, "done\ndone\n", None, "--concurrency", "2")
        targets = [x.split("--worktree ")[1].split()[0] for x in self.launches()]
        self.assertNotIn(f"path:{os.path.realpath(sub)}", targets, (targets, out))
        self.assertLessEqual(len(targets), 1, (targets, out))
        self.assertIn("could not be resolved to one git checkout", out)
        self.assertEqual(code, wf.CHANGES, out)

    def test_a_failed_pin_never_substitutes_a_selector_that_moved_to_another_checkout(self):
        """The review's second reproduction: for b show returns B, then fails, then A for good."""
        self.in_tmp()
        ra, _ = self.git_repo("pinA")
        rb = self.tmp / "pinB"
        git(ra, "worktree", "add", "-q", "-b", "pin-b", str(rb))
        self.show_script({"name:a": [ra], "name:b": [rb, None, rb, ra]}, self.tmp / "n")
        path = self.write(wf_data(wf_task("a", provider="codex"), wf_task("b", provider="codex")))
        code, out = self.run_apply(path, "done\ndone\n", None, "--concurrency", "2")
        targets = [x.split("--worktree ")[1].split()[0] for x in self.launches()]
        self.assertEqual(len(set(targets)), len(targets), (targets, out))
        self.assertNotIn("path:" + os.path.realpath(rb), targets)  # b was never pinned: it is not run
        self.assertIn("could not be resolved to one git checkout", out)

    def test_a_case_variant_of_a_held_checkout_meets_the_hold(self):
        self.in_tmp()
        d, _ = self.git_repo("CaseDir")
        if not (self.tmp / "casedir").exists():
            self.skipTest("case-sensitive filesystem")
        path = self.write(wf_data(wf_task("a", provider="codex", budget={"max_minutes": 1}),
                                  wf_task("b", provider="codex")))
        self.env["AW_PROFILE"] = "deep"
        with mock.patch.object(wf, "_ask_completion", side_effect=wf.AnswerTimeout()):
            self.run_apply(path, "", None, "--worktree", f"path:{d}", "--concurrency", "1")
        self.resume(path, "done\n", "--worktree", f"path:{self.tmp / 'casedir'}", "--concurrency", "2")
        self.assertEqual(len(self.launches()), 1)  # b is not launched into a's held checkout

    def test_a_refused_dry_run_pause_creates_no_lock_file(self):
        self.in_tmp()
        path = self.write(wf_data(wf_task("a", provider="codex")))
        code, out = self.go(["pause", path])
        self.assertEqual(code, wf.REFUSED, out)
        store = wf._control_store(types.SimpleNamespace(file=path), Path(self.env["HOME"]), self.env)
        self.assertEqual([p.name for p in store.dir.parent.rglob("*.lock")], [])
        self.assertFalse(store.dir.exists())

    def test_exhausted_quota_pauses_the_run_before_launching(self):
        self.in_tmp()
        path = self.two()
        self.cli("usage", "--quota", "codex", "--limit", "10", "--used", "10", "--apply")
        code, out = self.run_apply(path, "")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("quota exhausted for codex (10/10 used)", out)
        self.assertEqual(len(self.launches()), 0)
        doc = self.doc()
        self.assertEqual(doc["tasks"]["a"], {"status": "pending", "attempts": 0})
        self.assertIn("quota exhausted", doc["control"]["reason"])
        self.cli("usage", "--clear-quota", "codex", "--apply")
        code, out = self.go(["resume", path, "--apply"], "done\ndone\ndone\n")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.launches()), 3)

    def test_an_invalid_launch_reply_is_an_unknown_launch_not_a_success(self):
        self.reply.write_text("not json")
        path = self.write(wf_data(wf_task("a", provider="codex")))
        code, out = self.run_apply(path, "failed\n")
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("launch result unknown", out)
        self.assertEqual(len(self.launches()), 1)  # never launched twice

    # ---- checkpoints
    def test_a_completed_task_records_its_verified_commit_and_resume_checks_it(self):
        self.in_tmp()
        d, head = self.git_repo("cp")
        path = self.two()
        self.env["AW_PROFILE"] = "deep"
        with mock.patch.object(wf, "_verify_done", return_value={"ok": True, "commit": head, "checks": []}):
            self.run_apply(path, "done\n", None, "--worktree", f"path:{d}")
        a = self.doc()["tasks"]["a"]
        self.assertEqual((a["status"], a["checkpoint"]), ("completed", {"commit": head}))
        self.assertIn(f"checkpoint {head[:12]}", self.cli("workflow", "status", path)[1])
        with mock.patch.object(wf, "_commit_in", return_value=True):
            code, out = self.resume(path, "", "--worktree", f"path:{d}")
        self.assertNotIn("checkpoint commit", out)
        self.assertEqual(len(self.launches()), 2)  # a skipped; only b was settled or launched
        with mock.patch.object(wf, "_commit_in", return_value=False), \
                mock.patch.object(wf, "_verify_done", return_value={"ok": True, "commit": head, "checks": []}):
            code, out = self.resume(path, "done\ndone\ndone\n", "--worktree", f"path:{d}")
        self.assertIn("a: its checkpoint commit", out)
        self.assertEqual(self.doc()["tasks"]["a"]["status"], "completed")
        self.assertGreater(len(self.launches()), 2)  # a ran again

    def test_commit_in_answers_from_git(self):
        d, head = self.git_repo("ci")
        self.assertTrue(wf._commit_in(head, d))
        self.assertFalse(wf._commit_in("0" * 40, d))
        self.assertFalse(wf._commit_in(head, self.tmp / "nowhere"))


for _name in dir(ProviderAdapterTests):  # the parent's tests run in their own class
    if _name.startswith("test_"):
        setattr(RunControlTests, _name, None)
