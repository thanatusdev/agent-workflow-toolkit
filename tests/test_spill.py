"""Tests for `exec` and `inspect` (scripts/wfspill.py and cmd_exec/cmd_inspect). Children are
`python -c` programs; the state dir is a temp AGENT_WORKFLOW_STATE_DIR."""
import contextlib
import errno
import io
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import workflow as wf  # noqa: E402
import wfspill  # noqa: E402

PY = sys.executable


class SpillBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="aw-spill-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.state = self.tmp / "state"
        self.env = {"PATH": os.environ.get("PATH", ""), "HOME": str(self.tmp / "home"),
                    "AGENT_WORKFLOW_STATE_DIR": str(self.state)}
        self.art = self.state / "artifacts"

    def run_aw(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = wf.main(list(argv), env=self.env)
        return code, buf.getvalue()

    def exec(self, script, *opts, mode=None):
        extra = ["--mode", mode] if mode else []
        return self.run_aw("exec", *extra, *opts, "--", PY, "-c", script)

    def logs(self):
        return sorted(self.art.glob("*.log")) if self.art.is_dir() else []

    def in_dir(self, *files):
        """chdir into a fresh directory holding the named (empty) files."""
        d = Path(tempfile.mkdtemp(dir=self.tmp))
        for f in files:
            (d / f).write_text("")
        cwd = os.getcwd()
        os.chdir(d)
        self.addCleanup(os.chdir, cwd)
        return d


class SmallOutput(SpillBase):
    def test_verbatim_no_artifact(self):
        for rc in (0, 4):
            code, out = self.exec(f"print('a');print('b');print('c');raise SystemExit({rc})")
            self.assertEqual((code, out), (rc, "a\nb\nc\n"))
        self.assertEqual(list(self.art.glob("*")) if self.art.exists() else [], [])

    def test_stderr_merged_and_ansi_stripped(self):
        code, out = self.exec("import sys;print('\\x1b[31mred\\x1b[0m');"
                              "sys.stdout.flush();print('err',file=sys.stderr)")
        self.assertEqual(out, "red\nerr\n")


class Oversized(SpillBase):
    BIG = ("for i in range(5000):\n"
           "    print('FAIL: test_x' if i == 2500 else 'Traceback (most recent call last)' "
           "if i == 2501 else 'line %d' % i)\n")

    def check(self, rc, mode=None, body=None):
        code, out = self.exec((body or self.BIG) + f"raise SystemExit({rc})", mode=mode)
        self.assertEqual(code, rc)
        self.assertLess(len(out.encode()), wfspill.DEFAULT_MAX_BYTES)
        logs = self.logs()
        self.assertEqual(len(logs), 1)
        self.assertIn(str(logs[0]), out)
        self.assertEqual(list(self.art.glob(".*.tmp")), [])
        self.assertEqual(stat.S_IMODE(self.art.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(logs[0].stat().st_mode), 0o600)
        return out, logs[0].read_text()

    def test_failing_test_run(self):
        out, log = self.check(1, mode="test")
        self.assertIn("FAIL: test_x", out)
        self.assertIn("Traceback", out)
        self.assertIn("omitted", out)
        self.assertEqual(sum(1 for ln in log.splitlines() if ln.startswith("line ")), 4998)
        self.assertIn("[aw exec] exit 1; 5000 lines", log)

    def test_exit_zero(self):
        out, _ = self.check(0)
        self.assertIn("FAIL: test_x", out)

    def test_diagnostic_line_numbers_match_the_file(self):
        out, log = self.check(1)
        n = int(re.search(r"^(\d+): FAIL: test_x", out, re.M).group(1))
        self.assertEqual(log.splitlines()[n - 1], "FAIL: test_x")

    def test_build_errors_and_overflow_note(self):
        out, _ = self.check(2, mode="build", body="for i in range(3000):\n"
                            "    print('src/a.c:%d: error: boom %d' % (i, i))\n")
        self.assertIn("error: boom 10\n", out)
        self.assertRegex(out, r"\d+ more error/warning lines not shown; aw inspect \S+ --grep")

    def test_large_git_diff(self):
        if not shutil.which("git"):
            self.skipTest("git missing")
        repo = self.tmp / "repo"
        repo.mkdir()
        g = lambda *a: subprocess.run(["git", *a], cwd=repo, check=True, capture_output=True)
        g("init", "-q")
        for i in range(50):
            (repo / f"f{i}.txt").write_text("one\n")
        g("add", ".")
        g("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "x")
        for i in range(50):
            (repo / f"f{i}.txt").write_text("one\n" + "two\n" * 20)
        cwd = os.getcwd()
        os.chdir(repo)
        self.addCleanup(os.chdir, cwd)
        code, out = self.run_aw("exec", "--", "git", "--no-pager", "diff")
        self.assertEqual(code, 0)
        for i in range(50):
            self.assertIn(f"  f{i}.txt\n", out)
        self.assertIn("50 files changed", out)
        self.assertEqual(wfspill.detect_mode(["git", "diff"]), "diff")

    def test_search_counts(self):
        self.in_dir("a.py", "b.py")
        out, _ = self.check(0, mode="search", body="for i in range(2000):\n"
                            "    print('a.py:%d:x' % i if i % 2 else 'b.py:%d:x' % i)\n")
        self.assertRegex(out, r"1000 a\.py")


class ArtifactCap(SpillBase):
    def test_cap(self):
        code, out = self.exec("import sys\nfor i in range(20000): print('x' * 50)\n"
                              "raise SystemExit(7)", "--artifact-cap", "10000")
        self.assertEqual(code, 7)
        self.assertIn("ARTIFACT CAPPED at", out)
        (log,) = self.logs()
        text = log.read_text()
        self.assertIn("ARTIFACT CAPPED", text.splitlines()[-1])
        self.assertLess(len(text), 10000 + 400)
        self.assertIn("20000 lines", text)


class CaptureFailure(SpillBase):
    BODY = "for i in range(500): print(i)\nraise SystemExit(3)"

    def check(self):
        code, out = self.exec(self.BODY)
        self.assertEqual(code, 3)
        self.assertIn("WARNING: full output was NOT saved", out)
        self.assertIn("499", out)
        self.assertEqual(self.logs(), [])
        if self.art.is_dir() and not self.art.is_symlink():
            self.assertEqual(list(self.art.glob(".*")), [])

    def test_artifacts_is_a_file(self):
        self.state.mkdir()
        self.art.write_text("x")
        self.check()

    def test_artifacts_is_a_symlink(self):
        self.state.mkdir()
        (self.tmp / "elsewhere").mkdir()
        self.art.symlink_to(self.tmp / "elsewhere")
        self.check()
        self.assertEqual(list((self.tmp / "elsewhere").iterdir()), [])

    def test_enospc_on_replace(self):
        with mock.patch("os.replace", side_effect=OSError(errno.ENOSPC, "no space")):
            self.check()

    def test_enospc_on_write(self):
        real = os.write

        def bad(fd, data):
            if b"[aw exec]" not in data:
                raise OSError(errno.ENOSPC, "no space")
            return real(fd, data)
        with mock.patch("os.write", side_effect=bad):
            self.check()


class Inspect(SpillBase):
    def make(self, n=300, width=0):
        self.art.mkdir(parents=True, mode=0o700)
        p = self.art / "a-1.log"
        p.write_text("".join(f"line {i}{'z' * width}\n" for i in range(1, n + 1)))
        return p

    def test_span(self):
        self.make()
        code, out = self.run_aw("inspect", "a-1", "--lines", "10:20")
        self.assertEqual(code, 0)
        rows = out.splitlines()
        self.assertEqual(len(rows), 11)
        self.assertEqual(rows[0], "10: line 10")

    def test_default_is_first_100(self):
        self.make()
        self.assertEqual(len(self.run_aw("inspect", "a-1.log")[1].splitlines()), 100)

    def test_span_capped(self):
        self.make(900)
        code, out = self.run_aw("inspect", "a-1", "--lines", "1:100000")
        self.assertEqual(code, 0)
        self.assertEqual(len(out.splitlines()), 501)
        self.assertIn("capped to 500", out)

    def test_grep_max_matches(self):
        self.make()
        code, out = self.run_aw("inspect", "a-1", "--grep", "line 1", "--max-matches", "5")
        self.assertEqual(code, 0)
        self.assertEqual(len([r for r in out.splitlines() if re.match(r"\d+: ", r)]), 5)
        self.assertRegex(out, r"\d+ more matches not shown")
        self.assertEqual(self.run_aw("inspect", "a-1", "--grep", "nomatch")[0], 1)
        self.assertEqual(self.run_aw("inspect", "a-1", "--grep", "LINE 7$", "--ignore-case")[0], 0)

    def test_past_end(self):
        self.make(10)
        self.assertEqual(self.run_aw("inspect", "a-1", "--lines", "50:60")[0], 1)

    def test_long_lines_and_total_cap(self):
        self.make(400, width=1500)
        code, out = self.run_aw("inspect", "a-1", "--lines", "1:400")
        self.assertLessEqual(len(out.encode()), wfspill.INSPECT_MAX_BYTES + 200)
        self.assertIn("cut at 64 KiB", out)
        (self.art / "b-1.log").write_text("q" * 5000 + "\n")
        _, out = self.run_aw("inspect", "b-1")
        self.assertIn("…[+3000 chars]", out)

    def test_refusals(self):
        self.make()
        outside = self.tmp / "x.log"
        outside.write_text("x\n")
        (self.art / "link.log").symlink_to(outside)
        (self.art / "adir").mkdir()
        for arg in ("../x", str(outside), "link.log", "adir", "a/b", "missing", ".hidden"):
            code, out = self.run_aw("inspect", arg)
            self.assertEqual(code, 2, arg)
            self.assertIn("Refused", out)
        self.assertEqual(self.run_aw("inspect", "a-1", "--lines", "5")[0], 2)
        self.assertEqual(self.run_aw("inspect", "a-1", "--grep", "(")[0], 2)

    def test_full_path_in_dir_ok(self):
        p = self.make()
        self.assertEqual(self.run_aw("inspect", str(p), "--lines", "1:2")[0], 0)

    def test_roundtrip_with_exec(self):
        _, out = self.exec("for i in range(1000): print('row', i)")
        name = self.logs()[0].name
        code, out = self.run_aw("inspect", name, "--grep", "row 999")
        self.assertEqual(code, 0)
        self.assertIn("row 999", out)


class OtherCases(SpillBase):
    def test_missing_command(self):
        code, out = self.run_aw("exec", "--", "aw-no-such-cmd-xyz")
        self.assertEqual(code, 127)
        code, out = self.run_aw("exec", "--", "make test")
        self.assertEqual(code, 127)
        self.assertIn("split the words", out)

    @unittest.skipIf(os.name != "posix", "POSIX signals")
    def test_signal_exit(self):
        code, out = self.exec("import os,signal;os.kill(os.getpid(), signal.SIGTERM)")
        self.assertEqual(code, 128 + 15)
        self.assertIn("killed by signal 15", out)

    def test_not_executable(self):
        f = self.tmp / "noexec"
        f.write_text("x")
        self.assertEqual(self.run_aw("exec", "--", str(f))[0], 126)

    def test_no_shell(self):
        code, out = self.run_aw("exec", "--", PY, "-c", "import sys;print(sys.argv[1:])",
                                "$(echo hi)", ";", "*", "a b")
        self.assertEqual(out.strip(), "['$(echo hi)', ';', '*', 'a b']")

    def test_own_refusals_are_125(self):
        self.assertEqual(self.run_aw("exec")[0], 125)
        self.assertEqual(self.run_aw("exec", "--")[0], 125)
        code, out = self.run_aw("exec", "--max-lines", "0", "--", "true")
        self.assertEqual((code, "Refused" in out), (125, True))

    def test_command_flags_are_not_parsed(self):
        code, out = self.run_aw("exec", "--", PY, "-c", "print(1)", "--mode", "nope")
        self.assertEqual((code, out), (0, "1\n"))


class ReviewRegressions(SpillBase):
    def test_short_writes_are_completed(self):
        real = os.write

        def slow(fd, data):
            return real(fd, bytes(data)[:3])
        with mock.patch("os.write", side_effect=slow):
            code, out = self.exec("for i in range(500): print('row', i)")
        (log,) = self.logs()
        rows = log.read_text().splitlines()
        self.assertEqual(rows[1:501], [f"row {i}" for i in range(500)])
        self.assertNotIn("WARNING", out)

    def test_zero_write_is_a_capture_failure(self):
        with mock.patch("os.write", return_value=0):
            code, out = self.exec("for i in range(500): print('row', i)\nraise SystemExit(7)")
        self.assertEqual(code, 7)
        self.assertIn("NOT saved", out)
        self.assertEqual(self.logs(), [])

    def test_match_past_the_cut_stays_visible(self):
        body = ("for i in range(500): print('ok', i)\n"
                "print(' ' * 300 + 'error: missed')\n"
                "for i in range(500): print('ok', i)\n")
        _, out = self.exec(body, mode="build")
        self.assertIn("error: missed", out)

    def test_plain_search_counts(self):
        self.in_dir("a.txt", "b.txt")
        body = "for i in range(300): print('a.txt:match'); print('b.txt:match')\n"
        _, out = self.exec(body, mode="search")
        self.assertRegex(out, r"300 a\.txt")
        self.assertRegex(out, r"300 b\.txt")

    def test_inspect_cap_is_in_bytes(self):
        self.art.mkdir(parents=True, mode=0o700)
        (self.art / "u-1.log").write_text("".join("\u00e9" * 1500 + "\n" for _ in range(100)),
                                          encoding="utf-8")
        _, out = self.run_aw("inspect", "u-1", "--lines", "1:100")
        self.assertLessEqual(len(out.encode("utf-8")), wfspill.INSPECT_MAX_BYTES)
        self.assertIn("cut at 64 KiB", out)

    def test_long_line_and_unterminated_output(self):
        code, out = self.exec("import sys;sys.stdout.write('x')")
        self.assertEqual(out, "x")
        code, out = self.exec("print('y' * 200000)\nfor i in range(300): print(i)",
                              "--artifact-cap", "100000")
        (log,) = self.logs()
        rows = log.read_text().splitlines()
        self.assertIn("301 lines", rows[-1])
        self.assertIn("ARTIFACT CAPPED", rows[-1])

    def test_parent_components_refused(self):
        self.exec("for i in range(500): print(i)")
        (log,) = self.logs()
        code, out = self.run_aw("inspect", f"{self.art}/../artifacts/{log.name}")
        self.assertEqual(code, 2)
        link = self.tmp / "alias"
        link.symlink_to(self.art)
        self.assertEqual(self.run_aw("inspect", f"{link}/{log.name}")[0], 2)
        self.assertEqual(self.run_aw("inspect", str(log), "--lines", "1:1")[0], 0)

    @unittest.skipIf(os.name != "posix", "POSIX signals")
    def test_interrupt_drains_the_pipe(self):
        import signal
        import threading
        body = ("import signal,sys,time\nsignal.signal(signal.SIGINT, signal.SIG_IGN)\n"
                "time.sleep(0.5)\nfor i in range(20000): print('x' * 100)\nsys.exit(5)")
        timer = threading.Timer(0.2, lambda: os.kill(os.getpid(), signal.SIGINT))
        timer.start()
        self.addCleanup(timer.cancel)
        code, out = self.exec(body)
        self.assertEqual(code, 5)
        self.assertIn("20000 lines", self.logs()[0].read_text())

    def test_diff_lists_every_file_or_counts_the_rest(self):
        body = "for i in range(450): print('diff --git a/f%d b/f%d' % (i, i)); print('@@ -1 +1 @@')"
        _, out = self.exec(body, mode="diff")
        self.assertIn("450 files changed, 450 hunks", out)
        self.assertIn("  f399\n", out)
        self.assertIn("50 more changed files not shown", out)


class SecondReview(SpillBase):
    def test_diagnostic_in_first_and_last_rows_keeps_its_text(self):
        pad = "' ' * 300 + "
        body = (f"print({pad}'error: first')\nfor i in range(500): print('ok', i)\n"
                f"print({pad}'error: last')\n")
        _, out = self.exec(body, mode="build")
        self.assertIn("error: first", out)
        self.assertIn("error: last", out)

    def test_long_row_is_kept_whole_below_the_cap(self):
        self.exec("print('a' * 70000)\nprint('b')\nprint('c')\n"
                  "for i in range(300): print(i)")
        (log,) = self.logs()
        rows = log.read_text().splitlines()
        self.assertEqual(len(rows[1]), 70000)
        self.assertEqual(rows[2:4], ["b", "c"])

    def test_inspect_does_not_split_a_long_row(self):
        self.exec("print('a' * 70000)\nprint('b')\nprint('c')\n"
                  "for i in range(300): print(i)")
        _, out = self.run_aw("inspect", self.logs()[0].name, "--lines", "3:4")
        self.assertEqual(out.splitlines(), ["3: b", "4: c"])
        _, out = self.run_aw("inspect", self.logs()[0].name, "--lines", "2:2")
        self.assertIn("…[+68000 chars]", out)

    @unittest.skipIf(os.name != "posix", "POSIX signals")
    def test_interrupt_during_wait_keeps_the_child_code(self):
        import signal
        import threading
        import time
        ready = self.tmp / "ready"
        body = ("import os,signal,sys,time\nsignal.signal(signal.SIGINT, signal.SIG_IGN)\n"
                "for i in range(500): print(i)\nsys.stdout.flush()\nz=os.open(os.devnull,os.O_WRONLY)\n"
                f"os.dup2(z,1);os.dup2(z,2);open({str(ready)!r},'w').close()\n"
                "time.sleep(1.5)\nraise SystemExit(5)")

        def poke():  # once the child has closed its output, the wrapper is in wait()
            for _ in range(600):
                if ready.exists():
                    time.sleep(0.3)
                    os.kill(os.getpid(), signal.SIGINT)
                    return
                time.sleep(0.05)
        t = threading.Thread(target=poke, daemon=True)
        t.start()
        code, out = self.exec(body)
        t.join()
        self.assertEqual(code, 5)
        self.assertIn("exit 5 (interrupted)", out)

    def test_search_file_with_a_space(self):
        d = self.tmp / "w"
        d.mkdir()
        (d / "my file.txt").write_text("match\n" * 300)
        (d / "plain.txt").write_text("match\n" * 300)
        cwd = os.getcwd()
        os.chdir(d)
        self.addCleanup(os.chdir, cwd)
        _, out = self.run_aw("exec", "--mode", "search", "--", "grep", "-H", "match",
                             "my file.txt", "plain.txt")
        self.assertRegex(out, r"300 my file\.txt")
        self.assertRegex(out, r"300 plain\.txt")
        _, out = self.run_aw("exec", "--mode", "search", "--", "grep", "-rH", "match", ".")
        self.assertRegex(out, r"300 \./my file\.txt")
        _, out = self.exec("for i in range(300): print('not a path match')", mode="search")
        self.assertIn("300 lines not attributed to a file", out)

    def test_artifact_id_for_dotted_command_is_inspectable(self):
        n = wfspill.artifact_name("T", "/x/python..copy", "abc123")
        self.assertEqual(n, "T-python.copy-abc123")
        self.assertIsNotNone(wfspill.bare_artifact_name(n))
        shutil.copy(PY, self.tmp / "python..copy")
        self.run_aw("exec", "--", str(self.tmp / "python..copy"), "-c",
                    "for i in range(500): print(i)")
        (log,) = self.logs()
        self.assertEqual(self.run_aw("inspect", log.stem, "--lines", "1:2")[0], 0)


def rows_of(out):
    """The excerpt rows of exec output: everything before the final `[aw exec] exit` line."""
    rows = out.splitlines()
    return rows[:-1] if rows and rows[-1].startswith("[aw exec] exit") else rows


class ThirdReview(SpillBase):
    def test_unprefixed_search_lines_are_not_attributed_and_stay_bounded(self):
        # a search over one file prints bare lines: `word:` prefixes are not file names, and a
        # huge line must not become a huge "file name" row
        body = ("for i in range(300): print('key%d:12:value' % i)\n"
                "print('y' * 800000 + ':1:x')\nprint('z:1:' + 'w' * 800000)\n")
        code, out = self.exec(body + "raise SystemExit(4)", mode="search")
        self.assertEqual(code, 4)
        self.assertIn("302 lines not attributed to a file", out)
        self.assertNotRegex(out, r"^\s+\d+ key", )
        rows = rows_of(out)
        self.assertLessEqual(len(rows), wfspill.MAX_ROWS)
        self.assertTrue(all(len(r) <= wfspill.ROW_MAX for r in rows), max(map(len, rows)))
        self.assertLess(len(out.encode()), wfspill.MAX_ROWS * wfspill.ROW_MAX)

    def test_first_row_longer_than_the_cap_saves_the_cap(self):
        code, out = self.exec("print('x' * 20000)\nraise SystemExit(6)", "--max-bytes", "100",
                              "--artifact-cap", "10000")
        self.assertEqual(code, 6)
        (log,) = self.logs()
        rows = log.read_text().splitlines()
        self.assertEqual(rows[1], "x" * 10000)
        self.assertIn("ARTIFACT CAPPED at 10000 of 20001 bytes", rows[-1])
        self.assertEqual(len(rows), 3)

    def test_artifact_cap_does_not_touch_inline_output(self):
        code, out = self.exec("print('a' * 50)\nprint('b' * 50)", "--artifact-cap", "10")
        self.assertEqual((code, out), (0, "a" * 50 + "\n" + "b" * 50 + "\n"))
        self.assertEqual(self.logs(), [])

    def test_exact_length_unterminated_line_has_no_marker(self):
        self.assertEqual(wfspill.read_line(io.BytesIO(b"abc"), 3), b"abc")
        self.assertEqual(wfspill.read_line(io.BytesIO(b"abc\n"), 3), b"abc\n")
        self.assertEqual(wfspill.read_line(io.BytesIO(b"abcde\n"), 3), b"abc\xe2\x80\xa6[+2 bytes]\n")
        self.exec("import sys;sys.stdout.write('x' * 100)", "--max-bytes", "10",
                  "--artifact-cap", "100")
        (log,) = self.logs()
        text = log.read_text()
        self.assertEqual(text.splitlines()[1], "x" * 100)
        self.assertNotIn("CAPPED", text)
        self.assertNotIn("…", text)
        self.art.joinpath("n-1.log").write_text("abc")
        self.assertEqual(self.run_aw("inspect", "n-1")[1], "1: abc\n")

    @unittest.skipIf(os.name != "posix", "POSIX signals")
    def test_interrupt_mid_line_keeps_the_bytes_read(self):
        import signal
        import threading
        import time
        # The parent may have SIGINT ignored (nohup, some CI). Install a handler of our own that
        # still interrupts, so "restored" means restored to this one, not to a default.
        def forward(signum, frame):
            signal.default_int_handler(signum, frame)
        before = signal.signal(signal.SIGINT, forward)
        self.addCleanup(signal.signal, signal.SIGINT, before)
        ready = self.tmp / "ready"
        body = ("import signal,sys,time\nsignal.signal(signal.SIGINT, signal.SIG_IGN)\n"
                "sys.stdout.write('AAAA');sys.stdout.flush()\n"
                f"open({str(ready)!r},'w').close()\ntime.sleep(0.6)\n"
                "print('BBBB')\nfor i in range(300): print(i)\nsys.exit(5)")

        def poke():
            for _ in range(600):
                if ready.exists():
                    time.sleep(0.2)
                    os.kill(os.getpid(), signal.SIGINT)
                    return
                time.sleep(0.02)
        t = threading.Thread(target=poke, daemon=True)
        t.start()
        code, out = self.exec(body)
        t.join()
        self.assertEqual(code, 5)
        self.assertIn("exit 5 (interrupted)", out)
        (log,) = self.logs()
        self.assertEqual(log.read_text().splitlines()[1:3], ["AAAABBBB", "0"])
        self.assertIs(signal.getsignal(signal.SIGINT), forward)

    def test_huge_numeric_limits_keep_the_child_code(self):
        huge = str(10 ** 30)
        code, out = self.exec("print('a')\nraise SystemExit(7)", "--max-lines", huge,
                              "--max-bytes", huge, "--artifact-cap", huge)
        self.assertEqual((code, out), (7, "a\n"))
        code, out = self.exec("for i in range(100): print(i)\nraise SystemExit(7)",
                              "--max-lines", "5", "--artifact-cap", huge)
        self.assertEqual(code, 7)
        (log,) = self.logs()
        self.assertEqual(log.read_text().splitlines()[1:101], [str(i) for i in range(100)])

    @unittest.skipIf(os.name != "posix", "POSIX argv bytes")
    def test_undecodable_argv_keeps_the_child_code(self):
        odd = os.fsdecode(b"\xffodd")
        code, out = self.run_aw("exec", "--max-lines", "2", "--", PY, "-c",
                                "import sys\nfor i in range(5): print(i)\nsys.exit(7)", odd)
        self.assertEqual(code, 7)
        (log,) = self.logs()
        self.assertIn("\\udcffodd", log.read_text().splitlines()[0])
        code, out = self.run_aw("exec", "--", os.fsdecode(b"aw-no-such-\xff"))
        self.assertEqual(code, 127)

    def test_relative_state_dir_prints_an_absolute_path(self):
        d = self.in_dir()
        self.env["AGENT_WORKFLOW_STATE_DIR"] = "rel-state"
        _, out = self.exec("for i in range(500): print(i)")
        path = Path(re.search(r"full output: (\S+)", out).group(1))
        self.assertTrue(path.is_absolute())
        self.assertEqual(path.parent, d.resolve() / "rel-state" / "artifacts")
        self.assertTrue(path.is_file())

    def test_internal_error_keeps_the_child_code(self):
        with mock.patch.object(wfspill.Excerpt, "feed", side_effect=RuntimeError("boom")):
            code, out = self.exec("for i in range(500): print(i)\nraise SystemExit(9)")
        self.assertEqual(code, 9)
        self.assertIn("NOT saved (internal error: RuntimeError('boom'))", out)
        self.assertEqual(self.logs(), [])
        self.assertEqual(list(self.art.glob(".*")) if self.art.is_dir() else [], [])


class FourthReview(SpillBase):
    DIRTY = ("import sys\nw = sys.stdout.buffer.write\n"
             "for i in range(300): w(b'\\x1b[31mred\\x1b[0m\\x00 %d \\xff\\xfe\\n' % i)\n")

    def test_artifact_holds_the_clean_output(self):
        code, out = self.exec(self.DIRTY + "raise SystemExit(3)")
        self.assertEqual(code, 3)
        (log,) = self.logs()
        rows = log.read_bytes().decode("utf-8").splitlines()  # strict: valid UTF-8
        self.assertEqual(rows[1:301], ["red %d \ufffd\ufffd" % i for i in range(300)])
        self.assertNotRegex("".join(rows), r"[\x00-\x08\x0b-\x1f\x7f]")
        _, small = self.exec(self.DIRTY.replace("300", "3"))
        self.assertEqual(small.splitlines(), rows[1:4])  # printed inline the same way

    def test_byte_limit_counts_what_is_printed(self):
        raw = "import sys;sys.stdout.buffer.write(b'\\xff' * %d)"
        code, out = self.exec(raw % 3, "--max-bytes", "9")
        self.assertEqual((code, out, self.logs()), (0, "\ufffd" * 3, []))
        code, out = self.exec(raw % 10, "--max-bytes", "10")
        self.assertLessEqual(len(out.encode()), 400)
        (log,) = self.logs()
        self.assertEqual(log.read_text().splitlines()[1], "\ufffd" * 10)
        self.assertIn("1 lines, 30 bytes", log.read_text())

    def test_cap_never_splits_a_character(self):
        self.exec("print('\\u00e9' * 1000)", "--max-bytes", "10", "--artifact-cap", "11")
        (log,) = self.logs()
        rows = log.read_bytes().decode("utf-8").splitlines()
        self.assertEqual(rows[1], "\u00e9" * 5)
        self.assertIn("ARTIFACT CAPPED at 10 of 2001 bytes", rows[-1])

    @unittest.skipIf(os.name != "posix", "POSIX pipes")
    def test_closed_stdout_keeps_the_child_code(self):
        script = Path(wf.__file__).resolve()
        for body in ("print('a')", "for i in range(500): print(i)"):
            r, w = os.pipe()
            os.close(r)
            try:
                res = subprocess.run([PY, str(script), "exec", "--", PY, "-c",
                                      body + "\nraise SystemExit(7)"], stdout=w,
                                     stderr=subprocess.PIPE, env=self.env, timeout=60)
            finally:
                os.close(w)
            self.assertEqual(res.returncode, 7, (body, res.stderr))
            self.assertNotIn(b"BrokenPipe", res.stderr)

    def test_line_past_the_scan_window_gets_a_notice(self):
        body = ("print('ok')\nprint('y' * 70000 + ' error: deep')\n"
                "for i in range(300): print(i)\nraise SystemExit(2)")
        code, out = self.exec(body, mode="build")
        self.assertEqual(code, 2)
        self.assertRegex(out, r"1 lines over 64 KiB not fully scanned for diagnostics "
                              r"\(first: line 3\); aw inspect \S+ --lines 3:3")
        code, out = self.exec(body, "--artifact-cap", "10000", mode="build")
        self.assertIn("not fully scanned", out)

    def test_middle_diagnostics_reach_the_excerpt(self):
        cases = [("build", "./main.go:2:9: undefined: missing"),
                 ("test", "/x/t.py:3: RuntimeWarning: coroutine was never awaited"),
                 ("test", "./a_test.go:4:2: undefined: foo"),
                 ("log", "UserWarning: something odd")]
        for mode, diag in cases:
            body = ("for i in range(225): print('row', i)\nprint(%r)\n"
                    "for i in range(225): print('end', i)\nraise SystemExit(1)" % diag)
            code, out = self.exec(body, mode=mode)
            self.assertEqual(code, 1)
            self.assertIn(diag, out, mode)
            self.assertLess(len(out.splitlines()), 150, mode)


class Invariants(SpillBase):
    """Property-style checks over random outputs, chunkings and limits."""

    @staticmethod
    def random_output(rnd):
        parts = []
        for _ in range(rnd.randrange(0, 60)):
            kind = rnd.random()
            if kind < 0.05:
                parts.append(b"x" * rnd.randrange(1, 200000))  # a long run, maybe mid-line
            elif kind < 0.15:
                parts.append(b"\n" * rnd.randrange(1, 300))
            else:
                word = rnd.choice([b"ok", b"error: bad", b"FAIL: t", b"diff --git a/f b/f",
                                   b"@@ -1 +1 @@", b"src/a.c:3: x", b"k:1:v", b"\x1b[31mr\x1b[0m",
                                   b"\xff\xfe", b"a\x00b", b"10%\r100%", "\u00e9\u2026".encode(),
                                   b"\r", b"\xc2\x9b31m\xc2\x9d0;T\xc2\x9c\xc2\x85",
                                   b"\x1bPq\x07\x1b\\\x1b(B", b"\x1b[" + b"1;" * 300,
                                   b"\x1b]0;" + b"t" * 300, "\u20ac\u2014\U0001F600".encode()])
                parts.append(word * rnd.randrange(1, 50) + b"\n")
        if rnd.random() < 0.5 and parts:
            parts[-1] = parts[-1].rstrip(b"\n") or b"tail"
        return b"".join(parts)

    @staticmethod
    def chunks(rnd, data):
        i = 0
        while i < len(data):
            n = rnd.choice([1, 7, 4096, 65536, 200000])
            yield data[i:i + n]
            i += n

    def test_capture_and_excerpt(self):
        rnd = __import__("random").Random(56)
        for trial in range(300):
            data = self.random_output(rnd)
            max_lines = rnd.choice([1, 5, 200, 10 ** 30])
            max_bytes = rnd.choice([1, 100, 16384, 10 ** 30])
            cap_bytes = rnd.choice([1, 10, 1000, 100000, 10 ** 30])
            mode = rnd.choice(wfspill.MODES[1:])
            ex = wfspill.Excerpt(mode, is_file=lambda p: rnd.random() < 0.5)
            cap = wfspill.Capture(max_lines, max_bytes, cap_bytes, ex)
            payload = b"".join(cap.feed(c) for c in self.chunks(rnd, data)) + cap.finish()
            clean = wfspill.sanitize_block(data).encode()  # chunking does not matter
            self.assertNotRegex(clean, rb"[\x00-\x08\x0b-\x1f\x7f]|\xc2[\x80-\x9f]")
            lines = clean.count(b"\n") + (1 if clean and not clean.endswith(b"\n") else 0)
            ctx = (trial, len(data), max_lines, max_bytes, cap_bytes, mode)
            self.assertEqual((ex.nbytes, ex.nlines, ex.total), (len(clean), lines, lines), ctx)
            fits = len(clean) <= max_bytes and lines <= max_lines
            self.assertEqual(cap.spilled, not fits, ctx)
            if fits:  # inline output is the clean output, untouched by the artifact cap
                self.assertEqual(bytes(cap.inline), clean, ctx)
                self.assertEqual(payload, b"", ctx)
            else:  # the payload is the longest clean prefix within the cap, whole characters
                want = wfspill.whole_chars(clean[:cap_bytes]) if len(clean) > cap_bytes else clean
                self.assertEqual(payload, want, ctx)
                payload.decode("utf-8")
                self.assertGreater(len(want), min(len(clean), cap_bytes) - 4, ctx)
                self.assertEqual((cap.saved, cap.capped), (len(want), len(clean) > cap_bytes),
                                 ctx)
            for aid in (None, "T-x-abc123"):
                rows = ex.render(aid)
                self.assertLessEqual(len(rows), wfspill.MAX_ROWS, ctx)
                self.assertTrue(all(len(r) <= wfspill.ROW_MAX for r in rows), ctx)

    def test_adversarial_excerpts_stay_bounded(self):
        long = "p" * 5000
        cases = {
            "search": [f"{long}{i}:1:x" for i in range(3000)] + ["rg: " + long] * 100,
            "diff": [f"diff --git a/{long}{i} b/x" for i in range(1000)],
            "build": [f"{long} error: {long}" for i in range(1000)],
            "generic": ["FAIL " + long] * 1000,
        }
        for mode, lines in cases.items():
            ex = wfspill.Excerpt(mode, is_file=lambda p: True)
            for ln in lines:
                ex.feed(ln.encode() + b"\n")
            rows = ex.render("T-x-abc123")
            self.assertLessEqual(len(rows), wfspill.MAX_ROWS, mode)
            self.assertTrue(all(len(r) <= wfspill.ROW_MAX for r in rows), mode)

    def test_exit_code_is_always_the_childs(self):
        scripts = {"inline": "print('a')", "spilled": "for i in range(500): print(i)",
                   "unterminated": "import sys;sys.stdout.write('q' * 30000)"}
        variants = {"plain": (), "capped": ("--artifact-cap", "10"),
                    "tiny": ("--max-lines", "1", "--max-bytes", "1")}
        for rc in (0, 1, 2, 3, 125, 127):
            for sname, script in scripts.items():
                for vname, opts in variants.items():
                    code, _ = self.exec(f"{script}\nraise SystemExit({rc})", *opts)
                    self.assertEqual(code, rc, (rc, sname, vname))
        self.state.mkdir(exist_ok=True)
        shutil.rmtree(self.art, ignore_errors=True)
        self.art.write_text("x")  # capture failure
        self.assertEqual(self.exec("for i in range(500): print(i)\nraise SystemExit(3)")[0], 3)


class Pure(unittest.TestCase):
    def test_detect_mode(self):
        for argv, mode in ((["rg", "x"], "search"), (["/usr/bin/pytest"], "test"),
                           (["python3", "-m", "unittest"], "test"), (["make", "all"], "build"),
                           (["git", "log", "-p"], "diff"), (["git", "status"], "generic"),
                           (["cargo", "build"], "build"), (["ruff", "check"], "lint"),
                           (["echo"], "generic")):
            self.assertEqual(wfspill.detect_mode(argv), mode, argv)

    def test_sanitize(self):
        self.assertEqual(wfspill.sanitize(b"\x1b[1;31mx\x1b[0m\x1b]0;t\x07y\x00\r\n"), "xy\n")
        self.assertEqual(wfspill.sanitize(b"10%\r50%\r100%\n"), "100%\n")
        self.assertEqual(wfspill.sanitize(b"a\tb\xff\n"), "a\tb\ufffd\n")

    def san(self, data, step):
        s = wfspill.Sanitizer()
        out = b"".join(s.feed(data[i:i + step]) for i in range(0, len(data), step))
        return (out + s.finish()).decode()

    def test_osc_across_the_line_split(self):
        hold = wfspill.LINE_HOLD
        for term in (b"\x07", b"\x1b\\"):
            for before in (0, 1, 100, 255, 257, 300, 1000, hold - 10):
                for plen in (50, 1000, hold, hold + 500, 3 * hold):
                    data = (b"a" * before + b"\x1b]0;" + b"SECRET" * (plen // 6) + term
                            + b"tail\n" + b"ok\n")
                    want = "a" * before + "tail\nok\n"
                    for step in (1000, 4096, wfspill.READ_CHUNK, len(data)):
                        self.assertEqual(self.san(data, step), want, (term, before, plen, step))

    def test_osc_split_point_sweep(self):
        hold = wfspill.LINE_HOLD
        for before in range(hold - 600, hold - 200, 7):
            data = b"a" * before + b"\x1b]8;;SECRET\x07" + b"b" * 600 + b"\n"
            self.assertEqual(self.san(data, 5000), "a" * before + "b" * 600 + "\n", before)

    def test_osc_unterminated(self):
        self.assertEqual(wfspill.sanitize(b"x\x1b]0;SECRET\n"), "x\n")
        for n in (50, wfspill.LINE_HOLD * 3):
            data = b"x\x1b]0;" + b"S" * n + b"\nnext\n"
            for step in (1, 777, 65536):
                if n > 100 and step == 1:
                    continue
                self.assertEqual(self.san(data, step), "x\nnext\n", (n, step))
            self.assertEqual(self.san(b"x\x1b]0;" + b"S" * n, 4096), "x")

    def test_osc_memory_bounded(self):
        s = wfspill.Sanitizer()
        s.feed(b"\x1b]0;")
        for _ in range(200):
            s.feed(b"S" * 65536)
        self.assertLessEqual(len(s._buf), wfspill.LINE_HOLD)

    def test_inspect_grep_shows_match_past_column_limit(self):
        line = "a" * 5000 + "NEEDLE" + "b" * 5000 + "\n"
        out, status = wfspill.inspect_lines([line, "short NEEDLE\n"], None, "NEEDLE", 10, False)
        self.assertEqual(status, "ok")
        self.assertIn("NEEDLE", out[0])
        self.assertLess(len(out[0]), wfspill.INSPECT_LINE + 60)
        self.assertEqual(out[1], "2: short NEEDLE")
        out, _ = wfspill.inspect_lines([line], (1, 1), None, 10, False)
        self.assertNotIn("NEEDLE", out[0])

    def test_names(self):
        self.assertIsNone(wfspill.bare_artifact_name("../x"))
        self.assertIsNone(wfspill.bare_artifact_name("a..b"))
        n = wfspill.artifact_name("T", "/bin/my cmd;x", "abc123")
        self.assertEqual(n, "T-my_cmd_x-abc123")


if __name__ == "__main__":
    unittest.main()


class Issue86Review(unittest.TestCase):
    def test_cr_inside_osc_does_not_expose_payload(self):
        for raw in (b"ab\x1b]0;x\rSECRET\x07z", b"x\x1b]8;;\rSECRET"):
            out = wfspill.sanitize(raw)
            self.assertNotIn("SECRET", out)
            self.assertNotIn("\x1b", out)
        self.assertEqual(wfspill.sanitize(b"a\rb\x1b]0;t\x07c\r"), "bc\n")

    def test_cr_inside_osc_in_held_fragment_and_at_eof(self):
        data = b"\x1b]0;x\rSECRET" + b"y" * (wfspill.LINE_HOLD * 2)
        s = wfspill.Sanitizer()
        out = s.feed(data) + s.finish()
        self.assertNotIn(b"SECRET", out)
        s = wfspill.Sanitizer()
        self.assertNotIn(b"SECRET", s.feed(b"q\x1b]0;x\rSECRET") + s.finish())

    def test_inspect_grep_shows_late_match_that_depends_on_the_newline(self):
        n = wfspill.INSPECT_LINE
        line = "a" * (n - 3) + "NEEDLE" + "b" * 50 + "\n"
        for pat in (r"NEEDLE\s", r"NEEDLE(?=\n)", "NEEDLEb"):
            ln = line if pat != r"NEEDLE\s" and pat != r"NEEDLE(?=\n)" else "a" * (n + 10) + "NEEDLE\n"
            out, _ = wfspill.inspect_lines([ln], None, pat, 5, False)
            self.assertIn("NEEDLE", out[0], pat)


class Issue102(unittest.TestCase):
    """C1 controls, unterminated sequences and sequences cut at the line hold (#102)."""

    san = Pure.san

    def test_sequences_removed(self):
        for raw in (b"\x1b[1;31m", b"\xc2\x9b31m", b"\xc2\x9d0;T\xc2\x9c", b"\xc2\x9d0;T\x07",
                    b"\x1bPqDCS\x1b\\", b"\x1bXsos\x1b\\", b"\x1b^pm\xc2\x9c", b"\x1b_apc\x1b\\",
                    b"\xc2\x90dcs\xc2\x9c", b"\xc2\x98sos\xc2\x9c", b"\xc2\x9epm\xc2\x9c",
                    b"\xc2\x9fapc\xc2\x9c", b"\x1b(B\x1b[m", b"\x1b7\x1b8", b"\xc2\x85",
                    b"\xc2\x8d", b"\xc2\x9c", b"\x1bPa\x07b\x1b\\", b"\x1b[1;1 \x01"):
            self.assertEqual(wfspill.sanitize(b"x" + raw + b"y"), "xy\n", raw)
        for raw in (b"\x1b[1;1;1", b"\x1b]0;open", b"\xc2\x9d...", b"\x1bPa\x07b", b"\x1b"):
            self.assertEqual(wfspill.sanitize(b"x" + raw), "x\n", raw)

    def test_interrupted_string_ends_at_esc(self):
        self.assertEqual(wfspill.sanitize(b"\x1bPa\x1b[31mb"), "b\n")
        self.assertEqual(wfspill.sanitize(b"\x1b]0;a\x1b[31mb"), "b\n")

    def test_text_untouched(self):
        text = "\u00e9\u20ac\u2014\u4e2d\U0001F600\u00a0\u00ad\ufffd"
        raw = (text + "\x1b[1m" + text + "\x9b0m" + text).encode()
        want = text * 3 + "\n"
        self.assertEqual(wfspill.sanitize(raw), want)
        for step in (1, 2, 3, 4096):
            self.assertEqual(self.san(raw + b"\n", step), want, step)

    def test_raw_8bit_byte_is_replacement_char(self):
        self.assertEqual(wfspill.sanitize(b"\x9b31m"), "\ufffd31m\n")

    def test_sweep(self):
        hold = wfspill.LINE_HOLD
        forms = [(b"\x1b[", b"m", b"1;"), (b"\xc2\x9b", b"m", b"1;"), (b"\x1b]0;", b"\x07", b"S"),
                 (b"\x1b]0;", b"\x1b\\", b"S"), (b"\x1b]0;", b"\xc2\x9c", b"S"),
                 (b"\xc2\x9d0;", b"\x07", b"S"), (b"\x1bP", b"\x1b\\", b"S"),
                 (b"\x1bP", b"\xc2\x9c", b"S\x07"), (b"\x1b_", b"\x1b\\", b"S"),
                 (b"\xc2\x90", b"\xc2\x9c", b"S"), (b"\x1b(", b"B", b" ")]
        prefixes = list(range(hold - 1200, hold - 100, 37)) + [0, 1, hold - 1]
        for op, term, unit in forms:
            for blen in (10, 280, 300, 1000, hold - 100, hold + 7, 3 * hold):
                body = unit * max(1, blen // len(unit))
                if op == b"\x1b(":
                    body = b" " * min(blen, 50)  # intermediates; a longer run is the open test
                for pre in (prefixes if blen in (280, 300, 1000) else prefixes[::6]):
                    data = b"a" * pre + op + body + term + b"tail\n"
                    want = "a" * pre + "tail\n"
                    for step in (4096, wfspill.READ_CHUNK, len(data)):
                        self.assertEqual(self.san(data, step), want, (op, term, blen, pre, step))

    def test_unterminated_long(self):
        hold = wfspill.LINE_HOLD
        for op in (b"\x1b[", b"\xc2\x9b", b"\x1b]0;", b"\xc2\x9d", b"\x1bP", b"\x1b_",
                   b"\xc2\x90"):
            body = b"1;" * (3 * hold // 2)
            for tail, want in ((b"\nnext\n", "x\nnext\n"), (b"", "x")):
                for step in (4096, wfspill.READ_CHUNK):
                    self.assertEqual(self.san(b"x" + op + body + tail, step), want, (op, tail))

    def test_bel_inside_dcs_across_a_cut(self):
        hold = wfspill.LINE_HOLD
        for pre in (0, hold - 400, hold - 300):
            data = b"a" * pre + b"\x1bP" + b"S" * 200 + b"\x07" + b"S" * 300 + b"\x1b\\z\n"
            for step in (1000, 4096, len(data)):
                self.assertEqual(self.san(data, step), "a" * pre + "z\n", (pre, step))

    def test_memory_bounded(self):
        for op in (b"\x1b[", b"\x1b]0;", b"\x1bP", b"\xc2\x9b", b"\xc2\x9d"):
            s = wfspill.Sanitizer()
            s.feed(b"q" + op)
            for _ in range(320):  # 20 MB
                s.feed(b"1;" * 32768)
                self.assertLessEqual(len(s._buf), wfspill.LINE_HOLD)

    STRINGS = ((b"\x1b]", b"\x07"), (b"\x1b]", b"\xc2\x9c"), (b"\xc2\x9d", b"\xc2\x9c"),
               (b"\x1bP", b"\xc2\x9c"), (b"\xc2\x90", b"\xc2\x9c"), (b"\x1bX", b"\xc2\x9c"),
               (b"\xc2\x98", b"\xc2\x9c"), (b"\x1b^", b"\xc2\x9c"), (b"\xc2\x9e", b"\xc2\x9c"),
               (b"\x1b_", b"\xc2\x9c"), (b"\xc2\x9f", b"\xc2\x9c"))
    VISIBLE = "ERROR \u00e9\u4e2d\U0001F600"

    def test_st_split_at_the_hold_boundary(self):
        hold = wfspill.LINE_HOLD
        for op, term in self.STRINGS:
            for fills in (1, 2, 3):
                # the payload ends so that the first byte of the terminator is the last
                # byte of a fill (and neighbours, so every alignment is hit)
                for adj in (-3, -2, -1, 0, 1, 2):
                    n = fills * hold - len(op) - len(term) + (1 if len(term) == 2 else 0) + adj
                    for tail in (b"", b"\nnext\n"):
                        d = op + b"S" * n + term + self.VISIBLE.encode() + tail
                        want = self.VISIBLE + ("\nnext\n" if tail else "")
                        for step in (1000, 4096, hold, len(d)):
                            self.assertEqual(self.san(d, step), want, (op, term, fills, adj, step))


class Issue102Exec(SpillBase):
    def test_st_split_inline_and_saved(self):
        hold = wfspill.LINE_HOLD
        visible = Issue102.VISIBLE
        for op, term in Issue102.STRINGS[:5]:
            raw = op + b"S" * (hold - len(op) - 1) + term + visible.encode() + b"\nnext\n"
            body = f"import sys;sys.stdout.buffer.write({raw!r});sys.stdout.flush()"
            code, out = self.exec(body)
            self.assertEqual(out, visible + "\nnext\n", (op, term))
            before = set(self.logs())
            self.exec("for i in range(5000): print('line', i)\n" + body)
            log = (set(self.logs()) - before).pop().read_text()
            self.assertIn(visible + "\nnext\n", log, (op, term))


needs_fd = unittest.skipUnless(wf._PRUNE_FD, "no descriptor-relative calls: --apply is refused here")


class Prune(SpillBase):
    STAMP = "20260101T000000Z"

    def mk(self, name, age_days=None, content="x"):
        self.art.mkdir(parents=True, exist_ok=True)
        f = self.art / name
        f.write_text(content)
        if age_days is not None:
            t = __import__("time").time() - age_days * 86400
            os.utime(f, (t, t), follow_symlinks=False)
        return f

    def aid(self, tag="a1b2c3", base="cmd"):
        return f"{self.STAMP}-{base}-{tag}"

    def test_dry_run_lists_only_old(self):
        old = self.mk(self.aid("aaaaaa") + ".log", 7 + 1 / 24)
        new = self.mk(self.aid("bbbbbb") + ".log", 7 - 1 / 24)
        code, out = self.run_aw("prune-artifacts", "--older-than", "7")
        self.assertEqual(code, 1)
        self.assertIn(old.name, out)
        self.assertNotIn(new.name, out)
        self.assertIn("would remove 1 files", out)
        self.assertTrue(old.exists() and new.exists())

    @needs_fd
    def test_apply_removes_old_logs_and_spools(self):
        ol = self.mk(self.aid("aaaaaa") + ".log", 8)
        osp = self.mk("." + self.aid("cccccc") + ".tmp", 8)
        nl = self.mk(self.aid("bbbbbb") + ".log", 6)
        ns = self.mk("." + self.aid("dddddd") + ".tmp", 6)
        code, out = self.run_aw("prune-artifacts", "--older-than", "7", "--apply")
        self.assertEqual(code, 0, out)
        self.assertIn("removed 2 files", out)
        self.assertFalse(ol.exists() or osp.exists())
        self.assertTrue(nl.exists() and ns.exists())
        code, out = self.run_aw("prune-artifacts", "--older-than", "7")
        self.assertEqual(code, 0)
        self.assertIn("nothing to remove", out)

    def test_only_aw_names_qualify(self):
        i = self.aid()
        names = ["notes.txt", "x.log", i + ".log.bak", f"{self.STAMP}-cmd-a1b2c.log",
                 f"{self.STAMP}-cmd-A1B2C3.log"]
        files = [self.mk(n, 30) for n in names]
        code, out = self.run_aw("prune-artifacts", "--older-than", "7")
        self.assertEqual(code, 0)
        self.assertIn("left alone: 5", out)
        self.assertTrue(all(f.exists() for f in files))
        for n in names:
            self.assertNotIn(n, out)

    def test_non_regular_entries_left_alone(self):
        outside = Path(tempfile.mkdtemp(dir=self.tmp)) / (self.aid("eeeeee") + ".log")
        outside.write_text("secret")
        self.art.mkdir(parents=True)
        d = self.art / (self.aid("aaaaaa") + ".log")
        d.mkdir()
        fifo = self.art / (self.aid("bbbbbb") + ".log")
        os.mkfifo(fifo)
        link = self.art / (self.aid("cccccc") + ".log")
        link.symlink_to(outside)
        for x in (d, fifo):
            os.utime(x, (1, 1))
        os.utime(outside, (1, 1))
        os.utime(link, (1, 1), follow_symlinks=False)
        code, out = self.run_aw("prune-artifacts", "--older-than", "1")
        self.assertEqual(code, 0, out)
        self.assertIn("left alone: 3", out)
        self.assertTrue(d.is_dir() and stat.S_ISFIFO(os.lstat(fifo).st_mode))
        self.assertTrue(link.is_symlink() and outside.read_text() == "secret")

    def test_refuses_unsafe_directory(self):
        target = Path(tempfile.mkdtemp(dir=self.tmp))
        f = target / (self.aid() + ".log")
        f.write_text("x")
        os.utime(f, (1, 1))
        self.state.mkdir()
        self.art.symlink_to(target)
        self.assertEqual(self.run_aw("prune-artifacts", "--older-than", "1", "--apply")[0], 2)
        self.assertTrue(f.exists())
        self.art.unlink()
        real = self.tmp / "realstate"
        real.mkdir()
        self.state.rmdir()
        self.state.symlink_to(real)
        self.assertEqual(self.run_aw("prune-artifacts", "--older-than", "1", "--apply")[0], 2)
        self.state.unlink()
        self.state.mkdir()
        self.art.write_text("not a dir")
        self.assertEqual(self.run_aw("prune-artifacts", "--older-than", "1", "--apply")[0], 2)

    def test_missing_directory(self):
        code, out = self.run_aw("prune-artifacts", "--older-than", "1", "--apply")
        self.assertEqual(code, 0)
        self.assertIn("nothing to remove", out)
        self.assertFalse(self.art.exists())

    def test_bad_age(self):
        for bad in ("0", "-3"):
            self.assertEqual(self.run_aw("prune-artifacts", "--older-than", bad)[0], 2, bad)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                self.run_aw("prune-artifacts", "--older-than", "abc")
        self.assertEqual(cm.exception.code, 2)

    def test_matcher_accepts_everything_artifact_name_makes(self):
        for a in ("", "../x", "a b", ".hidden", "café", "n" * 40, "a..b", "-x"):
            n = wfspill.artifact_name(self.STAMP, a, "a1b2c3")
            self.assertEqual(wfspill.artifact_file_kind(n + ".log"), "log", a)
            self.assertEqual(wfspill.artifact_file_kind("." + n + ".tmp"), "spool", a)
        for bad in ("notes.txt", "x.log", self.aid() + ".log.bak", self.aid("A1B2C3") + ".log",
                    f"{self.STAMP}-cmd-a1b2c.log", "." + self.aid() + ".log", self.aid() + ".log\n"):
            self.assertIsNone(wfspill.artifact_file_kind(bad), bad)

    @needs_fd
    def test_end_to_end_with_real_exec(self):
        code, out = self.exec("print('x\\n' * 5000)")
        log = self.logs()[0]
        t = __import__("time").time() - 3 * 86400
        os.utime(log, (t, t))
        code, out = self.run_aw("prune-artifacts", "--older-than", "2", "--apply")
        self.assertEqual(code, 0, out)
        self.assertFalse(log.exists())
        self.assertEqual(self.run_aw("inspect", log.name)[0], 2)

    @needs_fd
    def test_unlink_errors_reported_not_fatal(self):
        a = self.mk(self.aid("aaaaaa") + ".log", 5)
        b = self.mk(self.aid("bbbbbb") + ".log", 5)
        c = self.mk(self.aid("cccccc") + ".log", 5)
        real = os.unlink

        def fake(path, *a_, **kw):
            if path == b.name:
                raise PermissionError(errno.EPERM, "denied")
            if path == c.name:
                real(path, *a_, **kw)
                raise FileNotFoundError(errno.ENOENT, "gone")
            return real(path, *a_, **kw)

        with mock.patch("os.unlink", fake):
            code, out = self.run_aw("prune-artifacts", "--older-than", "1", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("could not remove " + b.name, out)
        self.assertIn("removed 1 files", out)
        self.assertFalse(a.exists())
        self.assertTrue(b.exists())

    def test_live_exec_that_loses_its_spool_returns_child_code(self):
        script = (
            "import glob, os, sys, time\n"
            "sys.stdout.write('y' * 40000 + '\\n'); sys.stdout.flush()\n"
            "end = time.time() + 20\n"
            "while time.time() < end:\n"
            f"    g = glob.glob({str(self.art)!r} + '/.*.tmp')\n"
            "    if g:\n"
            "        os.unlink(g[0]); break\n"
            "    time.sleep(0.05)\n"
            "sys.stdout.write('z' * 40000 + '\\n'); raise SystemExit(3)\n")
        code, out = self.exec(script)
        self.assertEqual(code, 3, out)
        self.assertIn("WARNING: full output was NOT saved", out)

    # --- review findings on 134650a ---
    def old_log(self, root, tag="eeeeee", age=9):
        d = Path(root) / "artifacts"
        d.mkdir(parents=True, exist_ok=True)
        f = d / (self.aid(tag) + ".log")
        f.write_text("x")
        t = __import__("time").time() - age * 86400
        os.utime(f, (t, t))
        return f

    @needs_fd
    def test_state_dir_path_is_derived_lexically_like_exec(self):
        sub = self.tmp / "elsewhere" / "subdir"
        sub.mkdir(parents=True)
        (self.tmp / "link").symlink_to(sub)
        foreign = self.old_log(self.tmp / "elsewhere" / "state")
        own = self.old_log(self.tmp / "state", "aaaaaa")
        self.env["AGENT_WORKFLOW_STATE_DIR"] = f"{self.tmp}/link/../state"
        code, out = self.run_aw("prune-artifacts", "--older-than", "1", "--apply")
        self.assertEqual(code, 0, out)
        self.assertTrue(foreign.exists())
        self.assertFalse(own.exists())

    def test_state_dir_swapped_before_open_is_refused(self):
        self.old_log(self.state, "aaaaaa")
        foreign = self.old_log(self.tmp / "foreign2")
        real, done = os.open, []

        def swap(path, *a, **kw):
            if not done and "dir_fd" not in kw and Path(path) in (self.state, self.art):
                done.append(1)
                self.state.rename(self.tmp / "moved")
                self.state.symlink_to(self.tmp / "foreign2")
            return real(path, *a, **kw)

        with mock.patch("os.open", swap):
            code, out = self.run_aw("prune-artifacts", "--older-than", "1", "--apply")
        self.assertEqual(code, 2, out)
        self.assertTrue(foreign.exists())

    @needs_fd
    def test_state_dir_swapped_after_open_deletes_nothing_foreign(self):
        own = self.old_log(self.state, "aaaaaa")
        foreign = self.old_log(self.tmp / "foreign2")
        real, done = os.listdir, []

        def swap(path=".", *a):
            r = real(path, *a)
            if not done:
                done.append(1)
                self.state.rename(self.tmp / "moved")
                self.state.symlink_to(self.tmp / "foreign2")
            return r

        with mock.patch("os.listdir", swap):
            code, out = self.run_aw("prune-artifacts", "--older-than", "1", "--apply")
        self.assertEqual(code, 0, out)
        self.assertTrue(foreign.exists())
        self.assertFalse((self.tmp / "moved" / "artifacts" / own.name).exists())

    def test_without_descriptor_support_apply_refuses_and_dry_run_lists(self):
        f = self.old_log(self.state)
        with mock.patch.object(wf, "_PRUNE_FD", False):
            code, out = self.run_aw("prune-artifacts", "--older-than", "1", "--apply")
            self.assertEqual(code, 2, out)
            self.assertTrue(f.exists())
            code, out = self.run_aw("prune-artifacts", "--older-than", "1")
            self.assertEqual(code, 1)
            self.assertIn(f.name, out)

    @needs_fd
    def test_entry_replaced_after_listing_is_not_removed(self):
        for how in ("file", "fifo", "symlink", "refresh"):
            with self.subTest(how):
                shutil.rmtree(self.art, ignore_errors=True)
                f = self.old_log(self.state)
                outside = self.tmp / f"out-{how}"
                outside.write_text("keep")
                real, done = os.stat, []

                def swap(path, *a, **kw):
                    r = real(path, *a, **kw)
                    if path == f.name and not done:
                        done.append(1)
                        if how == "refresh":
                            os.utime(f)
                        else:
                            f.unlink()
                            if how == "file":
                                f.write_text("new")
                            elif how == "fifo":
                                os.mkfifo(f)
                            else:
                                f.symlink_to(outside)
                    return r

                with mock.patch("os.stat", swap):
                    code, out = self.run_aw("prune-artifacts", "--older-than", "1", "--apply")
                self.assertEqual(code, 0, out)
                self.assertTrue(os.path.lexists(f))
                self.assertEqual(outside.read_text(), "keep")
                self.assertIn("kept 1 files", out)

    def test_lookalike_names_do_not_qualify(self):
        for n in ("２０２６0101T000000Z-cmd-abcdef.log", "20269999T000000Z-cmd-abcdef.log",
                  "20260101T246000Z-cmd-abcdef.log", ".20260230T000000Z-cmd-abcdef.tmp"):
            self.assertIsNone(wfspill.artifact_file_kind(n), n)
        f = self.mk("20269999T000000Z-cmd-abcdef.log", 30)
        code, out = self.run_aw("prune-artifacts", "--older-than", "1")
        self.assertEqual(code, 0)
        self.assertTrue(f.exists())

    @needs_fd
    def test_stat_error_is_reported_and_exit_1(self):
        f = self.mk(self.aid("aaaaaa") + ".log", 30)
        g = self.mk(self.aid("bbbbbb") + ".log", 30)
        real = os.stat

        def deny(path, *a, **kw):
            if path == f.name:
                raise PermissionError(errno.EACCES, "denied")
            return real(path, *a, **kw)

        with mock.patch("os.stat", deny):
            code, out = self.run_aw("prune-artifacts", "--older-than", "1", "--apply")
        self.assertEqual(code, 1)
        self.assertIn("could not stat " + f.name, out)
        self.assertTrue(f.exists())
        self.assertFalse(g.exists())

    def test_apply_must_be_spelled_out(self):
        f = self.mk(self.aid("aaaaaa") + ".log", 30)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                self.run_aw("prune-artifacts", "--older-than", "1", "--a")
        self.assertEqual(cm.exception.code, 2)
        self.assertTrue(f.exists())
