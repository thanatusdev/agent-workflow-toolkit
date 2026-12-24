"""Prompt-cache measurement (issue #61): the pure module and `aw prompt-cache`. Temp dirs, a fake
HOME and synthetic transcripts only."""
from __future__ import annotations

import ast
import json
import sys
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


if __name__ == "__main__":
    unittest.main()
