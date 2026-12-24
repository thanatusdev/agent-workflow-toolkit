"""Prompt-cache measurement (issue #61): the pure module and `aw prompt-cache`. Temp dirs, a fake
HOME and synthetic transcripts only."""
from __future__ import annotations

import ast
import json
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workflow as tw  # noqa: E402

wf = tw.wf
wfpcache = wf.wfpcache
SECRET = "SECRET-TEXT"
SECRET_PATH = "SECRET-PATH"


def call(mid, model="claude-sonnet-5-5", inp=10, read=0, creation=0, ts="2026-12-24T10:00:00Z",
         side=False, lines=1, **extra):
    """The transcript lines of one API call (Claude Code writes one per content block)."""
    out = []
    for n in range(lines):
        block = ({"type": "text", "text": SECRET} if n == 0 else
                 {"type": "tool_use", "id": "t", "name": "Read", "input": {"file_path": SECRET_PATH}})
        out.append({"type": "assistant", "timestamp": ts, "isSidechain": side, "requestId": "r" + mid,
                    "message": {"id": mid, "model": model, "content": [block],
                                "usage": {"input_tokens": inp, "cache_read_input_tokens": read,
                                          "cache_creation_input_tokens": creation}}, **extra})
    return out


def raw(*records):
    return [json.dumps(r).encode() + b"\n" for rec in records for r in
            (rec if isinstance(rec, list) else [rec])]


class ParseTests(unittest.TestCase):
    def test_totals_dedupe_and_ratio(self):
        p = wfpcache.parse(raw(call("a", inp=100, creation=900, lines=3),
                               call("b", inp=5, read=1000, creation=20, lines=2),
                               call("c", inp=7, read=2000, side=True)))
        s = wfpcache.summarize(p)
        self.assertEqual(s["main"], {"calls": 2, "input": 105, "cache_read": 1000,
                                     "cache_creation": 920, "hit_ratio": 1000 / 2025})
        self.assertEqual(s["subagents"]["calls"], 1)
        self.assertEqual(s["subagents"]["cache_read"], 2000)

    def test_skips(self):
        lines = raw(call("a", model="<synthetic>"), call("b", inp=0),
                    call("c", isApiErrorMessage=True), call("d"))
        lines += [b'{"usage" cut\n', b'["usage"]\n']
        bad = call("e")
        bad[0]["message"]["usage"]["input_tokens"] = True
        lines += raw(bad)
        p = wfpcache.parse(lines)
        self.assertEqual(len(p["calls"]), 1)
        self.assertEqual(p["skipped"], 3)  # cut line, non-object, bool count
        big = call("f")
        big[0]["message"]["usage"]["cache_read_input_tokens"] = 10**13
        self.assertEqual(wfpcache.parse(raw(big))["calls"], [])

    def test_empty_transcript(self):
        s = wfpcache.summarize(wfpcache.parse([]))
        self.assertEqual(s["main"]["calls"], 0)
        self.assertIsNone(s["main"]["hit_ratio"])
        self.assertIsNone(s["switch_cost"])

    def test_start_is_first_timestamp(self):
        p = wfpcache.parse(raw({"type": "user", "timestamp": "2026-12-24T09:00:00Z"},
                               call("a", ts="2026-12-24T10:00:00Z")))
        self.assertEqual(p["start"], wfpcache._epoch("2026-12-24T09:00:00Z"))

    def cause(self, *records, compaction_at=None):
        recs = list(records)
        s = wfpcache.summarize(wfpcache.parse(raw(*recs)))
        return [(m["cause"], m["reprocessed"]) for m in s["misses"]], s

    def test_causes(self):
        warm = call("a", read=0, creation=5000)
        got, _ = self.cause(warm, call("b", model="claude-opus-5-5", read=0, creation=5000))
        self.assertEqual(got, [("model_switch", 5000)])
        got, _ = self.cause(warm, call("b", ts="2026-12-24T10:10:00Z", read=100))
        self.assertEqual(got, [("idle_gap", 4900)])
        got, _ = self.cause(warm, call("b", ts="2026-12-24T10:00:30Z", read=100))
        self.assertEqual(got, [("prefix_change", 4900)])
        got, _ = self.cause(warm, {"type": "system", "subtype": "compact_boundary"},
                            call("b", read=100))
        self.assertEqual(got, [("compaction", 4900)])
        got, s = self.cause(warm, call("b", read=4000, creation=10))
        self.assertEqual(got, [])  # a hit
        self.assertEqual(s["switch_cost"], 4020)
        got, _ = self.cause(call("a", creation=500), call("b", read=0))
        self.assertEqual(got, [])  # too small to tell

    def test_switches_count_main_only(self):
        s = wfpcache.summarize(wfpcache.parse(raw(
            call("a", creation=2000), call("s", model="claude-haiku-5-5", side=True, read=5),
            call("b", read=2000), call("c", model="claude-opus-5-5", read=2000))))
        self.assertEqual(s["model_switches"], 1)
        self.assertEqual(s["models"], ["claude-sonnet-5-5", "claude-haiku-5-5", "claude-opus-5-5"])


