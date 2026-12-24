"""Durable run state: one versioned JSON file per run, written atomically, behind a run lock.

Standard library only. The caller passes the atomic writer (workflow.atomic_write), so this
module stays free of imports from scripts/workflow.py. Layout: <root>/<run id>/state.json and
<root>/<run id>/run.lock, plus <root>/.identity/<device>-<inode>.lock for the workflow file
itself. The lock is an flock held for the life of the process, so a crash
frees it; without fcntl a lock file created exclusively is used (remove it by hand after a
crash).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
import unicodedata
from pathlib import Path

from .graph import task_attempts

STATE_VERSION = 1
# The vocabulary of a run. The scheduler uses pending, running, done, failed and blocked; the
# rest are recorded by pause, resume, cancel and approval handling (later tickets).
RUN_STATUSES = ("pending", "ready", "running", "awaiting approval", "completed", "failed",
                "blocked", "cancelled")
TERMINAL = ("completed", "failed", "blocked", "cancelled")
_SCHEDULER_TO_RUN = {"done": "completed"}  # the scheduler says done, a run says completed


class RunStoreError(Exception):
    """The run state cannot be read, is of another version, or the run is locked."""


class RunLocked(RunStoreError):
    """Another runner holds the run lock."""


CONTROLS = ("paused", "cancelled")  # run-level control states, kept under state["control"]
_CANCELLABLE = ("pending", "ready", "awaiting approval", "blocked")


def run_id(workflow_path: Path) -> str:
    """A stable id for a workflow file: its stem plus a hash of its resolved path."""
    resolved = str(Path(workflow_path).expanduser().resolve())
    stem = "".join(c if c.isalnum() or c in "-_" else "_" for c in Path(resolved).stem)[:30]
    return f"{stem}-{hashlib.sha256(resolved.encode()).hexdigest()[:8]}"


def workflow_digest(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def file_identity(path: Path) -> tuple[str, ...] | None:
    """Keys every name of a workflow file shares, or None when it cannot be read (callers
    refuse then: a run without its identity locks could run twice). The file's `<device>-<inode>`
    covers hard links and symlinks; the parent directory's `<device>-<inode>` plus the folded
    base name (Unicode NFC, case) covers case and normalization variants and survives an editor
    replacing the file with a new inode. Folding can make two files that differ only in case
    share a lock on a case-sensitive filesystem; that only refuses them while one runs."""
    p = Path(path).expanduser()
    try:
        st, parent = os.stat(p), os.stat(p.parent)
    except OSError:
        return None
    name = unicodedata.normalize("NFC", p.name).casefold()
    return (f"{st.st_dev}-{st.st_ino}",
            f"{parent.st_dev}-{parent.st_ino}-" + hashlib.sha256(name.encode()).hexdigest()[:16])


@contextlib.contextmanager
def _exclusive(lock_path: Path):
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RunStoreError(f"cannot create the run state directory {lock_path.parent}: {exc}")
    try:
        import fcntl
    except ImportError:
        fcntl = None
    if fcntl:
        try:
            fh = open(lock_path, "a")
        except OSError as exc:
            raise RunStoreError(f"cannot open the run lock {lock_path}: {exc}")
        with fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise RunLocked(f"run is locked by another runner ({lock_path})")
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)
        return
    try:
        os.close(os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
    except FileExistsError:
        raise RunLocked(f"run is locked by another runner ({lock_path}); remove it if no "
                        "run is active")
    except OSError as exc:
        raise RunStoreError(f"cannot create the run lock {lock_path}: {exc}")
    try:
        yield
    finally:
        with contextlib.suppress(OSError):
            os.unlink(lock_path)


class RunStore:
    def __init__(self, root: Path, rid: str, write, identity: tuple[str, ...] | None = None):
        self.identity = identity  # see file_identity
        self.dir = Path(root) / rid
        self.path = self.dir / "state.json"
        self.lock_path = self.dir / "run.lock"
        self.control_path = self.dir / "control.json"
        self._write = write

    @contextlib.contextmanager
    def lock(self):
        """Hold the run lock for the block; a second runner is refused, never queued. Two locks
        are taken: one per run id (the resolved path) and one per file identity key (see
        file_identity), so a case variant, a Unicode-equivalent name or a hard link of the workflow
        file, which resolve to other paths, still meet the same lock."""
        with contextlib.ExitStack() as stack:
            stack.enter_context(_exclusive(self.lock_path))
            for key in self.identity or ():
                stack.enter_context(_exclusive(self.dir.parent / ".identity" / f"{key}.lock"))
            yield

    def load(self) -> dict | None:
        """The stored state, or None when the run has none yet."""
        try:
            if not self.path.exists():
                return None
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RunStoreError(f"run state {self.path} is unreadable ({exc}); fix or remove it")
        if not isinstance(doc, dict) or not isinstance(doc.get("tasks"), dict):
            raise RunStoreError(f"run state {self.path} is not a run state object")
        if doc.get("version") != STATE_VERSION:
            raise RunStoreError(f"run state {self.path} is version {doc.get('version')!r}; "
                                f"this toolkit reads version {STATE_VERSION}")
        for tid, t in sorted(doc["tasks"].items()):
            if not isinstance(t, dict):
                raise RunStoreError(f"run state {self.path}: task {tid!r} is not an object")
            if t.get("status") not in RUN_STATUSES:
                raise RunStoreError(f"run state {self.path} has unknown status "
                                    f"{t.get('status')!r} for task {tid!r}")
            if type(t.get("attempts")) is not int or t["attempts"] < 0:
                raise RunStoreError(f"run state {self.path}: task {tid!r} has no valid "
                                    "attempts count")
        return doc

    def save(self, doc: dict) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            self._write(self.path, (json.dumps(doc, indent=2, sort_keys=True) + "\n").encode(
                "utf-8"), 0o600)
        except OSError as exc:
            raise RunStoreError(f"cannot write run state {self.path}: {exc}")

    @contextlib.contextmanager
    def _mailbox(self):
        """A short blocking lock around the control file, so a request written while the
        runner folds one in is never read, saved and then deleted unseen. If the lock cannot
        be taken the operation is refused: an unlocked mailbox could lose a cancel."""
        path = self.dir / "control.lock"
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            try:
                import fcntl
            except ImportError:
                fcntl = None
            if fcntl:
                fh = open(path, "a")
            else:  # no flock: a lock file created exclusively (never broken: a holder may be slow)
                fh = None
                for _ in range(200):
                    try:
                        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                        break
                    except FileExistsError:
                        time.sleep(0.05)
                else:
                    raise OSError(f"{path} stays locked; remove it if no aw command is running")
        except OSError as exc:
            raise RunStoreError(f"cannot lock the control mailbox {path}: {exc}")
        if fcntl:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX)
            except OSError as exc:
                fh.close()
                raise RunStoreError(f"cannot lock the control mailbox {path}: {exc}")
        try:
            yield
        finally:
            if fcntl:
                fcntl.flock(fh, fcntl.LOCK_UN)
                fh.close()
            else:
                with contextlib.suppress(OSError):
                    path.unlink()

    def request(self, kind: str, reason: str = "") -> None:
        """Ask a live run to pause or cancel: one small atomic file, written without the run
        lock. The live run folds it into the state at its next check (see take_request)."""
        if kind not in ("pause", "cancel"):
            raise RunStoreError(f"unknown control request {kind!r}")
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
            with self._mailbox():
                cur = self.peek_request()
                if cur and cur["request"] == "cancel":
                    return  # a cancel is never downgraded to a pause
                self._write(self.control_path, (json.dumps({"request": kind, "reason": reason})
                                                + "\n").encode("utf-8"), 0o600)
        except OSError as exc:
            raise RunStoreError(f"cannot write {self.control_path}: {exc}")

    def peek_request(self) -> dict | None:
        """The pending request, or None. An unreadable or odd file counts as a cancel: a
        control file nobody can read must never be mistaken for 'carry on'."""
        try:
            doc = json.loads(self.control_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            return {"request": "cancel", "reason": "unreadable control file"}
        if not isinstance(doc, dict) or doc.get("request") not in ("pause", "cancel"):
            return {"request": "cancel", "reason": "unreadable control file"}
        return {"request": doc["request"], "reason": str(doc.get("reason") or "")}

    def take_request(self, doc: dict) -> str | None:
        """Fold a pending request into `doc` and save it, then delete the file. Returns
        "pause" or "cancel" when the state now says so, else None (also when the request is
        moot, e.g. a pause after a cancel). The file goes only after the state is saved, so a
        crash in between replays the request, which is idempotent."""
        with self._mailbox():
            req = self.peek_request()
            if not req:
                return None
            kind = req["request"]
            try:
                apply_control(doc, kind, req["reason"])
            except RunStoreError:
                kind = None
            else:
                self.save(doc)
            with contextlib.suppress(OSError):
                self.control_path.unlink()
            return kind

    def new(self, data: dict) -> dict:
        return {"version": STATE_VERSION, "digest": workflow_digest(data),
                "tasks": {t["id"]: {"status": "pending", "attempts": 0} for t in data["tasks"]}}

    def record(self, doc: dict, status: dict, attempts: dict) -> None:
        """Copy the scheduler's statuses and attempts into the state and write it; the launch
        journal, inputs and outputs a task already has are kept."""
        cancelled = (doc.get("control") or {}).get("state") == "cancelled"
        for tid, st in status.items():
            if cancelled and doc["tasks"].get(tid, {}).get("status") == "cancelled":
                continue  # the scheduler still says pending; the cancel stands
            doc["tasks"].setdefault(tid, {}).update(
                status=_SCHEDULER_TO_RUN.get(st, st), attempts=attempts.get(tid, 0))
        self.save(doc)


def control_of(doc: dict | None) -> dict:
    c = (doc or {}).get("control")
    return c if isinstance(c, dict) and c.get("state") in CONTROLS else {}


def apply_control(doc: dict, kind: str, reason: str = "") -> bool:
    """Pause or cancel a stored run. Returns True when the state changed, False when it
    already said so (idempotent). A cancelled run cannot be paused, and a run with nothing
    left to do has nothing to pause or cancel. Cancel marks every task that has not started
    `cancelled`; a task still `running` stays so, because an agent may be behind it: this
    toolkit cannot stop an agent, so check `orca agent list`."""
    cur = control_of(doc).get("state")
    live = [t for t in doc["tasks"].values() if not t.get("removed")]
    if kind == "pause":
        if cur == "cancelled":
            raise RunStoreError("the run is cancelled; there is nothing to pause")
        if cur == "paused":
            return False
        if live and all(t["status"] in ("completed", "failed", "blocked", "cancelled")
                        for t in live):
            raise RunStoreError("the run has nothing left to run; there is nothing to pause")
        doc["control"] = {"state": "paused", "reason": reason}
        return True
    if kind == "cancel":
        if cur == "cancelled":
            return False
        if live and all(t["status"] == "completed" for t in live):
            raise RunStoreError("the run is completed; there is nothing to cancel")
        for t in live:
            if t["status"] in _CANCELLABLE:
                t["status"] = "cancelled"
        doc["control"] = {"state": "cancelled", "reason": reason}
        return True
    raise RunStoreError(f"unknown control {kind!r}")


def clear_pause(doc: dict) -> bool:
    """Lift a pause; False when the run was not paused. A cancelled run cannot be resumed."""
    cur = control_of(doc).get("state")
    if cur == "cancelled":
        raise RunStoreError("the run is cancelled and cannot be resumed; start a new run "
                            "(check `orca agent list` for tasks it left running)")
    if cur == "paused":
        del doc["control"]
        return True
    return False


def unstopped(entry: dict) -> bool:
    """A task whose agent may still be editing its checkout though the task is settled: its
    launch result was unknown, or it timed out or gave no valid answer. Its journal is kept
    until a person confirms it stopped (mark it done in the graph file, or remove the run)."""
    return entry.get("status") != "completed" and bool(
        entry.get("unstopped") or (entry.get("launch") or {}).get("state") in ("launching", "unknown"))


def refuse_unfinished(doc: dict | None, path: Path) -> None:
    """A task still `running` in a stored run may have an agent behind it; starting over could
    launch it twice. Resume and reconcile arrive in a later ticket, so refuse for now."""
    if doc and any(t["status"] == "running" or unstopped(t) for t in doc["tasks"].values()):
        raise RunStoreError(f"{path} has tasks still running or not confirmed stopped (an agent "
                            "may be behind them); "
                            "check `orca agent list`, then remove the file to start over")


def summary(doc: dict) -> dict[str, int]:
    out: dict[str, int] = {}
    for t in doc["tasks"].values():
        if not t.get("removed"):
            out[t["status"]] = out.get(t["status"], 0) + 1
    return out


def _hash_file(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def fingerprints(data: dict, base: Path, bases: dict | None = None) -> dict[str, dict]:
    """tid -> {"inputs": digest, "outputs": {path: sha256 or None}}. A task's inputs digest covers
    its own definition and, for each dependency, that dependency's inputs digest and current
    output hashes, so a change anywhere upstream changes everything below it. Output paths are
    read relative to the task's own checkout, `bases[tid]`, else `base`; a missing file hashes to
    None."""
    tasks = {t["id"]: t for t in data["tasks"]}
    out: dict[str, dict] = {}
    todo = sorted(tasks)
    while todo:  # dependencies first; the graph is acyclic (validated)
        later = []
        for tid in todo:
            deps = tasks[tid].get("depends_on", [])
            if any(d not in out for d in deps):
                later.append(tid)
                continue
            root = Path((bases or {}).get(tid) or base)
            outputs = {p: _hash_file(root / p) for p in tasks[tid].get("outputs", [])}
            docs = {p: _hash_file(root / p) for p in tasks[tid].get("docs", [])}
            body = {"task": {k: v for k, v in tasks[tid].items() if k != "status"}, "docs": docs,
                    "deps": {d: [out[d]["inputs"], out[d]["outputs"]] for d in sorted(deps)}}
            out[tid] = {"inputs": hashlib.sha256(
                json.dumps(body, sort_keys=True).encode()).hexdigest(), "outputs": outputs}
        if len(later) == len(todo):
            raise RunStoreError("the workflow has a dependency cycle or unknown dependency")
        todo = later
    return out


def reconcile(doc: dict, data: dict, base: Path, bases: dict | None = None,
              lost: frozenset | set = frozenset()) -> tuple[dict, dict]:
    """Decide what a resumed run does with each task. Returns (status, recover): `status` maps
    each task to the scheduler status to start from (done, failed, running or pending), and
    `recover` maps each task that was running to its stored launch journal. A completed task is
    kept only if its inputs digest and output hashes still equal the recorded ones; anything
    changed goes back to pending, and so does one in `lost` (its checkpoint commit is no longer
    in its checkout). A failed task stays failed. A blocked one starts over.

    Rule for a stored skip (a completed task with a `skipped` reason): it is kept only if (1) the
    task is kept done by the checks above and the graph does not mark it done itself, (2) no
    task it depends on stopped being skipped (reopened, or explicitly completed in the graph),
    and (3) the caller did not put it in `lost` (an unlocatable producer checkout). Otherwise the
    label is dropped and the task is decided again."""
    now = fingerprints(data, base, bases)
    in_graph = {t["id"] for t in data["tasks"]}
    dropped: set = set()  # tasks that were skipped and no longer are
    for tid, e in sorted(doc["tasks"].items()):
        if tid not in in_graph and e.get("status") == "running":
            raise RunStoreError(f"task {tid} was running when this run stopped but is no longer "
                                "in the workflow; put it back to settle it, or remove the run "
                                "state after checking `orca agent list`")
    for tid in [i for i in doc["tasks"] if i not in in_graph]:
        # a task taken out of the graph leaves the run, unless an agent may still be working on
        # it: that journal stays, so putting the task back never launches it a second time
        if not unstopped(doc["tasks"][tid]):
            del doc["tasks"][tid]
        else:
            doc["tasks"][tid]["removed"] = True  # kept as a guard only: status ignores it
    status: dict[str, str] = {}
    recover: dict[str, dict] = {}
    for t in data["tasks"]:
        tid = t["id"]
        e = doc["tasks"].get(tid)
        if e:
            e.pop("removed", None)
        st = e["status"] if e else "pending"
        if t.get("status") == "done":  # marked done in the graph file itself: nothing to rerun
            status[tid] = "done"
            if e:  # a person confirmed the agent stopped: its hold ends
                e.pop("unstopped", None)
                if e.pop("skipped", None):  # an explicit completion is not a retained skip
                    dropped.add(tid)
                if (e.get("launch") or {}).get("state") in ("launching", "unknown"):
                    e["launch"]["state"] = "launched"
        elif st == "completed" and tid not in lost and e.get("inputs") == now[tid]["inputs"] \
                and e.get("outputs") == now[tid]["outputs"]:
            status[tid] = "done"
        elif st == "failed" or (e and st == "pending" and e["attempts"] >= task_attempts(t)
                                and e["attempts"] > 0):  # no attempt left, however it was recorded
            status[tid] = "failed"
        elif st == "running":
            status[tid] = "running"
            recover[tid] = e.get("launch") or {}
        else:
            status[tid] = "pending"
    changed = True
    while changed:  # a task that runs again invalidates everything that was built on it
        changed = False
        for t in data["tasks"]:
            tid = t["id"]
            if status[tid] == "done" and t.get("status") != "done" and any(
                    status[d] in ("pending", "running") for d in t.get("depends_on", [])):
                status[tid] = "pending"
                changed = True
    for tid, e in doc["tasks"].items():  # a skip label belongs to a task that stays skipped
        if e.get("skipped") and status.get(tid) != "done":
            e.pop("skipped")
            dropped.add(tid)
    changed = True
    while changed:  # a skip rests on its producers' state: if one stops being skipped, decide again
        changed = False
        for t in data["tasks"]:
            e = doc["tasks"].get(t["id"])
            if e and e.get("skipped") and status[t["id"]] == "done" and t.get("status") != "done" \
                    and dropped.intersection(t.get("depends_on", [])):
                status[t["id"]] = "pending"
                e.pop("skipped")
                dropped.add(t["id"])
                changed = True
    for t in data["tasks"]:  # a task that starts over starts with a fresh attempt count; one
        e = doc["tasks"].get(t["id"])  # pending after a failed attempt keeps what it used
        if e and status[t["id"]] == "pending" and e["status"] != "pending":
            e["attempts"] = 0
    return status, recover
