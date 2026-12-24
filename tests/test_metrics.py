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


def ts(day, hour=12):
    import datetime
    y, mo, d = (int(x) for x in day.split("-"))
    return datetime.datetime(y, mo, d, hour, tzinfo=datetime.timezone.utc).timestamp()


class ReportViewTests(Base):
    """`aw report` with a metrics flag (issue #62, Part 2): events plus ledger launches."""

    def setUp(self):
        super().setUp()
        self.state = self.tmp / "state"
        self.file = self.state / "metrics" / "events.jsonl"
        def ev(at, **kw):
            e = {"v": 1, "at": at, "task": "issue-1", "provider": "claude", "project": "01234567",
                 "project_name": "proj"}
            e.update(kw)
            return e
        self.events = [
            ev(ts("2026-12-07"), model="m-a", input_tokens=10, cached_input_tokens=5,
               raw_tokens=100, peak_context=50, billable=2, billable_unit="usd",
               validation="pass", requests=3),
            ev(ts("2026-12-08"), model="m-a", input_tokens=20, raw_tokens=200, peak_context=80,
               billable=1.5, billable_unit="eur"),
            ev(ts("2026-12-15", 9), provider="codex", model="m-b", raw_tokens=40,
               usage_delta=30, usage_unit="pct-5h"),
            ev(ts("2026-12-15", 10), model="m-b", raw_tokens=7, validation="fail",
               project="89abcdef", project_name="other", task="issue-2"),
        ]
        wfmstore.append(self.state, self.events, NOW + 10 ** 9)
        d = self.state / "budget" / "ledgers"
        d.mkdir(parents=True)
        (d / "issue-1@01234567.json").write_text(json.dumps({
            "profile": "eco", "repo": "/secret/place/proj",
            "launches": [{"role": "implementer", "agent": "claude", "task": "1",
                          "at": ts("2026-12-07")},
                         {"role": "reviewer", "agent": "codex", "task": "1", "at": 5},
                         "junk", {"role": "x", "agent": "weird", "task": "1"}]}))

    def rep(self, *a):
        code, out = self.cli("report", *a)
        return code, out

    def rows(self, *a):
        code, out = self.rep(*a, "--json")
        self.assertEqual(code, 0, out)
        return json.loads(out)["rows"]

    def test_weekly_sums_and_peak(self):
        rows = {(r["key"]["week"], r["key"]["provider"]): r for r in self.rows("--weekly", "--since", "2026-12-01")}
        w50 = rows[("2026-W50", "claude")]
        self.assertEqual(w50["raw_tokens"], {"value": 300, "observed": 2})
        self.assertEqual(w50["input_tokens"], {"value": 30, "observed": 2})
        self.assertEqual(w50["peak_context"], {"value": 80, "observed": 2})
        self.assertEqual(w50["requests"], {"value": 3, "observed": 1})
        self.assertEqual(w50["input_tokens"]["observed"], 2)
        self.assertEqual(w50["launches"], 1)
        self.assertEqual(rows[("2026-W51", "claude")]["raw_tokens"]["value"], 7)
        self.assertEqual(rows[("2026-W51", "codex")]["raw_tokens"]["value"], 40)
        self.assertEqual(rows[("2026-W51", "codex")]["usage"],
                         [{"unit": "pct-5h", "value": 30, "observed": 1}])

    def test_daily_buckets(self):
        rows = {(r["key"]["day"], r["key"]["provider"]): r for r in self.rows("--daily", "--since", "2026-12-01")}
        self.assertEqual(rows[("2026-12-07", "claude")]["raw_tokens"]["value"], 100)
        self.assertEqual(rows[("2026-12-08", "claude")]["raw_tokens"]["value"], 200)
        self.assertEqual(rows[("2026-12-15", "claude")]["raw_tokens"]["value"], 7)

    def test_by_project_keeps_providers_apart(self):
        rows = self.rows("--by", "project")
        self.assertTrue(all("provider" in r["key"] for r in rows))
        p1 = [r for r in rows if r["key"]["project"] == "01234567"]
        self.assertEqual({r["key"]["provider"] for r in p1}, {"claude", "codex", "other"})
        claude = [r for r in p1 if r["key"]["provider"] == "claude"][0]
        self.assertEqual(claude["raw_tokens"]["value"], 300)
        code, out = self.rep("--by", "project")
        self.assertNotRegex(out, r"claude.*codex|codex.*claude")

    def test_units_never_merge(self):
        code, out = self.rep("--by", "project", "--project", "proj", "--provider", "claude")
        self.assertEqual(code, 0, out)
        self.assertIn("billable: 2 usd (1 of 2 events)", out)
        self.assertIn("billable: 1.5 eur (1 of 2 events)", out)
        self.assertNotIn("3.5", out)

    def test_coverage_and_not_measured(self):
        code, out = self.rep("--by", "project", "--provider", "claude", "--project", "proj")
        self.assertIn("requests: 3 (1 of 2 events)", out)
        self.assertIn("5 (1 of 2) / not measured / not measured / not measured", out)
        self.assertIn("rework: not measured", out)
        self.assertIn("usage delta (advisory): not measured", out)
        # a launch count of 0 is not measured, never 0
        code, out = self.rep("--by", "task", "--task", "2")
        self.assertIn("launches: not measured", out)
        self.assertNotIn("launches: 0", out)

    def test_filters_narrow(self):
        self.assertEqual({r["key"]["provider"] for r in self.rows("--provider", "codex")}, {"codex"})
        self.assertEqual({r["key"]["provider"] for r in self.rows("--by", "model", "--model", "m-b")}, {"claude", "codex"})
        rows = self.rows("--by", "task", "--task", "issue-2")
        self.assertEqual([r["key"]["task"] for r in rows], ["issue-2"])
        self.assertEqual(self.rows("--role", "reviewer", "--by", "role")[0]["launches"], 1)
        rows = self.rows("--by", "day", "--since", "2026-12-08", "--until", "2026-12-08")
        self.assertEqual([r["key"]["day"] for r in rows], ["2026-12-08"])

    def test_launches_from_ledgers(self):
        rows = self.rows("--by", "role,profile")
        keys = {(r["key"]["role"], r["key"]["profile"], r["key"]["provider"]): r["launches"] for r in rows}
        self.assertEqual(keys[("implementer", "eco", "claude")], 1)
        self.assertEqual(keys[("reviewer", "eco", "codex")], 1)
        self.assertEqual(keys[("other", "eco", "other")], 1)
        code, out = self.rep("--by", "day")
        self.assertIn("day unknown", out)  # a launch with no time still counts

    def test_json_round_trips_and_is_versioned(self):
        code, out = self.rep("--weekly", "--json")
        doc = json.loads(out)
        self.assertEqual((doc["version"], doc["by"][:2]), (1, ["week", "provider"]))
        self.assertEqual(json.loads(json.dumps(doc)), doc)
        self.assertIsNone(doc["rows"][0]["reasoning_tokens"])

    def test_empty(self):
        code, out = self.rep("--by", "task", "--task", "nothing-here")
        self.assertEqual(code, 0)
        self.assertIn("no events recorded", out)

    def test_bad_input_exits_2_without_echo(self):
        for args in (("--by", "bogus"), ("--provider", SECRET), ("--model", SECRET),
                     ("--since", "2026-13-40"), ("--since", "yesterday"), ("--role", "zzz"),
                     ("--since", "2026-12-09", "--until", "2026-12-01")):
            code, out = self.rep(*args)
            self.assertEqual(code, 2, args)
            self.assertNotIn(SECRET, out)
        with self.assertRaises(SystemExit):
            self.cli("report", "--daily", "--weekly")

    def test_bad_store_refuses_metrics_but_not_plain_report(self):
        self.file.write_bytes(self.file.read_bytes() + b"{torn")
        code, out = self.rep("--weekly")
        self.assertEqual(code, 2, out)
        code, out = self.rep()
        self.assertEqual(code, 0, out)
        self.assertIn("Launches per budget profile", out)
        self.file.unlink()
        target = self.tmp / "elsewhere"
        target.write_text("x")
        self.file.symlink_to(target)
        self.assertEqual(self.rep("--weekly")[0], 2)
        self.assertEqual(self.rep()[0], 0)
        self.assertEqual(target.read_text(), "x")

    def test_writes_nothing_and_hides_paths(self):
        before = sorted((str(p), p.stat().st_mtime_ns) for p in self.state.rglob("*"))
        for a in (("--weekly",), ("--by", "task"), ("--json",)):
            code, out = self.rep(*a)
            self.assertEqual(code, 0, out)
            self.assertNotIn("/secret", out)
        self.assertEqual(before, sorted((str(p), p.stat().st_mtime_ns) for p in self.state.rglob("*")))

    def test_plain_report_has_no_task_ids(self):
        code, out = self.rep()
        self.assertNotIn("issue-1", out)
        self.assertNotIn("proj", out)