class RetentionTests(unittest.TestCase):
    def test_check_retention(self):
        self.assertEqual(wfpcache.check_retention("claude", "1h"), "promptCacheTtl")
        for p in ("codex", "antigravity", "gemini"):
            with self.assertRaises(ValueError):
                wfpcache.check_retention(p, "1h")
        for v in ("2h", "", "none"):
            with self.assertRaises(ValueError):
                wfpcache.check_retention("claude", v)

    def test_tables_match_providers(self):
        self.assertEqual(set(wfpcache.METRICS), set(wf.wfgraph.providers.PROVIDERS))
        self.assertEqual(set(wfpcache.RETENTION), {"claude"})

    def test_module_is_pure(self):
        tree = ast.parse((Path(wfpcache.__file__)).read_text())
        mods = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)
                for a in n.names}
        mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
        self.assertFalse(mods & {"subprocess", "socket", "urllib", "http", "time", "os", "pathlib"})

class CommandTests(tw.Base):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        tw.git(self.repo, "init", "-q", "-b", "main")
        self.log = self.tmp / "calls.log"
        for cli in ("claude", "codex", "orca", "agy", "gemini", "curl"):
            exe = self.bin / cli
            exe.write_text(f"#!/bin/sh\necho {cli} >> {self.log}\nexit 0\n")
            exe.chmod(0o755)
        self.env["PATH"] = f"{self.bin}:{os.environ['PATH']}"

    def transcript(self, *records, name="t.jsonl"):
        path = self.tmp / name
        path.write_bytes(b"".join(raw(*records)))
        return path

    def run_pc(self, *argv):
        return self.cli("prompt-cache", "--repo", str(self.repo), *argv)

    def clean(self):
        recs = [call("a", creation=5000), call("b", read=5000, creation=10)]
        recs[0][0]["message"]["content"].append(
            {"type": "tool_use", "id": "u", "name": "Read", "input": {"file_path": SECRET_PATH}})
        return recs

    def test_clean_transcript_exits_0(self):
        code, out = self.run_pc("--transcript", str(self.transcript(*self.clean())))
        self.assertEqual(code, wf.OK, out)
        self.assertIn("calls: 2; input 20, cache read 5000, cache write 5010", out)
        self.assertIn("hit ratio: 49.9%", out)
        self.assertIn("keep-alive: none", out.splitlines()[-1])
        self.assertIn("drift: none", out)

    def test_each_miss_cause_is_reported_with_its_fix(self):
        warm = call("a", creation=5000)
        cases = {
            "model_switch": [warm, call("b", model="claude-opus-5-5", creation=5000)],
            "idle_gap": [warm, call("b", ts="2026-12-24T11:00:00Z", read=100)],
            "prefix_change": [warm, call("b", read=100)],
        }
        for cause, recs in cases.items():
            code, out = self.run_pc("--transcript", str(self.transcript(*recs)))
            self.assertEqual(code, wf.CHANGES, out)
            line = next(x for x in out.splitlines() if x.startswith("miss: call 2, " + cause))
            self.assertIn("fix: " + wfpcache.REMEDIATION[cause], line)
        recs = [warm, {"type": "system", "subtype": "compact_boundary"}, call("b", read=100)]
        code, out = self.run_pc("--transcript", str(self.transcript(*recs)))
        self.assertEqual(code, wf.OK, out)  # a compaction alone is expected
        self.assertIn("miss: call 2, compaction", out)

    def test_switch_cost_warns_without_failing(self):
        t = self.transcript(call("a", creation=5000), call("b", read=5000, creation=20))
        code, out = self.run_pc("--transcript", str(t))
        self.assertEqual(code, wf.OK)
        self.assertIn("switch cost: ~5030 tokens re-read uncached", out)
        self.assertNotIn("hand off to a fresh session", out)
        self.env["AW_CONTEXT_WARN"] = "1000"
        code, out = self.run_pc("--transcript", str(t))
        self.assertEqual(code, wf.OK)
        self.assertIn("high (>= warn 1000): hand off to a fresh session instead", out)

    def test_static_findings(self):
        claude = self.home / ".claude"
        (claude / "settings.json").write_text(json.dumps(
            {"model": "opusplan", "env": {"DISABLE_PROMPT_CACHING_HAIKU": "SECRET-VALUE"}}))
        code, out = self.run_pc()
        self.assertEqual(code, wf.CHANGES)
        self.assertIn("finding: opusplan:", out)
        self.assertIn("finding: caching_disabled:", out)
        self.assertNotIn("SECRET-VALUE", out)
        self.assertIn("drift: unavailable (needs --transcript)", out)
        self.assertIn("note: aw start passes --model opusplan", out)
        data = json.loads(self.run_pc("--json")[1])
        self.assertEqual([f["check"] for f in data["findings"]], ["opusplan", "caching_disabled"])
        self.assertEqual(data["keep_alive"], "none")

    def test_duplicate_load(self):
        (self.home / ".claude" / "CLAUDE.md").write_text("same rules\n")
        (self.repo / "CLAUDE.md").write_text("same rules\n")
        code, out = self.run_pc()
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("finding: duplicate_load: identical files load at start", out)
        (self.repo / "CLAUDE.md").write_text("other\n")
        self.assertEqual(self.run_pc()[0], wf.OK)
        marker = wf.render_block("global", "x")
        (self.home / ".claude" / "CLAUDE.md").write_text(marker)
        (self.repo / "CLAUDE.md").write_text("pre\n" + marker)
        code, out = self.run_pc()
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("duplicate_load", out)

    def test_drift_needs_transcript_and_flags_newer_files(self):
        t = self.transcript(*self.clean())
        past = time.time() - 3600
        os.utime(t, (past, past))
        settings = self.home / ".claude" / "settings.json"
        settings.write_text("{}")
        (self.repo / ".mcp.json").write_text("{}")
        (self.repo / "CLAUDE.md").write_text("rules\n")
        code, out = self.run_pc("--transcript", str(t))
        self.assertEqual(code, wf.CHANGES, out)
        self.assertIn("drift: 3 file(s) changed", out)
        self.assertIn("can invalidate the cache mid-session; change it between sessions", out)
        self.assertIn("applies to new sessions", out)

    def test_privacy(self):
        t = self.transcript(*self.clean())
        self.assertIn(SECRET.encode(), t.read_bytes())
        self.assertIn(SECRET_PATH.encode(), t.read_bytes())
        for argv in ((), ("--json",)):
            out = self.run_pc("--transcript", str(t), *argv)[1]
            self.assertNotIn(SECRET, out)
            self.assertNotIn(SECRET_PATH, out)

    def test_empty_transcript(self):
        code, out = self.run_pc("--transcript", str(self.transcript(name="e.jsonl")))
        self.assertEqual(code, wf.OK)
        self.assertIn("calls: 0", out)
        self.assertIn("hit ratio: unavailable", out)

    def test_other_providers_and_refusals(self):
        for p in ("codex", "antigravity", "gemini"):
            code, out = self.run_pc("--provider", p)
            self.assertEqual(code, wf.OK)
            self.assertIn(f"cache metrics: unavailable ({p} does not expose cache counts to aw)", out)
            data = json.loads(self.run_pc("--provider", p, "--json")[1])
            self.assertEqual(data["metrics"], "unavailable")
        code, out = self.run_pc("--provider", "codex", "--transcript", "x")
        self.assertEqual(code, wf.REFUSED)
        self.assertEqual(self.run_pc("--transcript", str(self.tmp / "missing"))[0], wf.REFUSED)
        self.assertEqual(self.run_pc("--provider", "nope")[0], wf.REFUSED)
        keys = set(json.loads(self.run_pc("--json", "--transcript", str(self.transcript(*self.clean())))[1]))
        for p in ("codex", "gemini"):
            data = json.loads(self.run_pc("--provider", p, "--json")[1])
            self.assertEqual(set(data), keys | {"reason"})

    def test_never_runs_anything_and_never_writes(self):
        t = self.transcript(*self.clean())
        before = sorted(str(p) for p in self.home.rglob("*"))
        self.run_pc()
        self.run_pc("--transcript", str(t))
        self.run_pc("--transcript", str(t), "--json")
        self.assertFalse(self.log.exists(), self.log.read_text() if self.log.exists() else "")
        self.assertEqual(before, sorted(str(p) for p in self.home.rglob("*")))

    def test_deep_nesting_is_skipped_not_fatal(self):
        deep = b'{"usage": ' + b"[" * 200000 + b"]" * 200000 + b"}\n"
        t = self.tmp / "deep.jsonl"
        t.write_bytes(deep + b"".join(raw(*self.clean())))
        code, out = self.run_pc("--transcript", str(t))
        self.assertEqual(code, wf.OK, out)
        self.assertIn("skipped lines: 1", out)
        (self.home / ".claude" / "settings.json").write_bytes(b"[" * 200000 + b"]" * 200000)
        code, out = self.run_pc()
        self.assertIn("unreadable", out)

    def test_switch_cost_uses_last_main_call_model(self):
        # A/B/A with a sidechain on B: the model for the threshold is A, the last main call's.
        (self.home / ".config" / "agent-workflow").mkdir(parents=True)
        policy = {"version": 1, "providers": {"claude": {"models": {
            "model-a": {"warn": 100000, "compact": 150000, "handoff": 200000},
            "model-b": {"warn": 160000, "compact": 170000, "handoff": 200000}}}}}
        (self.home / ".config" / "agent-workflow" / "context.json").write_text(json.dumps(policy))
        t = self.transcript(call("a", model="model-a", creation=1000),
                            call("b", model="model-b", read=1000, creation=1000),
                            call("s", model="model-b", read=1, side=True),
                            call("c", model="model-a", read=2000, creation=118000))
        with open(t, "rb") as fh:
            s = wfpcache.summarize(wfpcache.parse(fh))
        self.assertEqual(s["last_model"], "model-a")
        code, out = self.run_pc("--transcript", str(t))
        self.assertIn("high (>= warn 100000)", out, out)

    def test_ttl_line(self):
        (self.home / ".claude" / "settings.json").write_text('{"promptCacheTtl": "1h"}')
        self.env["FORCE_PROMPT_CACHING_5M"] = "SECRET-VALUE"
        out = self.run_pc()[1]
        self.assertIn("ttl: promptCacheTtl 1h; env set: FORCE_PROMPT_CACHING_5M", out)
        self.assertNotIn("SECRET-VALUE", out)

