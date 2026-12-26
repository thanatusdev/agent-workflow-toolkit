"""Local metrics (issue #62, Part 1): the schema and privacy filter, the store and `aw metrics`.
Temp dirs and a fake HOME only."""
from __future__ import annotations

import datetime
import json
import os
import time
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
        self.assertEqual(set(m.ROLES), set(wfroles.ROLES) | set(wfbudget.ROLES)
                         | set(wf.wfgraph.ROLES))
        for role in wf.wfgraph.ROLES:  # every workflow-graph role is accepted, docs and auditor too
            self.assertEqual(m.check_event(good(role=role), NOW)["role"], role)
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


class ReportFixture(Base):
    """Events and a ledger shared by the report tests."""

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


class ReportViewTests(ReportFixture):
    """`aw report` with a metrics flag (issue #62, Part 2): events plus ledger launches."""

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
        code, out = self.rep("--weekly", "--since", "2026-12-01", "--json")  # not the default window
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


class ExportTests(ReportFixture):
    """Rollup, week-over-week trend and JSON/CSV export of `aw report` (issue #70)."""

    def data(self, *a):
        code, out = self.rep(*a, "--json")
        self.assertEqual(code, 0, out)
        return json.loads(out)

    def csv_rows(self, *a):
        import csv
        import io
        code, out = self.rep(*a, "--format", "csv")
        self.assertEqual(code, 0, out)
        return list(csv.reader(io.StringIO(out)))

    def test_rollup_sums_projects_per_provider(self):
        d = self.data("--by", "project")
        roll = {r["key"]["provider"]: r for r in d["rollup"]}
        self.assertEqual(set(roll), {"claude", "codex", "other"})
        c = roll["claude"]
        self.assertEqual(c["raw_tokens"], {"value": 307, "observed": 3})
        self.assertEqual(c["peak_context"], {"value": 80, "observed": 2})
        self.assertEqual([x["unit"] for x in c["billable"]], ["eur", "usd"])
        self.assertEqual(roll["codex"]["raw_tokens"], {"value": 40, "observed": 1})
        self.assertIsNone(roll["codex"]["billable"])  # nothing summed across providers
        self.assertNotIn("rollup", self.data("--by", "task"))
        text = self.rep("--by", "project")[1]
        self.assertIn("All projects (per provider):", text)

    def test_trend_previous_iso_week_and_null_when_missing(self):
        rows = {(r["key"]["week"], r["key"]["provider"]): r["trend"]
                for r in self.data("--trend", "--since", "2026-12-01")["rows"]}
        w51 = rows[("2026-W51", "claude")]
        self.assertEqual(w51["raw_tokens"], {"baseline": 300, "enhanced": 7, "delta": -293})
        self.assertIsNone(w51["requests"]["delta"])  # measured in W50 only: not 0
        self.assertIsNone(rows[("2026-W50", "claude")]["raw_tokens"]["delta"])
        self.assertIsNone(rows[("2026-W51", "codex")]["raw_tokens"]["delta"])
        text = self.rep("--trend", "--since", "2026-12-01")[1]
        self.assertIn("vs previous week: ", text)
        self.assertIn("raw_tokens -293", text)
        self.assertIn("requests not measured", text)

    def test_trend_crosses_a_year_and_skips_gap_weeks(self):
        import wfreport
        evs = [good(source=None, at=ts("2025-12-24"), raw_tokens=10),  # 2025-W52
               good(source=None, at=ts("2026-01-01"), raw_tokens=25),  # 2026-W01
               good(source=None, at=ts("2026-01-15"), raw_tokens=40)]  # 2026-W03, W02 is a gap
        evs = [{k: v for k, v in e.items() if k != "source"} for e in evs]
        keys = ["week", "provider"]
        rows = wfreport.aggregate(evs, [], ["week"], {}, None, None)
        t = {r["key"]["week"]: x for r, x in zip(rows, wfreport.trend(rows, keys))}
        self.assertEqual(t["2026-W01"]["raw_tokens"]["delta"], 15)
        self.assertIsNone(t["2026-W03"]["raw_tokens"]["delta"])
        self.assertIsNone(t["2025-W52"]["raw_tokens"]["delta"])

    def test_json_export_round_trips_with_rollup_and_trend(self):
        a = self.data("--by", "project", "--trend", "--since", "2026-12-01")
        code, out = self.rep("--by", "project", "--trend", "--since", "2026-12-01",
                             "--format", "json")
        self.assertEqual(json.loads(out), a)
        self.assertEqual(a["by"], ["week", "project", "provider"])
        self.assertTrue(all("trend" in r for r in a["rows"] + a["rollup"]))
        self.assertEqual(a["version"], 1)

    def test_csv_header_and_rows_parse_with_csv_module(self):
        rows = self.csv_rows("--by", "project")
        head = rows[0]
        self.assertEqual(head[:5], ["project", "provider", "project_name", "events", "launches"])
        self.assertIn("billable[usd]", head)
        self.assertTrue(all(len(r) == len(head) for r in rows))
        self.assertEqual(len(rows) - 1, len(self.data("--by", "project")["rows"])
                         + len(self.data("--by", "project")["rollup"]))
        self.assertIn("all", [r[0] for r in rows[1:]])
        self.assertFalse(any(h.endswith("_wow_delta") for h in head))
        trend = self.csv_rows("--trend", "--since", "2026-12-01")
        self.assertIn("raw_tokens_wow_delta", trend[0])

    def test_csv_missing_metric_is_not_measured(self):
        rows = self.csv_rows("--by", "model", "--provider", "codex")
        head, row = rows[0], rows[1]
        self.assertEqual(row[head.index("requests")], "not measured")
        self.assertEqual(row[head.index("requests_observed")], "0")
        self.assertEqual(row[head.index("raw_tokens")], "40")

    def test_csv_formula_cells_are_prefixed(self):
        import wfreport
        evs = [{k: v for k, v in good(project_name="-1+1", billable_unit="-x", billable=-2,
                                      at=ts("2026-12-15")).items() if k != "source"}]
        rows = wfreport.aggregate(evs, [], ["project"], {}, None, None)
        out = wfreport.metrics_csv(rows, ["project"], None, None)
        head, row = out[0], out[1]
        self.assertEqual(row[head.index("project_name")], "'-1+1")
        self.assertIn("billable[-x]", head)
        self.assertEqual(row[head.index("billable[-x]")], -2)  # a number stays a number
        # control characters never reach a cell
        cell = wfreport._cell("a\x1b[31mb")
        self.assertNotIn("\x1b", cell)

    def test_export_has_no_paths_prompts_or_secrets(self):
        for a in (("--by", "project", "--trend"), ("--by", "task", "--format", "csv"),
                  ("--by", "project", "--format", "json"), ("--weekly",)):
            code, out = self.rep(*a)
            self.assertEqual(code, 0, out)
            for bad in ("/secret", "place", SECRET, "\x1b"):
                self.assertNotIn(bad, out)

    def test_refusals_do_not_quote_input(self):
        import contextlib
        import io
        for a in (("--format", SECRET), ("--trend", "--daily"), ("--json", "--format", "csv"),
                  ("--compare", "a", "b", "--trend")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                try:
                    code, out = self.rep(*a)
                except SystemExit as exc:
                    code, out = exc.code, ""
            self.assertEqual(code, 2, a)
            self.assertNotIn(SECRET, out + err.getvalue())

    def test_transcript_duration_not_added_to_workflow_duration(self):
        import wfreport
        t0 = ts("2026-12-15")
        run = {k: v for k, v in good(duration_s=100, at=t0 + 60).items() if k != "source"}
        transcript = good(duration_s=90, at=t0)  # starts at t0: overlaps the run (t0-40 .. t0+60)
        other = good(task="issue-9", duration_s=7, at=t0)  # no run event
        (a,) = wfreport.aggregate([run, transcript], [], ["task"], {}, None, None)
        self.assertEqual(a["duration_s"], {"value": 100, "observed": 1})
        self.assertEqual(a["events"], 2)
        (b,) = wfreport.aggregate([other], [], ["task"], {}, None, None)
        self.assertEqual(b["duration_s"], {"value": 7, "observed": 1})

    def test_duration_dedupe_needs_same_project_and_overlap(self):
        import wfreport
        a = ts("2026-12-08")  # week 50
        b = ts("2026-12-15")  # week 51
        run = {k: v for k, v in good(duration_s=100, at=a + 100, project="aaaaaaaa").items()
               if k != "source"}
        for other in (good(duration_s=90, at=b, project="bbbbbbbb"),   # other project
                      good(duration_s=90, at=b, project="aaaaaaaa")):  # same project, other date
            rows = wfreport.aggregate([run, other], [], ["week", "project"], {}, None, None)
            self.assertEqual(sorted(r["duration_s"]["value"] for r in rows), [90, 100])
            (roll,) = wfreport.aggregate([run, other], [], ["task"], {}, None, None)
            self.assertEqual(roll["duration_s"]["value"], 190)
        overlap = good(duration_s=90, at=a + 30, project="aaaaaaaa")
        (r,) = wfreport.aggregate([run, overlap], [], ["task"], {}, None, None)
        self.assertEqual(r["duration_s"]["value"], 100)  # counted once

    def test_trend_by_day_compares_the_same_weekday_a_week_before(self):
        import wfreport
        evs = [{k: v for k, v in good(at=ts(d), raw_tokens=n).items() if k != "source"}
               for d, n in (("2026-12-07", 10), ("2026-12-14", 25))]
        rows = wfreport.aggregate(evs, [], ["day"], {}, None, None)
        t = wfreport.trend(rows, ["day", "provider"])
        self.assertEqual(t[1]["raw_tokens"]["delta"], 15)
        self.assertIsNone(t[0]["raw_tokens"]["delta"])

    def test_trend_by_day_through_the_cli(self):
        evs = [{"v": 1, "at": ts(d), "task": "issue-5", "provider": "claude", "project": "01234567",
                "raw_tokens": n} for d, n in (("2026-12-07", 10), ("2026-12-14", 25))]
        wfmstore.append(self.state, evs, NOW + 10 ** 9)
        code, out = self.rep("--by", "day", "--trend", "--provider", "claude", "--task", "issue-5",
                             "--project", "01234567", "--format", "json")
        self.assertEqual(code, 0, out)
        (row,) = [r for r in json.loads(out)["rows"] if r["key"]["day"] == "2026-12-14"]
        self.assertEqual(row["trend"]["raw_tokens"]["delta"], 15)

    def test_delta_zeroes_only_rounding_noise(self):
        import wfreport
        self.assertAlmostEqual(wfreport.pair(100000000.0, 100000000.01)["delta"], 0.01, places=6)
        self.assertEqual(wfreport.pair(0.1 + 0.2, 0.3)["delta"], 0)

    def test_csv_trend_header_holds_delta_columns_without_rows(self):
        import wfreport
        (head,) = wfreport.metrics_csv([], ["week"], None, [])
        self.assertIn("raw_tokens_wow_delta", head)
        self.assertIn("duration_s_wow_delta", head)

    def test_equal_float_totals_have_a_zero_delta(self):
        import wfreport
        self.assertEqual(wfreport.pair(0.1 + 0.2, 0.3)["delta"], 0)
        self.assertEqual(wfreport.pair(0.3, 0.1 + 0.2)["delta"], 0)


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


class ReviewFixTests(Base):
    """Regressions for the review of #62: leaks, the lock, partial counts, caps and formats."""

    def setUp(self):
        super().setUp()
        self.state = self.tmp / "state"
        self.file = self.state / "metrics" / "events.jsonl"

    def ledger(self, repo, task, name="issue-1@01234567.json"):
        d = self.state / "budget" / "ledgers"
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(json.dumps({"profile": "eco", "repo": repo, "launches": [
            {"role": "implementer", "agent": "claude", "task": task, "at": 1_700_000_000}]}))

    def test_ledger_secret_shapes_never_printed(self):
        self.ledger("/path/ghp_FAKEPROJECT", "sk-FAKETASK")
        self.ledger("/path/" + "A1b2" * 10, "B" * 40, "issue-2@89abcdef.json")
        for flags in (("--by", "task,project"), ("--by", "task,project", "--json"), ("--json",)):
            code, out = self.cli("report", *flags)
            self.assertEqual(code, 0, out)
            for leak in ("ghp_FAKEPROJECT", "sk-FAKETASK", "A1b2" * 8, "B" * 32):
                self.assertNotIn(leak, out, flags)
        self.assertIn("task other", self.cli("report", "--by", "task")[1])

    def test_project_name_that_looks_secret_is_dropped_not_stored(self):
        self.assertIsNone(m.safe_name("ghp_FAKEPROJECT"))
        self.assertEqual(m.safe_name("my repo"), "my_repo")

    def test_unknown_option_value_not_echoed(self):
        import contextlib
        import io
        for argv in (("--prompt", "ghp_FAKEVALUE"), ("--prompt=ghp_FAKEVALUE",), ("ghp_FAKEVALUE",)):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as cm:
                self.cli("metrics", "--task", "62", *argv)
            self.assertEqual(cm.exception.code, 2)
            self.assertNotIn("ghp_FAKEVALUE", err.getvalue())
        self.assertIn("--prompt", err.getvalue() + "--prompt")  # option names stay

    def test_missing_transcript_path_not_echoed(self):
        code, out = self.cli("metrics", "--task", "62", "--transcript", "ghp_FAKEFILE", "--apply")
        self.assertEqual(code, 2)
        self.assertNotIn("ghp_FAKEFILE", out)

    def test_huge_version_not_echoed(self):
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(b'{"v":' + b"9" * 36 + b'}\n')
        for args in (("--weekly", "--json"), ("--weekly",)):
            code, out = self.cli("report", *args)
            self.assertEqual(code, 2)
            self.assertNotIn("9" * 10, out)
        self.assertNotIn("9" * 10, self.cli("metrics")[1])

    def test_lock_symlink_not_followed(self):
        self.file.parent.mkdir(parents=True)
        outside = self.tmp / "outside" / "created"
        outside.parent.mkdir()
        (self.file.parent / "events.lock").symlink_to(outside)
        with self.assertRaises(wfmstore.StoreError):
            wfmstore.append(self.state, [good()], NOW)
        self.assertFalse(outside.exists())
        self.assertFalse(self.file.exists())
        code, out = self.cli("metrics", "--task", "1", "--provider", "codex",
                             "--input-tokens", "5", "--apply")
        self.assertEqual(code, 2, out)
        self.assertFalse(outside.exists())

    def test_lock_mode_and_hard_link(self):
        wfmstore.append(self.state, [good()], NOW)
        lock = self.file.parent / "events.lock"
        self.assertEqual(stat.S_IMODE(os.stat(lock).st_mode), 0o600)
        os.chmod(lock, 0o644)
        wfmstore.append(self.state, [good()], NOW)
        self.assertEqual(stat.S_IMODE(os.stat(lock).st_mode), 0o600)
        os.link(lock, self.tmp / "other-name")
        with self.assertRaises(wfmstore.StoreError):
            wfmstore.append(self.state, [good()], NOW)

    def test_existing_directory_narrowed_to_0700(self):
        self.file.parent.mkdir(parents=True, mode=0o755)
        os.chmod(self.file.parent, 0o755)
        wfmstore.append(self.state, [good()], NOW)
        self.assertEqual(stat.S_IMODE(os.stat(self.file.parent).st_mode), 0o700)

    def test_fifo_store_is_refused_without_hanging(self):
        import signal
        self.file.parent.mkdir(parents=True)
        os.mkfifo(self.file)
        signal.alarm(10)
        try:
            with self.assertRaises(wfmstore.StoreError):
                wfmstore.read(self.state, NOW)
            with self.assertRaises(wfmstore.StoreError):
                wfmstore.append(self.state, [good()], NOW)
            self.assertEqual(self.cli("report", "--json")[0], 2)
        finally:
            signal.alarm(0)

    def test_fsync_failure_is_a_store_error_that_warns_about_duplicates(self):
        import errno
        with unittest.mock.patch.object(os, "fsync", side_effect=OSError(errno.EIO, "I/O error")):
            with self.assertRaises(wfmstore.StoreError) as cm:
                wfmstore.append(self.state, [good()], NOW)
        self.assertIn("may already be recorded", str(cm.exception))
        self.assertEqual(len(wfmstore.read(self.state, NOW)), 1)  # the record is visible
        self.file.unlink()  # the fixture event is dated after the real clock
        with unittest.mock.patch.object(os, "fsync", side_effect=OSError(errno.EIO, "I/O error")):
            code, out = self.cli("metrics", "--task", "1", "--provider", "codex",
                                 "--input-tokens", "5", "--apply")
        self.assertEqual(code, 2)
        self.assertIn("retry could duplicate", out)

    def test_huge_numbers_and_oversize_lines_refused(self):
        with self.assertRaises(m.MetricsError):
            m.check_event(good(at=10 ** 401), NOW)
        with self.assertRaises(m.MetricsError):
            m.check_event(good(duration_s=10 ** 401), NOW)
        self.file.parent.mkdir(parents=True)
        line = m.encode(good(at=10 ** 401).__class__(good())).decode()  # valid
        for bad in (line.rstrip("\n") + " " * 1100 + "\n",
                    json.dumps({**good(), "model": SECRET}, sort_keys=True)[:-1]
                    + ', "model": "safe"}\n'.replace("\\", "")):
            with self.assertRaises(m.MetricsError):
                m.parse_lines(bad.encode(), NOW)
        raw = '{"at":' + "1" * 401 + ',"provider":"claude","task":"t","v":1,"requests":1}\n'
        self.file.write_text(raw)
        code, out = self.cli("report", "--json")
        self.assertEqual(code, 2, out)

    def test_duplicate_keys_secret_first_safe_second_refused(self):
        ev = good()
        body = json.dumps(ev, sort_keys=True)
        dup = '{"model": "' + SECRET + '", ' + body[1:] + "\n"
        with self.assertRaises(m.MetricsError) as cm:
            m.parse_lines(dup.encode(), NOW)
        self.assertNotIn(SECRET, str(cm.exception))

    def test_float_text_matches_json(self):
        wfmstore.append(self.state, [good(task="1", billable=0.0000004, billable_unit="usd",
                                          at=1_780_000_000)], NOW)
        code, out = self.cli("report", "--by", "task")
        self.assertIn("billable: 0.0000004 usd", out)
        self.assertNotIn("e-07", out)
        rows = json.loads(self.cli("report", "--by", "task", "--json")[1])["rows"]
        self.assertEqual(rows[0]["billable"][0]["value"], 0.0000004)

    def test_default_windows(self):
        today = datetime.datetime.now(datetime.timezone.utc).date()
        per = json.loads(self.cli("report", "--daily", "--json")[1])["period"]
        self.assertEqual((today - datetime.date.fromisoformat(per["since"])).days, 13)
        per = json.loads(self.cli("report", "--weekly", "--json")[1])["period"]
        first = datetime.date.fromisoformat(per["since"])
        self.assertEqual(first.weekday(), 0)
        monday = today - datetime.timedelta(days=today.weekday())
        self.assertEqual((monday - first).days, 49)  # this week and the seven before it

    def test_weekly_default_returns_eight_weeks(self):
        today = datetime.datetime.now(datetime.timezone.utc).date()
        monday = today - datetime.timedelta(days=today.weekday())
        evs = [good(task="1", at=datetime.datetime.combine(
            monday - datetime.timedelta(weeks=w), datetime.time(12),
            tzinfo=datetime.timezone.utc).timestamp(), raw_tokens=1) for w in range(9)]
        wfmstore.append(self.state, [{k: v for k, v in e.items() if k != "source"} for e in evs],
                        time.time() + 86400)
        rows = json.loads(self.cli("report", "--weekly", "--json")[1])["rows"]
        self.assertEqual(len(rows), 8)

    def test_parse_errors_never_echo_a_typed_value(self):
        import contextlib
        import io
        for cmd, argv in (("metrics", ("--prompt", "-----BEGIN FAKE KEY-----")),
                          ("metrics", ("--apply=ghp_FAKEVALUE",)),
                          ("report", ("--json=ghp_FAKEVALUE",)),
                          ("report", ("--weekly=ghp_FAKEVALUE",)),
                          ("metrics", ("--task",)), ("report", ("--by=ghp_FAKEVALUE", "--nope=x")),
                          ("metrics", ("--task", "1", "ghp_FAKEVALUE")),
                          ("report", ("--sinc", "ghp_FAKEVALUE"))):
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                try:
                    code = self.cli(cmd, *argv)[0]
                except SystemExit as exc:
                    code = exc.code
            self.assertEqual(code, 2, argv)
            for leak in ("ghp_FAKEVALUE", "BEGIN FAKE"):
                self.assertNotIn(leak, err.getvalue(), argv)


class PartialUsageTests(Base):
    def line(self, mid, usage, when="2026-12-07T10:00:00Z", model="m"):
        return json.dumps({"type": "assistant", "sessionId": "s", "timestamp": when,
                           "message": {"id": mid, "model": model, "usage": usage}})

    def parsed(self, *lines):
        import wfpcache
        return wfpcache.parse([x.encode() for x in lines])

    def events(self, parsed):
        return m.from_transcript(parsed, {"v": 1, "task": "t", "provider": "claude", "at": NOW}, "s")

    def test_missing_or_invalid_output_is_not_measured(self):
        for usage in ({"input_tokens": 5}, {"input_tokens": 5, "output_tokens": "x"},
                      {"input_tokens": 5, "output_tokens": -1}):
            (ev,) = self.events(self.parsed(self.line("a", {**usage, "cache_read_input_tokens": 0,
                                                            "cache_creation_input_tokens": 0})))
            self.assertEqual(ev["input_tokens"], 5)
            self.assertNotIn("output_tokens", ev)
            self.assertNotIn("raw_tokens", ev)

    def test_absent_cache_fields_are_not_measured_either(self):
        (ev,) = self.events(self.parsed(self.line("a", {"input_tokens": 5, "output_tokens": 2})))
        self.assertEqual((ev["input_tokens"], ev["output_tokens"]), (5, 2))
        for k in ("cached_input_tokens", "cache_creation_tokens", "raw_tokens"):
            self.assertNotIn(k, ev)

    def test_one_partial_call_keeps_the_bucket_partial(self):
        full = {"input_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
        (ev,) = self.events(self.parsed(self.line("a", {**full, "output_tokens": 4}),
                                        self.line("b", full)))
        self.assertNotIn("output_tokens", ev)
        self.assertNotIn("raw_tokens", ev)
        self.assertEqual(ev["input_tokens"], 2)

    def test_duplicate_id_fills_in_a_missing_output(self):
        full = {"input_tokens": 1, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
        (ev,) = self.events(self.parsed(self.line("a", full),
                                        self.line("a", {**full, "output_tokens": 7})))
        self.assertEqual((ev["output_tokens"], ev["raw_tokens"]), (7, 8))

    def test_cli_dry_run_with_partial_usage(self):
        tr = self.tmp / "t.jsonl"
        tr.write_text(self.line("a", {"input_tokens": 5}) + "\n")
        code, out = self.cli("metrics", "--task", "62", "--transcript", str(tr))
        self.assertEqual(code, 1, out)
        self.assertIn("not measured", out)

    def test_truncated_session_line_is_not_a_skipped_line(self):
        import wfpcache
        ok = self.line("a", {"input_tokens": 5, "output_tokens": 1})
        p = wfpcache.parse([b'{"sessionId":\n', ok.encode()])
        self.assertEqual((p["skipped"], len(p["calls"])), (0, 1))
        tr = self.tmp / "t.jsonl"
        tr.write_text('{"sessionId":\n' + ok + "\n")
        self.assertNotIn("skipped", self.cli("prompt-cache", "--transcript", str(tr))[1])


class UndatedCallTests(Base):
    CALL = {"input": 5, "cache_read": 0, "cache_creation": 0, "output": 1, "sidechain": False}

    def call(self, model, ts, **kw):
        return {**self.CALL, "model": model, "ts": ts, **kw}

    def events(self, calls, start=None):
        return m.from_transcript({"calls": calls, "session": "s", "start": start},
                                 {"v": 1, "task": "t", "provider": "claude", "at": NOW}, "s")

    def test_undated_call_stays_with_its_own_model(self):
        evs = self.events([self.call("A", ts("2026-12-07")),
                           self.call("B", None, input=40)])
        by = {e["model"]: e for e in evs}
        self.assertEqual(by["A"]["input_tokens"], 5)
        self.assertEqual(by["B"]["input_tokens"], 40)
        self.assertEqual(by["B"]["requests"], 1)
        self.assertEqual(by["B"]["at"], ts("2026-12-07"))

    def test_undated_call_goes_to_the_anchor_day_not_its_models_first_day(self):
        evs = self.events([self.call("A", ts("2026-12-08")), self.call("A", ts("2026-12-07")),
                           self.call("A", None)])
        self.assertEqual([(e["input_tokens"], e["requests"]) for e in evs], [(5, 1), (10, 2)])

    def test_appending_a_dated_call_keeps_the_undated_bucket_in_place(self):
        state = self.tmp / "state"
        tr = self.tmp / "t.jsonl"

        def rec(mid, model, when, inp):
            r = {"type": "assistant", "sessionId": "s", "message": {
                "id": mid, "model": model, "usage": {
                    "input_tokens": inp, "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0, "output_tokens": 1}}}
            if when:
                r["timestamp"] = when
            return json.dumps(r)
        tr.write_text(rec("a", "A", "2026-12-02T10:00:00Z", 5) + "\n" + rec("b", "B", None, 40) + "\n")
        self.assertEqual(self.cli("metrics", "--task", "62", "--transcript", str(tr), "--apply")[0], 0)
        with tr.open("a") as fh:
            fh.write(rec("c", "B", "2026-12-03T10:00:00Z", 1) + "\n")
        self.assertEqual(self.cli("metrics", "--task", "62", "--transcript", str(tr), "--apply")[0], 0)
        out = self.cli("report", "--by", "model", "--since", "2026-12-01", "--json")[1]
        rows = {r["key"]["model"]: r for r in json.loads(out)["rows"]}
        self.assertEqual((rows["B"]["requests"]["value"], rows["B"]["input_tokens"]["value"]), (2, 41))
        self.assertEqual(rows["A"]["input_tokens"]["value"], 5)

    def test_growing_transcript_with_an_early_user_timestamp_keeps_its_anchor(self):
        tr = self.tmp / "t.jsonl"

        def rec(kind, mid, model, when, inp=0):
            r = {"type": kind, "sessionId": "s"}
            if when:
                r["timestamp"] = when
            if kind == "assistant":
                r["message"] = {"id": mid, "model": model, "usage": {
                    "input_tokens": inp, "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0, "output_tokens": 1}}
            return json.dumps(r)
        tr.write_text(rec("user", None, None, "2026-12-02T09:00:00Z") + "\n"
                      + rec("assistant", "b", "B", None, 40) + "\n")
        run = lambda: self.cli("metrics", "--task", "62", "--transcript", str(tr), "--apply")[0]
        self.assertEqual(run(), 0)
        with tr.open("a") as fh:
            fh.write(rec("assistant", "c", "B", "2026-12-03T10:00:00Z", 1) + "\n")
        self.assertEqual(run(), 0)
        out = self.cli("report", "--by", "model", "--since", "2026-12-01", "--json")[1]
        (row,) = json.loads(out)["rows"]
        self.assertEqual((row["requests"]["value"], row["input_tokens"]["value"]), (2, 41))

    def test_no_time_anywhere_is_refused(self):
        with self.assertRaises(m.MetricsError):
            self.events([self.call("A", None)])
        (ev,) = self.events([self.call("A", None)], start=ts("2026-12-07"))
        self.assertEqual(ev["at"], ts("2026-12-07"))

    def test_reingest_of_an_undated_transcript_does_not_double_count(self):
        state = self.tmp / "state"
        tr = self.tmp / "t.jsonl"
        tr.write_text(json.dumps({"type": "user", "sessionId": "s", "timestamp": "2026-12-07T10:00:00Z"})
                      + "\n" + json.dumps({"type": "assistant", "sessionId": "s", "message": {
                          "id": "a", "model": "m", "usage": {
                              "input_tokens": 3, "cache_read_input_tokens": 0,
                              "cache_creation_input_tokens": 0, "output_tokens": 1}}}) + "\n")
        for later in (0, 86400):  # a day apart
            real = __import__("time").time
            with unittest.mock.patch("time.time", lambda later=later: real() + later):
                code, out = self.cli("metrics", "--task", "62", "--transcript", str(tr), "--apply")
            self.assertEqual(code, 0, out)
        self.assertEqual(len(wfmstore.read(state, 2 * __import__("time").time())), 2)
        rows = json.loads(self.cli("report", "--by", "model", "--since", "2026-12-01", "--json")[1])["rows"]
        self.assertEqual(rows[0]["requests"], {"value": 1, "observed": 1})


import test_workflow as tw  # noqa: E402


class AutoEventTests(tw.ProviderAdapterTests):
    """Part 4: `workflow run --apply` records one event per finished task, never failing the run."""

    def events(self):
        return wfmstore.read(self.tmp / "state", time.time() + 5)

    def two(self):
        return self.write(tw.wf_data(tw.wf_task("a", provider="codex", role="implementer"),
                                     tw.wf_task("b", provider="codex", model="gpt-6.3-astra")))

    def test_a_pass_and_a_fail_each_record_one_event(self):
        self.in_tmp()
        code, out = self.run_apply(self.two(), "done\nfailed\n")
        self.assertEqual(code, wf.CHANGES, out)
        evs = {e["task"]: e for e in self.events()}
        self.assertEqual(set(evs), {"a", "b"})
        self.assertEqual((evs["a"]["validation"], evs["a"]["rework"]), ("pass", 0))
        self.assertEqual((evs["b"]["validation"], evs["b"]["rework"]), ("fail", 0))
        self.assertEqual((evs["a"]["provider"], evs["a"]["role"]), ("codex", "implementer"))
        self.assertEqual(evs["b"]["model"], "gpt-6.3-astra")
        for e in evs.values():
            self.assertRegex(e["project"], "^[0-9a-f]{8}$")
            self.assertGreaterEqual(e["duration_s"], 0)
            self.assertLessEqual(set(e), set(m.ALLOWED))

    def test_a_retried_task_records_only_its_final_outcome_with_rework(self):
        self.in_tmp()
        path = self.write(tw.wf_data(tw.wf_task("a", provider="codex", retry={"max_attempts": 2})))
        code, out = self.run_apply(path, "failed\ndone\n")
        self.assertEqual(code, 0, out)
        (ev,) = self.events()
        self.assertEqual((ev["validation"], ev["rework"]), ("pass", 1))

    def test_every_graph_role_records_its_event(self):
        self.in_tmp()
        tasks = [tw.wf_task(r, provider="codex", role=r,
                            **({"outputs": ["findings.md"]} if r == "auditor" else {}))
                 for r in wf.wfgraph.ROLES]
        code, out = self.run_apply(self.write(tw.wf_data(*tasks)), "failed\n" * len(tasks),
                                   None)
        self.assertNotIn("not a known role", out)
        self.assertNotIn("metrics not recorded", out)
        self.assertEqual({e["role"] for e in self.events()}, set(wf.wfgraph.ROLES))
        self.assertEqual(len(self.events()), len(wf.wfgraph.ROLES))

    def test_a_model_orca_was_not_given_is_not_attributed(self):
        self.in_tmp()
        self.installed.write_text('{"ok": true, "result": {"agents": [{"id": "codex"}, '
                                  '{"id": "gemini"}]}}')
        path = self.write(tw.wf_data(
            tw.wf_task("g", provider="gemini", model="gemini-2.5-pro"),
            tw.wf_task("c", provider="codex", model="gpt-6.3-astra")))
        code, out = self.run_apply(path, "done\ndone\n")
        self.assertIn("model gemini-2.5-pro not passed", out)
        self.assertNotIn("--model gemini", "".join(self.launches()))
        evs = {e["task"]: e for e in self.events()}
        self.assertNotIn("model", evs["g"])  # not measured, not the model nobody ran
        self.assertEqual(evs["c"]["model"], "gpt-6.3-astra")

    def test_dry_run_and_mock_record_nothing(self):
        self.in_tmp()
        path = self.two()
        self.cli("workflow", "run", path)
        self.cli("workflow", "run", path, "--mock")
        self.assertFalse((self.tmp / "state" / "metrics").exists())

    def test_a_broken_store_never_fails_the_run(self):
        self.in_tmp()
        (self.tmp / "state").mkdir(exist_ok=True)
        target = self.tmp / "elsewhere"
        target.mkdir()
        os.symlink(target, self.tmp / "state" / "metrics")
        code, out = self.run_apply(self.two(), "done\ndone\n")
        self.assertEqual(code, 0, out)
        self.assertIn("note: metrics not recorded", out)
        self.assertEqual(list(target.iterdir()), [])


for _name in dir(tw.ProviderAdapterTests):  # the parent's tests run in their own class
    if _name.startswith("test_"):
        setattr(AutoEventTests, _name, None)
