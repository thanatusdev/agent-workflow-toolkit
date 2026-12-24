"""Tests for scripts/wfwatch.py (detectors, failure history, report)."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import wfwatch  # noqa: E402

H1, H2 = "a" * 40, "b" * 40


def ch(*paths):
    return {p: "M" for p in paths}


class ChangedTests(unittest.TestCase):
    def test_changed_merges_untracked(self):
        got = wfwatch.changed(b"M\0a.py\0D\0b.py\0", b"new.py\0a.py\0")
        self.assertEqual(got, {"a.py": "M", "b.py": "D", "new.py": "?"})

    def test_empty(self):
        self.assertEqual(wfwatch.changed(b"", b""), {})


class ScopeTests(unittest.TestCase):
    def test_covered_forms(self):
        self.assertTrue(wfwatch.covered("a/b.py", ["a/b.py"]))
        self.assertTrue(wfwatch.covered("a/b/c.py", ["a/"]))
        self.assertTrue(wfwatch.covered("a/b/c.py", ["a/*/c.py"]))
        self.assertFalse(wfwatch.covered("ab/c.py", ["a/"]))
        self.assertFalse(wfwatch.covered("a/b.py", ["a"]))  # not a glob, not a dir prefix

    def test_out_of_scope_lists_paths_and_untracked(self):
        t = wfwatch.out_of_scope({"src/a.py": "M", "other/x.py": "?"}, ["src/"])
        self.assertEqual(t["kind"], "out-of-scope")
        self.assertEqual(t["evidence"], ["other/x.py"])

    def test_in_scope_or_no_owns_is_none(self):
        self.assertIsNone(wfwatch.out_of_scope(ch("src/a.py"), ["src/"]))
        self.assertIsNone(wfwatch.out_of_scope(ch("src/a.py"), []))

    def test_cap_reports_count(self):
        files = ch(*[f"x/{i:03}.py" for i in range(30)])
        ev = wfwatch.out_of_scope(files, ["src/"])["evidence"]
        self.assertEqual(len(ev), wfwatch.PATH_LIST_CAP + 1)
        self.assertIn("10 more", ev[-1])


class SensitiveTests(unittest.TestCase):
    def hit(self, path, extra=()):
        return wfwatch.sensitive(ch(path), extra)

    def test_tokens(self):
        self.assertEqual(wfwatch.path_tokens("src/AuthService.java"), ["src", "auth", "service", "java"])
        self.assertEqual(wfwatch.path_tokens("a/JWTToken_x-y.py"), ["a", "jwt", "token", "x", "y", "py"])

    def test_matches(self):
        for p in ("src/auth/x.py", "AuthService.java", "db/migrations/001.sql", "k.pem", "id.key",
                  ".env.local", "web/login_page.ts", "a/b/data.sql"):
            self.assertIsNotNone(self.hit(p), p)

    def test_whole_tokens_only(self):
        self.assertIsNone(self.hit("src/tokenizer.py"))
        self.assertIsNone(self.hit("src/authority.py"))

    def test_extra_glob_and_evidence(self):
        t = self.hit("billing/pay.py", ["billing/*"])
        self.assertEqual(t["kind"], "sensitive-path")
        self.assertIn("billing/pay.py: --sensitive billing/*", t["evidence"])
        self.assertIn("src/auth/x.py: word 'auth'", self.hit("src/auth/x.py")["evidence"])


def diff(path, hunk, removed, added=()):
    body = "".join(f"-{l}\n" for l in removed) + "".join(f"+{l}\n" for l in added)
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{hunk}\n{body}"


class InterfaceTests(unittest.TestCase):
    def fire(self, path, removed, added=(), hunk="@@ -10,1 +10,1 @@"):
        return wfwatch.interface(diff(path, hunk, removed, added), False, ch(path))

    def test_python(self):
        t = self.fire("m.py", ["def run(x):"], ["def run(x, y):"])
        self.assertEqual(t["kind"], "interface-change")
        self.assertEqual(t["evidence"], ["m.py:10: def run(x):"])
        self.assertIsNone(self.fire("m.py", ["def _x():"]))
        self.assertIsNone(self.fire("m.py", [], ["def run():"], "@@ -10,0 +11,1 @@"))
        self.assertIsNotNone(self.fire("m.py", ["class Api:"]))
        self.assertIsNone(self.fire("m.py", ["        def deep(self):"]))
        self.assertIsNotNone(self.fire("m.py", ["    def method(self):"]))

    def test_other_languages(self):
        cases = {"a.ts": "export function f() {}", "a.go": "func Run() {}",
                 "b.go": "type Config struct {", "a.rs": "pub fn go() {}",
                 "A.java": "    public void run() {", "A.cs": "public class A {"}
        for path, line in cases.items():
            self.assertIsNotNone(self.fire(path, [line]), path)
        self.assertIsNone(self.fire("a.go", ["func run() {}"]))
        self.assertIsNone(self.fire("a.rs", ["fn go() {}"]))
        self.assertIsNone(self.fire("a.ts", ["const x = 1"]))

    def test_line_number_advances_per_removed_line(self):
        t = self.fire("m.py", ["x = 1", "def run():"])
        self.assertEqual(t["evidence"], ["m.py:11: def run():"])

    def test_long_line_cut(self):
        t = self.fire("m.py", ["def run(" + "a" * 300 + "):"])
        self.assertLessEqual(len(t["evidence"][0]), len("m.py:10: ") + wfwatch.LINE_CAP)

    def test_schema_file(self):
        for p in ("api/x.proto", "a.graphql", "s.schema.json", "docs/openapi.yaml"):
            t = wfwatch.interface("", False, ch(p))
            self.assertIn(f"{p}: schema file changed", t["evidence"])
        self.assertIsNone(wfwatch.interface("", False, ch("a.py", "package.json")))

    def test_truncated_fails_closed(self):
        t = wfwatch.interface("", True, ch("a.py"))
        self.assertIn("diff larger than 2 MiB, not scanned", t["evidence"])

    def test_deleted_file_diff_is_read(self):
        d = ("diff --git a/m.py b/m.py\n--- a/m.py\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-def run():\n")
        self.assertIsNotNone(wfwatch.interface(d, False, ch("m.py")))


class FingerprintTests(unittest.TestCase):
    def test_normalizes_noise(self):
        a = "\x1b[31mFAIL\x1b[0m at 0x7ffd12 in 0.12s /tmp/tmpab12/x.py 2026-01-02T03:04:05Z"
        b = "FAIL at 0xdeadbeef in 13.4s /tmp/tmpzz99/x.py 2027-05-06T07:08:09+00:00"
        self.assertEqual(wfwatch.failure_fp(a), wfwatch.failure_fp(b))
        self.assertEqual(wfwatch.failure_fp("a  b\n c"), wfwatch.failure_fp("a b c"))
        self.assertEqual(wfwatch.failure_fp("/var/folders/x/y/T/t1 bad"),
                         wfwatch.failure_fp("/var/folders/q/r/T/t2 bad"))

    def test_different_failures_differ(self):
        self.assertNotEqual(wfwatch.failure_fp("AssertionError: 1"), wfwatch.failure_fp("KeyError: x"))

    def test_cmd_key(self):
        self.assertEqual(len(wfwatch.cmd_key("pytest")), 64)
        self.assertNotEqual(wfwatch.cmd_key("a"), wfwatch.cmd_key("b"))


def hist(*runs):
    return {"version": 1, "task": "t", "runs": list(runs)}


def run(results, head=H1, at="2026-01-01T00:00:00Z"):
    return wfwatch.make_run(results, head, "manual", at)


class CheckTriggerTests(unittest.TestCase):
    def kinds(self, ts):
        return [t["kind"] for t in ts]

    def test_passing_is_silent(self):
        self.assertEqual(wfwatch.check_triggers([("pytest", True, "")], hist()), [])

    def test_first_failure_is_not_regression(self):
        ts = wfwatch.check_triggers([("pytest", False, "boom")], hist())
        self.assertEqual(self.kinds(ts), ["failing-check"])
        self.assertTrue(ts[0]["evidence"][0].startswith("command: check 1 (id "))
        self.assertNotIn("pytest", json.dumps(ts))
        self.assertFalse(any("regression" in e for e in ts[0]["evidence"]))
        self.assertNotIn("boom", json.dumps(ts))

    def test_regression_names_last_pass(self):
        h = hist(run([("pytest", True, "")], head=H2, at="2026-02-02T00:00:00Z"))
        ts = wfwatch.check_triggers([("pytest", False, "boom")], h)
        self.assertIn("regression: passed at bbbbbbbbb 2026-02-02T00:00:00Z", ts[0]["evidence"])

    def test_repeat_needs_same_fingerprint(self):
        h = hist(run([("pytest", False, "KeyError: a")]))
        same = wfwatch.check_triggers([("pytest", False, "KeyError: a")], h)
        self.assertEqual(self.kinds(same), ["failing-check", "repeated-failure"])
        self.assertIn("same failure 2 times (this run included)", same[1]["evidence"])
        other = wfwatch.check_triggers([("pytest", False, "ValueError: b")], h)
        self.assertEqual(self.kinds(other), ["failing-check"])

    def test_repeat_ignores_other_commands(self):
        h = hist(run([("ruff", False, "boom")]))
        self.assertEqual(self.kinds(wfwatch.check_triggers([("pytest", False, "boom")], h)),
                         ["failing-check"])

    def test_repeat_across_durations(self):
        h = hist(run([("pytest", False, "FAIL in 0.12s")]))
        ts = wfwatch.check_triggers([("pytest", False, "FAIL in 9.80s")], h)
        self.assertIn("repeated-failure", self.kinds(ts))

    def test_no_argument_or_output_is_echoed(self):
        cmd, out = "check-bad DEMO_ARG --token=s3cret", "ran-bad DEMO_OUT"
        h = hist(run([(cmd, False, out)]))
        ts = wfwatch.check_triggers([(cmd, False, out)], h)
        self.assertEqual(self.kinds(ts), ["failing-check", "repeated-failure"])
        text = json.dumps(ts) + json.dumps(wfwatch.report("t", H1, H2, "manual", ts, [],
                                                          [(cmd, False, out)]))
        for leak in ("DEMO_ARG", "s3cret", "DEMO_OUT", "ran-bad"):
            self.assertNotIn(leak, text)
        self.assertNotIn("check-bad", text)  # not even the program name
        self.assertIn("check 1", text)


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "watchdog" / "t.json"

    def test_missing_is_fresh(self):
        self.assertEqual(wfwatch.load_history(self.path, "t"), hist())

    def test_roundtrip_private_and_hashes_only(self):
        doc = wfwatch.append_run(hist(), run([("secret-cmd --token=abc", False, "leaky output")]))
        wfwatch.save_history(self.path, doc)
        self.assertEqual(os.stat(self.path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(self.path.parent).st_mode & 0o777, 0o700)
        raw = self.path.read_text()
        self.assertNotIn("secret-cmd", raw)
        self.assertNotIn("leaky", raw)
        self.assertEqual(wfwatch.load_history(self.path, "t"), doc)
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["t.json"])

    def test_keeps_last_50_runs(self):
        doc = hist()
        for i in range(60):
            doc = wfwatch.append_run(doc, run([("c", True, "")], at=f"t{i}"))
        self.assertEqual(len(doc["runs"]), 50)
        self.assertEqual(doc["runs"][0]["at"], "t10")

    def test_byte_cap_drops_oldest(self):
        doc = hist()
        big = [(f"c{i}", False, f"x{i}") for i in range(40)]
        for i in range(50):
            doc = wfwatch.append_run(doc, run(big, at=f"t{i:02}"))
        self.assertLessEqual(len(json.dumps(doc, separators=(",", ":"))), wfwatch.HISTORY_BYTES)
        self.assertEqual(doc["runs"][-1]["at"], "t49")
        self.assertLess(len(doc["runs"]), 50)

    def test_append_does_not_mutate_input(self):
        before = hist()
        wfwatch.append_run(before, run([("c", True, "")]))
        self.assertEqual(before["runs"], [])

    def refused(self, content=None, key="t"):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if content is not None:
            self.path.write_text(content)
        with self.assertRaises(wfwatch.WatchError):
            wfwatch.load_history(self.path, key)
        if content is not None:
            self.assertEqual(self.path.read_text(), content)  # never reset

    def test_refusals(self):
        self.refused("{not json")
        self.refused(json.dumps({"version": 2, "task": "t", "runs": []}))
        self.refused(json.dumps({"version": 1, "task": "other", "runs": []}))
        self.refused(json.dumps({"version": 1, "task": "t", "runs": [{"head": 1}]}))
        self.refused("[]")
        self.refused("x" * (wfwatch.HISTORY_BYTES + 1))

    def test_symlink_refused_on_load_and_save(self):
        self.path.parent.mkdir(parents=True)
        target = Path(self.tmp.name) / "real.json"
        target.write_text(json.dumps(hist()))
        self.path.symlink_to(target)
        with self.assertRaises(wfwatch.WatchError):
            wfwatch.load_history(self.path, "t")
        with self.assertRaises(wfwatch.WatchError):
            wfwatch.save_history(self.path, hist())
        self.assertEqual(json.loads(target.read_text()), hist())

    def test_symlinked_directory_refused_on_save(self):
        real = Path(self.tmp.name) / "elsewhere"
        real.mkdir()
        self.path.parent.symlink_to(real)
        with self.assertRaises(wfwatch.WatchError):
            wfwatch.save_history(self.path, hist())
        self.assertEqual(list(real.iterdir()), [])


class StrictHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "watchdog" / "t.json"

    def write(self, doc):
        self.path.parent.mkdir(exist_ok=True)
        self.path.write_text(json.dumps(doc))

    def refused(self, mutate):
        doc = wfwatch.append_run(hist(), run([("c", False, "boom")]))
        mutate(doc)
        self.write(doc)
        with self.assertRaises(wfwatch.WatchError):
            wfwatch.load_history(self.path, "t")

    def test_failed_check_without_fp_is_refused(self):
        self.refused(lambda d: d["runs"][0]["checks"][0].pop("fp"))
        # not a KeyError later: the load itself refuses

    def test_failed_check_with_null_fp_is_refused(self):
        self.refused(lambda d: d["runs"][0]["checks"][0].update(fp=None))

    def test_non_hash_cmd_is_refused(self):
        self.refused(lambda d: d["runs"][0]["checks"][0].update(cmd="pytest --token=x"))

    def test_unknown_fields_are_refused(self):
        self.refused(lambda d: d["runs"][0]["checks"][0].update(output="leak"))
        self.refused(lambda d: d["runs"][0].update(note="leak"))
        self.refused(lambda d: d.update(extra=1))

    def test_symlinked_history_directory_is_refused_on_read(self):
        real = Path(self.tmp.name) / "real"
        real.mkdir()
        (real / "t.json").write_text(json.dumps(hist()))
        self.path.parent.symlink_to(real)
        with self.assertRaises(wfwatch.WatchError):
            wfwatch.load_history(self.path, "t")


class DiffHeaderTests(unittest.TestCase):
    def removed(self, header_name, path="x.py"):
        d = (f"diff --git a/{path} b/{path}\n--- {header_name}\n+++ b/{path}\n"
             "@@ -3,1 +3,0 @@\n-def run(x):\n")
        return wfwatch.interface(d, False, {})

    def test_name_with_spaces_and_non_ascii_still_detected(self):
        self.assertIsNotNone(self.removed("a/two words.py\t"))
        self.assertIsNotNone(self.removed('"a/caf\\303\\251.py"'))


class ReportTests(unittest.TestCase):
    def test_report_and_render(self):
        trig = wfwatch.sensitive(ch("src/auth/x.py"))
        rep = wfwatch.report("66", H1, H2, "manual", [trig], ["out-of-scope: no --owns given"],
                             [("pytest -q", False, "tail text")])
        self.assertEqual(set(rep), {"version", "task", "head", "base", "boundary", "triggers",
                                    "skipped", "checks"})
        self.assertEqual(rep["version"], 1)
        self.assertEqual(rep["checks"], [{"command": wfwatch.cmd_label(1, "pytest -q"), "ok": False}])
        json.dumps(rep)
        text = wfwatch.render(rep)
        self.assertIn("TRIGGER sensitive-path", text)
        self.assertIn("  src/auth/x.py: word 'auth'", text)
        self.assertIn("skipped: out-of-scope: no --owns given", text)
        self.assertIn("check FAILED: check 1 (id ", text)
        self.assertNotIn("pytest", text)
        self.assertNotIn("-q", text)

    def test_no_triggers(self):
        rep = wfwatch.report("66", H1, H2, "manual", [], [], [])
        self.assertIn("no risk signals", wfwatch.render(rep))

    def test_control_characters_stripped(self):
        trig = {"kind": "x", "evidence": ["a\x1b[31mb\x07"]}
        rep = wfwatch.report("66", H1, H2, "manual", [trig], [], [])
        self.assertNotIn("\x1b", wfwatch.render(rep))
        self.assertNotIn("\x07", wfwatch.render(rep))


if __name__ == "__main__":
    unittest.main()


def fnd(sev="P1", **kw):
    f = {"severity": sev, "file": "src/a.py", "line": 10, "category": "bug",
         "description": "the parser drops the last record on empty input",
         "evidence": "run it with empty input", "failure_scenario": "data loss on empty file"}
    f.update(kw)
    return f


KNOWN = {"src/a.py", "src/b.py", "src/c.py"}


class ScreenTests(unittest.TestCase):
    def screen(self, findings, other=(), cap=5):
        return wfwatch.screen(findings, KNOWN, other, cap)

    def test_accepts_and_folds_scenario(self):
        acc, rej, drp = self.screen([fnd(extra="x")])
        self.assertEqual((len(acc), rej, drp), (1, [], []))
        self.assertEqual(acc[0]["evidence"], "run it with empty input\nFailure scenario: data loss on empty file")
        self.assertNotIn("failure_scenario", acc[0])
        self.assertNotIn("extra", acc[0])

    def test_short_blocking_finding_is_never_noise(self):
        acc, rej, drp = self.screen([fnd("P0", description="Deletes customer data")])
        self.assertEqual((len(acc), rej, drp), (1, [], []))

    def test_newline_in_file_name_is_not_printed_raw(self):
        _, rej, _ = self.screen([fnd(file="src/a.py\nforged: line")])
        self.assertNotIn("\n", rej[0][1])

    def test_missing_fields_rejected(self):
        for key in ("line", "failure_scenario", "evidence", "file"):
            bad = fnd()
            del bad[key]
            acc, rej, _ = self.screen([bad])
            self.assertEqual((acc, len(rej)), ([], 1), key)
        self.assertEqual(len(self.screen([fnd(line=0)])[1]), 1)
        self.assertEqual(len(self.screen([fnd(line="3")])[1]), 1)

    def test_bad_shape_and_severity_rejected(self):
        acc, rej, _ = self.screen(["x", fnd(sev="P9"), fnd(violates_gate="yes")])
        self.assertEqual((acc, len(rej)), ([], 3))

    def test_unknown_file_rejected_and_dot_slash_ok(self):
        self.assertEqual(len(self.screen([fnd(file="nope.py")])[1]), 1)
        acc, rej, _ = self.screen([fnd(file="./src/a.py")])
        self.assertEqual((acc[0]["file"], rej), ("src/a.py", []))

    def test_p3_needs_no_evidence_or_line(self):
        acc, rej, _ = self.screen([fnd("P3", line=None, evidence="", failure_scenario="")])
        self.assertEqual((len(acc), rej), (1, []))

    def test_noise_dropped(self):
        acc, _, drp = self.screen([fnd("P3", description="too short"),
                                   fnd("P3", description="Looks good to me overall, nothing else"),
                                   fnd("P2", description="minor style thing in the loop body")])
        self.assertEqual([r for _, r in drp], ["noise", "noise"])
        self.assertEqual(len(acc), 1)  # the P2 mentioning "minor style" is not P3 noise

    def test_duplicates(self):
        acc, _, drp = self.screen([fnd(), fnd(line=99), fnd(file="src/b.py")])
        self.assertEqual(len(acc), 2)
        self.assertEqual([r for _, r in drp], ["duplicate in this report"])
        fp = wfwatch.wfreview.fingerprint("src/a.py", "bug", fnd()["description"])
        acc, _, drp = self.screen([fnd(), fnd(file="src/b.py")], other=[fp])
        self.assertEqual(len(acc), 1)
        self.assertEqual(drp[0][1], "duplicate of a reviewer finding")

    def test_blocker_beats_batch_duplicate_note(self):
        acc, _, drp = self.screen([fnd("P3", line=None), fnd("P1")])
        self.assertEqual([f["severity"] for f in acc], ["P1"])
        self.assertEqual(len(drp), 1)

    def test_cap_notes_only(self):
        notes = [fnd("P3", file="src/a.py", line=i + 1, category=f"c{i}") for i in range(8)]
        acc, _, drp = self.screen(notes)
        self.assertEqual((len(acc), len(drp)), (5, 3))
        blockers = [fnd("P1", category=f"c{i}") for i in range(8)]
        acc, _, drp = self.screen(blockers)
        self.assertEqual((len(acc), drp), (8, []))

    def test_cap_keeps_highest_severity_notes(self):
        mixed = [fnd("P3", category=f"c{i}") for i in range(5)] + [fnd("P2", category="z", line=1)]
        acc, _, drp = self.screen(mixed)
        self.assertEqual(len(acc), 5)
        self.assertIn("P2", [f["severity"] for f in acc])
        self.assertEqual(drp[0][0]["severity"], "P3")

    def test_gate_p2_is_never_capped(self):
        gated = [fnd("P2", violates_gate=True, category=f"g{i}") for i in range(7)]
        self.assertEqual(len(self.screen(gated)[0]), 7)

    def test_output_loads_into_review(self):
        rev = wfwatch.wfreview.Review("complex")
        acc, _, _ = self.screen([fnd(), fnd("P3", category="n", line=None)])
        rev.report(acc, "c" * 40)