class TtlFlagTests(tw.Base):
    def setUp(self):
        super().setUp()
        self.settings = self.home / ".claude" / "settings.json"
        self.settings.write_text(json.dumps({"theme": "dark"}) + "\n")

    def ttl(self):
        return json.loads(self.settings.read_text()).get("promptCacheTtl")

    def install(self, *flags):
        code, out = self.cli("install-claude-settings", "--apply", *flags)
        self.assertEqual(code, wf.OK, out)
        return out

    def test_default_writes_nothing(self):
        self.install()
        self.assertIsNone(self.ttl())

    def test_set_keep_remove_uninstall(self):
        self.install("--prompt-cache-ttl", "1h")
        self.assertEqual(self.ttl(), "1h")
        self.install()  # a rerun without the flag keeps it
        self.assertEqual(self.ttl(), "1h")
        self.install("--prompt-cache-ttl", "5m")
        self.assertEqual(self.ttl(), "5m")
        self.install("--prompt-cache-ttl", "none")
        self.assertIsNone(self.ttl())
        self.install("--prompt-cache-ttl", "1h")
        self.cli("uninstall-claude-settings", "--apply")
        self.assertIsNone(self.ttl())
        self.assertEqual(json.loads(self.settings.read_text()), {"theme": "dark"})

    def test_a_bad_owned_record_is_not_restored(self):
        self.install("--prompt-cache-ttl", "1h")
        owned = self.home / ".claude" / "agent-workflow" / "settings-owned.json"
        doc = json.loads(owned.read_text())
        doc["promptCacheTtl"] = "2h"
        owned.write_text(json.dumps(doc))
        s = json.loads(self.settings.read_text())
        s.pop("promptCacheTtl")
        self.settings.write_text(json.dumps(s))
        self.install()
        self.assertIsNone(self.ttl())

    def test_an_invalid_owned_record_does_not_claim_a_matching_value(self):
        self.install("--prompt-cache-ttl", "1h")
        owned = self.home / ".claude" / "agent-workflow" / "settings-owned.json"
        doc = json.loads(owned.read_text())
        doc["promptCacheTtl"] = "2h"
        owned.write_text(json.dumps(doc))
        s = json.loads(self.settings.read_text())
        s["promptCacheTtl"] = "2h"
        self.settings.write_text(json.dumps(s))
        self.install()
        self.assertEqual(self.ttl(), "2h")
        self.assertNotIn("promptCacheTtl", json.loads(owned.read_text()))

    def test_a_value_the_user_set_is_kept(self):
        self.settings.write_text(json.dumps({"promptCacheTtl": "5m"}))
        out = self.install("--prompt-cache-ttl", "1h")
        self.assertEqual(self.ttl(), "5m")
        self.assertIn("promptCacheTtl: kept your value '5m'", out)
        self.cli("uninstall-claude-settings", "--apply")
        self.assertEqual(self.ttl(), "5m")

    def test_bad_value_is_refused(self):
        with self.assertRaises(SystemExit):
            self.cli("install-claude-settings", "--prompt-cache-ttl", "2h")


if __name__ == "__main__":
    unittest.main()
