"""Local metrics (issue #62, Part 1): the schema and privacy filter, the store and `aw metrics`.
Temp dirs and a fake HOME only."""
from __future__ import annotations

import json
import os
import stat
import sys
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import wfbudget  # noqa: E402
import wfmetrics as m  # noqa: E402
import wfmstore  # noqa: E402
import wfroles  # noqa: E402
import workflow as wf  # noqa: E402
from test_workflow import Base  # noqa: E402

NOW = 1_800_000_000.0
SECRET = "sk-ant-api03-" + "A1b2C3d4" * 4


def good(**kw):
    ev = {"v": 1, "at": NOW - 10, "task": "issue-62", "provider": "claude",
          "model": "claude-opus-5-5[1m]", "role": "planner", "profile": "eco",
          "project": "0123abcd", "project_name": "agent-workflow", "input_tokens": 5,
          "cached_input_tokens": 1, "cache_creation_tokens": 2, "output_tokens": 3,
          "reasoning_tokens": 0, "raw_tokens": 11, "peak_context": 9, "requests": 2,
          "rework": 0, "duration_s": 12.5, "usage_delta": 3.5, "usage_unit": "pct-5h",
          "billable": 1.25, "billable_unit": "usd", "validation": "pass",
          "source": "claude:0123456789abcdef"}
    ev.update(kw)
    return ev


class SchemaTests(unittest.TestCase):
    def refused(self, ev, *secrets):
        with self.assertRaises(m.MetricsError) as cm:
            m.check_event(ev, NOW)
        for s in secrets:
            self.assertNotIn(str(s), str(cm.exception))
        return str(cm.exception)

    def test_full_event_accepted(self):
        self.assertEqual(m.check_event(good(), NOW), good())

    def test_constants_match_the_rest_of_aw(self):
        self.assertEqual(set(m.PROVIDERS), set(wf.wfgraph.providers.PROVIDERS))
        self.assertEqual(set(m.ROLES), set(wfroles.ROLES) | set(wfbudget.ROLES))
        self.assertEqual(set(m.PROFILES), set(wfroles.PRESETS))

    def test_refusals_never_echo_the_value(self):
        self.refused(good(**{"sk-leak-key": 1}), "sk-leak-key")
        self.refused(good(input_tokens=True))
        self.refused(good(duration_s=float("nan")))
        self.refused(good(duration_s=float("inf")))
        self.refused(good(input_tokens=-1))
        self.refused(good(task="a" * 65), "a" * 65)
        self.refused(good(model=SECRET), SECRET)
        self.refused(good(task="-----BEGIN KEY"), "BEGIN")
        tok = "Zq9" * 13 + "Z"
        self.refused(good(task=tok), tok)
        self.refused({k: v for k, v in good().items() if k != "usage_unit"})
        self.refused({k: v for k, v in good().items() if k != "billable"})
        self.refused(good(at=NOW + 86400 * 2))
        self.refused(good(at=100))
        self.refused(good(provider="mystery-provider"), "mystery-provider")
        self.refused(good(role="hacker"), "hacker")
        self.refused(good(validation="maybe"), "maybe")
        self.refused(good(project="/Users/x/secret"), "/Users/x/secret")
        self.refused(good(requests=1.5))

    def test_required_and_metric(self):
        base = {"v": 1, "at": NOW, "task": "1", "provider": "codex"}
        self.refused(base)  # no metric
        for k in ("task", "provider", "at", "v"):
            self.refused({kk: vv for kk, vv in {**base, "requests": 1}.items() if kk != k})
        m.check_event({**base, "validation": "fail"}, NOW)

    def test_line_cap(self):
        # every field at its longest still fits; the cap guards against a future wider schema
        big = good(model="m" * 100, project_name="n" * 64, task="t" * 64)
        self.assertLessEqual(len(m.encode(big)), m.MAX_LINE)
        with unittest.mock.patch.object(m, "MAX_LINE", 100):
            self.refused(big)

    def test_parse_lines(self):
        a, b = m.encode(good()), m.encode(good(task="2"))
        self.assertEqual(m.parse_lines(b"", NOW), [])
        self.assertEqual(len(m.parse_lines(a + b, NOW)), 2)
        for data, frag in ((a + b[:-1], "line 2"), (a + b"[1]\n", "line 2"),
                           (a + b'{"v":2}\n', "newer aw"), (b"\xff\n", "UTF-8"),
                           (b"{nope\n", "line 1"), (a + m.encode(good(model=SECRET)), "line 2")):
            with self.assertRaises(m.MetricsError) as cm:
                m.parse_lines(data, NOW)
            self.assertIn(frag, str(cm.exception))
            self.assertNotIn(SECRET, str(cm.exception))