class AggregateTests(unittest.TestCase):
    def test_source_dedupe_keeps_the_last_line_per_bucket(self):
        import wfreport
        src = "claude:0123456789abcdef"
        evs = [good(source=src, model="m", at=ts("2026-12-07"), raw_tokens=10),
               good(source=src, model="m", at=ts("2026-12-07", 13), raw_tokens=25),
               good(source=src, model="m", at=ts("2026-12-08"), raw_tokens=5),
               {k: v for k, v in good(model="m", at=ts("2026-12-07"), raw_tokens=1).items()
                if k != "source"}]
        (row,) = wfreport.aggregate(evs, [], ["model"], {}, None, None)
        self.assertEqual(row["raw_tokens"], {"value": 31, "observed": 3})

    def test_legacy_summarize_untouched(self):
        import wfreport
        self.assertEqual(wfreport.summarize([]), {"profiles": {}, "skipped": 0})


class TranscriptTests(Base):
    """`aw metrics --transcript` (issue #62, Part 3)."""

    TEXT = "please use " + SECRET + " and ghp_" + "Z9y8" * 10

    def setUp(self):
        super().setUp()
        self.state = self.tmp / "state"
        self.file = self.state / "metrics" / "events.jsonl"
        self.tr = self.tmp / "t.jsonl"

    @staticmethod
    def line(mid, model, when, inp=1, read=0, creation=0, out=0, side=False, sid="sess-1",
             text=""):
        return json.dumps({
            "type": "assistant", "sessionId": sid, "timestamp": when, "isSidechain": side,
            "message": {"id": mid, "model": model, "content": [{"type": "text", "text": text}],
                        "usage": {"input_tokens": inp, "cache_read_input_tokens": read,
                                  "cache_creation_input_tokens": creation,
                                  "output_tokens": out}}})

    def write(self, *lines):
        self.tr.write_text("\n".join(lines) + "\n")

    def ingest(self, *extra, apply=True):
        return self.cli("metrics", "--task", "62", "--transcript", str(self.tr),
                        *(("--apply",) if apply else ()), *extra)

    def events(self):
        return wfmstore.read(self.state, __import__("time").time())

    def test_secret_text_never_stored(self):
        self.write(self.line("a", "m-a", "2026-12-07T10:00:00Z", out=4, text=self.TEXT),
                   json.dumps({"type": "user", "sessionId": "sess-1",
                               "message": {"content": self.TEXT}}))
        code, out = self.ingest()
        self.assertEqual(code, 0, out)
        raw = self.file.read_bytes()
        self.assertNotIn(b"sk-ant", raw)
        self.assertNotIn(b"ghp_", raw)
        self.assertNotIn(b"sess-1", raw)
        (ev,) = self.events()
        self.assertLessEqual(set(ev), m.ALLOWED)
        self.assertRegex(ev["source"], r"^claude:[0-9a-f]{16}$")

    def test_duplicate_ids_keep_max_output(self):
        self.write(self.line("a", "m", "2026-12-07T10:00:00Z", out=2),
                   self.line("a", "m", "2026-12-07T10:00:00Z", out=9),
                   self.line("a", "m", "2026-12-07T10:00:00Z", out=5))
        self.ingest()
        (ev,) = self.events()
        self.assertEqual((ev["output_tokens"], ev["requests"], ev["raw_tokens"]), (9, 1, 10))

    def test_two_models_and_midnight_give_four_events(self):
        self.write(self.line("a", "m-a", "2026-12-07T23:59:00Z", inp=1, out=1),
                   self.line("b", "m-b", "2026-12-07T23:59:30Z", inp=2, out=1),
                   self.line("c", "m-a", "2026-12-08T00:01:00Z", inp=3, out=1),
                   self.line("d", "m-b", "2026-12-08T00:02:00Z", inp=4, out=1))
        code, out = self.ingest(apply=False)
        self.assertEqual(code, 1, out)
        self.assertIn("4 event(s)", out)
        self.assertFalse(self.file.exists())
        self.ingest()
        evs = self.events()
        self.assertEqual(len(evs), 4)
        self.assertEqual(sum(e["raw_tokens"] for e in evs), 1 + 1 + 2 + 1 + 3 + 1 + 4 + 1)

    def test_reingest_replaces_buckets_in_report(self):
        self.write(self.line("a", "m", "2026-12-07T10:00:00Z", inp=10, out=1))
        self.ingest()
        self.write(self.line("a", "m", "2026-12-07T10:00:00Z", inp=10, out=1),
                   self.line("b", "m", "2026-12-07T11:00:00Z", inp=20, out=2))
        self.ingest()
        self.assertEqual(len(self.events()), 2)
        code, out = self.cli("report", "--by", "model", "--json")
        self.assertEqual(code, 0, out)
        (row,) = json.loads(out)["rows"]
        self.assertEqual(row["raw_tokens"]["value"], 33)
        self.assertEqual(row["requests"]["value"], 2)

    def test_subagents_count_in_tokens_not_peak(self):
        self.write(self.line("a", "m", "2026-12-07T10:00:00Z", inp=10, read=5, out=1),
                   self.line("b", "m", "2026-12-07T10:01:00Z", inp=1000, side=True, out=1))
        self.ingest()
        (ev,) = self.events()
        self.assertEqual((ev["input_tokens"], ev["peak_context"], ev["requests"]), (1010, 15, 2))
        self.assertEqual(ev["duration_s"], 60)
        self.assertNotIn("reasoning_tokens", ev)

    def test_pure_no_sidechain_peak_and_single_call(self):
        parsed = {"calls": [{"model": "m", "input": 1, "cache_read": 0, "cache_creation": 0,
                             "output": 1, "ts": ts("2026-12-07"), "sidechain": True}],
                  "session": None}
        (ev,) = m.from_transcript(parsed, {"v": 1, "task": "t", "provider": "claude", "at": NOW},
                                  "/some/path")
        self.assertNotIn("peak_context", ev)
        self.assertNotIn("duration_s", ev)

    def test_calls_without_ts_join_first_bucket(self):
        parsed = {"calls": [
            {"model": "m", "input": 1, "cache_read": 0, "cache_creation": 0, "output": 0,
             "ts": None, "sidechain": False},
            {"model": "m", "input": 2, "cache_read": 0, "cache_creation": 0, "output": 0,
             "ts": ts("2026-12-07"), "sidechain": False}], "session": "s"}
        (ev,) = m.from_transcript(parsed, {"v": 1, "task": "t", "provider": "claude", "at": NOW},
                                  "s")
        self.assertEqual((ev["requests"], ev["input_tokens"]), (2, 3))

    def test_flags_on_first_event_only(self):
        self.write(self.line("a", "m-a", "2026-12-07T10:00:00Z"),
                   self.line("b", "m-b", "2026-12-07T11:00:00Z"))
        code, out = self.ingest("--role", "planner", "--validation", "pass", "--rework", "1")
        self.assertEqual(code, 0, out)
        evs = self.events()
        self.assertEqual([("role" in e, "rework" in e) for e in evs], [(True, True), (False, False)])

    def test_refusals(self):
        self.write(self.line("a", "m", "2026-12-07T10:00:00Z"))
        for extra in (("--provider", "codex"), ("--input-tokens", "5"), ("--requests", "1"),
                      ("--peak-context", "1"), ("--duration-min", "1")):
            code, out = self.ingest(*extra)
            self.assertEqual(code, 2, (extra, out))
        self.assertEqual(self.cli("metrics", "--transcript", str(self.tr), "--apply")[0], 2)
        self.assertEqual(self.cli("metrics", "--task", "1", "--transcript",
                                  str(self.tmp / "missing"), "--apply")[0], 2)
        self.assertFalse(self.file.exists())

    def test_session_parse(self):
        import wfpcache
        p = wfpcache.parse([self.line("a", "m", "2026-12-07T10:00:00Z", sid="S").encode()])
        self.assertEqual(p["session"], "S")
        self.assertEqual(p["calls"][0]["output"], 0)
        self.assertIsNone(wfpcache.parse([])["session"])