class StoreTests(Base):
    def setUp(self):
        super().setUp()
        self.state = self.tmp / "state"
        self.file = self.state / "metrics" / "events.jsonl"

    def mode(self, p):
        return stat.S_IMODE(os.stat(p).st_mode)

    def test_modes_and_order(self):
        wfmstore.append(self.state, [good(task="1")], NOW)
        wfmstore.append(self.state, [good(task="2"), good(task="3")], NOW)
        self.assertEqual(self.mode(self.file), 0o600)
        self.assertEqual(self.mode(self.file.parent), 0o700)
        self.assertEqual([e["task"] for e in wfmstore.read(self.state, NOW)], ["1", "2", "3"])

    def test_missing_is_empty(self):
        self.assertEqual(wfmstore.read(self.state, NOW), [])
        self.file.parent.mkdir(parents=True)
        self.assertEqual(wfmstore.read(self.state, NOW), [])

    def test_wide_mode_is_narrowed(self):
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(m.encode(good()))
        os.chmod(self.file, 0o644)
        old = os.umask(0)
        try:
            wfmstore.append(self.state, [good()], NOW)
        finally:
            os.umask(old)
        self.assertEqual(self.mode(self.file), 0o600)

    def test_symlinks_refused_target_untouched(self):
        target = self.tmp / "target.jsonl"
        target.write_bytes(m.encode(good()))
        self.file.parent.mkdir(parents=True)
        self.file.symlink_to(target)
        for fn in (lambda: wfmstore.read(self.state, NOW),
                   lambda: wfmstore.append(self.state, [good()], NOW)):
            with self.assertRaises(wfmstore.StoreError) as cm:
                fn()
            self.assertIn("aside", str(cm.exception))
        self.assertEqual(target.read_bytes(), m.encode(good()))
        self.file.unlink()
        for leftover in self.file.parent.iterdir():
            leftover.unlink()
        real = self.tmp / "realdir"
        real.mkdir()
        self.file.parent.rmdir()
        self.file.parent.symlink_to(real)
        for fn in (lambda: wfmstore.read(self.state, NOW),
                   lambda: wfmstore.append(self.state, [good()], NOW)):
            with self.assertRaises(wfmstore.StoreError):
                fn()
        self.assertEqual(list(real.iterdir()), [])

    def test_hard_link_refused(self):
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(m.encode(good()))
        os.link(self.file, self.tmp / "other")
        for fn in (lambda: wfmstore.read(self.state, NOW),
                   lambda: wfmstore.append(self.state, [good()], NOW)):
            with self.assertRaises(wfmstore.StoreError):
                fn()
        self.assertEqual(self.file.read_bytes(), m.encode(good()))

    def test_bad_history_refuses_append_bytes_unchanged(self):
        self.file.parent.mkdir(parents=True)
        for bad in (m.encode(good()) + b"{nope\n", m.encode(good())[:-1], b"\xff\n"):
            self.file.write_bytes(bad)
            with self.assertRaises(wfmstore.StoreError):
                wfmstore.append(self.state, [good()], NOW)
            self.assertEqual(self.file.read_bytes(), bad)

    def test_size_cap(self):
        self.file.parent.mkdir(parents=True)
        with open(self.file, "wb") as fh:
            fh.truncate(wfmstore.MAX_BYTES + 1)
        for fn in (lambda: wfmstore.read(self.state, NOW),
                   lambda: wfmstore.append(self.state, [good()], NOW)):
            with self.assertRaises(wfmstore.StoreError) as cm:
                fn()
            self.assertIn("32 MiB", str(cm.exception))
        self.assertEqual(self.file.stat().st_size, wfmstore.MAX_BYTES + 1)

    def test_invalid_event_writes_nothing(self):
        with self.assertRaises(wfmstore.StoreError) as cm:
            wfmstore.append(self.state, [good(), good(model=SECRET)], NOW)
        self.assertNotIn(SECRET, str(cm.exception))
        self.assertFalse(self.file.exists())

    def test_lock_held_refuses(self):
        import fcntl
        self.file.parent.mkdir(parents=True)
        with open(self.file.parent / "events.lock", "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            with self.assertRaises(wfmstore.StoreError):
                wfmstore.append(self.state, [good()], NOW)


class CliTests(Base):
    def setUp(self):
        super().setUp()
        self.file = self.tmp / "state" / "metrics" / "events.jsonl"

    def test_no_task_shows_store(self):
        code, out = self.cli("metrics")
        self.assertEqual(code, 0, out)
        self.assertIn("events: 0", out)
        self.assertIn("schema v1", out)
        self.assertFalse(self.file.exists())

    def test_dry_run_then_apply(self):
        args = ("metrics", "--task", "#62", "--provider", "codex", "--input-tokens", "5",
                "--duration-min", "2", "--billable", "1.5", "--billable-unit", "usd",
                "--repo", str(self.tmp))
        code, out = self.cli(*args)
        self.assertEqual(code, 1, out)
        self.assertIn("dry run: nothing written", out)
        self.assertFalse(self.file.exists())
        code, out = self.cli(*args, "--apply")
        self.assertEqual(code, 0, out)
        self.assertIn("recorded 1 event", out)
        (ev,) = wfmstore.read(self.tmp / "state", __import__("time").time())
        self.assertEqual((ev["task"], ev["provider"], ev["duration_s"], ev["input_tokens"]),
                         ("issue-62", "codex", 120.0, 5))
        self.assertEqual(ev["project"], "norepo")
        self.assertLessEqual(set(ev), m.ALLOWED)
        self.assertEqual(stat.S_IMODE(os.stat(self.file).st_mode), 0o600)
        code, out = self.cli("metrics")
        self.assertIn("events: 1", out)

    def test_secret_model_refused_and_not_echoed(self):
        code, out = self.cli("metrics", "--task", "1", "--provider", "claude", "--model",
                             SECRET, "--requests", "1", "--apply")
        self.assertEqual(code, 2, out)
        self.assertNotIn(SECRET, out)
        self.assertFalse(self.file.exists())

    def test_no_metric_flag_refused(self):
        code, out = self.cli("metrics", "--task", "1", "--provider", "claude", "--apply")
        self.assertEqual(code, 2, out)
        self.assertFalse(self.file.exists())

    def test_bad_number_not_echoed(self):
        code, out = self.cli("metrics", "--task", "1", "--provider", "claude",
                             "--input-tokens", SECRET)
        self.assertEqual(code, 2, out)
        self.assertNotIn(SECRET, out)

    def test_missing_provider_and_orphan_flags(self):
        self.assertEqual(self.cli("metrics", "--task", "1", "--requests", "1")[0], 2)
        self.assertEqual(self.cli("metrics", "--requests", "1")[0], 2)

    def test_corrupt_store_refuses_info(self):
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(b"{nope\n")
        self.assertEqual(self.cli("metrics")[0], 2)
        self.assertEqual(self.file.read_bytes(), b"{nope\n")


if __name__ == "__main__":
    unittest.main()
