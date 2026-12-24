"""Deterministic scheduler and mock executor. Pure: no subprocess, network or file writes."""
from __future__ import annotations

import heapq

from . import conditions, pool
from .graph import task_attempts

DEAD = ("failed", "blocked")


class Scheduler:
    """Tracks task status. Ready tasks come back in sorted ID order (or lowest `priority` value
    first, then ID, when a priority dict is set), never more than `cap` running at once. A task with a failed or blocked dependency becomes blocked, never started."""

    def __init__(self, data: dict, cap: int, priority: dict | None = None):
        if cap < 1:
            raise ValueError("concurrency cap must be at least 1")
        self.cap = cap
        self.priority = priority  # tid -> rank (lower starts first, default 0); None: ID order
        self.tasks = {t["id"]: t for t in data["tasks"]}
        self.deps = {i: list(t.get("depends_on", [])) for i, t in self.tasks.items()}
        self.status = {i: t.get("status", "pending") for i, t in self.tasks.items()}
        self.attempts = {i: 0 for i in self.tasks}
        self.skipped: dict[str, str] = {}  # tid -> why a `when` task was bypassed (never run)
        self.held: set = set()  # unknown launches: dead for the graph, still occupying a slot
        # Incremental readiness: every status change goes through _set, which keeps these in step.
        self._rank = {i: n for n, i in enumerate(sorted(self.tasks))}
        self._dependents: dict[str, list[str]] = {i: [] for i in self.tasks}
        for i, ds in self.deps.items():
            for d in ds:
                self._dependents[d].append(i)
        self._unmet = {i: sum(self.status[d] != "done" for d in ds) for i, ds in self.deps.items()}
        self._running = {i for i, s in self.status.items() if s == "running"}
        self._ready = {i for i, s in self.status.items() if s == "pending" and not self._unmet[i]}
        self._dead = [i for i, s in self.status.items() if s in DEAD]  # dependents to re-check

    def _set(self, tid: str, new: str) -> None:
        old = self.status[tid]
        self.status[tid] = new
        self._running.discard(tid)
        self._ready.discard(tid)
        if new == "running":
            self._running.add(tid)
        elif new == "pending" and not self._unmet[tid]:
            self._ready.add(tid)
        elif new == "done" and old != "done":
            for d in self._dependents[tid]:
                self._unmet[d] -= 1
                if self.status[d] == "pending" and not self._unmet[d]:
                    self._ready.add(d)
        if new in DEAD:
            self._dead.append(tid)

    def running(self) -> list[str]:
        return sorted(self._running)

    def propagate_blocked(self) -> list[str]:
        """Mark pending tasks whose dependency failed or is blocked; repeat to a fixed point.
        Order matches repeated sorted sweeps: a task blocked mid-sweep reaches later ids in the
        same sweep and earlier ids in the next."""
        newly: list[str] = []
        sweep = sorted({d for t in self._dead for d in self._dependents[t]}, key=self._rank.get)
        self._dead = []
        while sweep:
            heap = [(self._rank[i], i) for i in sweep]
            heapq.heapify(heap)
            queued, nxt = set(sweep), set()
            while heap:
                r, i = heapq.heappop(heap)
                if self.status[i] != "pending":
                    continue
                self._set(i, "blocked")
                newly.append(i)
                for d in self._dependents[i]:
                    if self.status[d] == "pending":
                        if self._rank[d] > r:
                            if d not in queued:
                                queued.add(d)
                                heapq.heappush(heap, (self._rank[d], d))
                        else:
                            nxt.add(d)
            self._dead = []
            sweep = sorted(nxt, key=self._rank.get)
        return newly

    def _free(self) -> int:
        return max(self.cap - len(self._running) - len(self.held - self._running), 0)

    def _ready_within(self, skip: frozenset | set) -> list[str]:
        cand = self._ready - skip if skip else self._ready
        prio = self.priority
        if not prio:
            return heapq.nsmallest(self._free(), cand)
        return heapq.nsmallest(self._free(), cand, key=lambda i: (prio.get(i, 0), i))

    def ready(self, skip: frozenset | set = frozenset()) -> list[str]:
        """Pending tasks whose dependencies are all done, in priority then ID order, within the
        free capacity (held slots count as busy). Tasks in `skip` are passed over."""
        self.propagate_blocked()
        return self._ready_within(skip)

    def start(self, tid: str, skip: frozenset | set = frozenset()) -> None:
        """Start a task `ready(skip)` returned; pass the same `skip` (and priority)."""
        self.propagate_blocked()
        cand = self._ready - skip if skip else self._ready
        if tid not in cand or (self._free() < len(cand) and tid not in self._ready_within(skip)):
            raise ValueError(f"task {tid} is not ready")
        self._set(tid, "running")
        self.attempts[tid] += 1

    def ready_ids(self) -> list[str]:
        """Every pending task whose dependencies are all done, sorted, ignoring the cap."""
        self.propagate_blocked()
        return sorted(self._ready)

    def bypass(self, tid: str, reason: str) -> None:
        """Settle a ready task without running it (its `when` is false): done, no attempt, so
        its dependents proceed. The reason is kept in `skipped`."""
        self.propagate_blocked()
        if tid not in self._ready:
            raise ValueError(f"task {tid} is not ready")
        self.skipped[tid] = reason
        self._set(tid, "done")

    def bypass_false(self, findings_of=lambda dep: None, keep=()) -> dict[str, str]:
        """Bypass every ready task whose `when` is false, to a fixed point (a skip can make a
        conditional dependent ready). `findings_of` is conditions.holds' injected fact. Returns
        {tid: reason} for what was bypassed now. Tasks in `keep` (held back by the caller, e.g. behind
        stale work) stay pending, so their dependents wait too."""
        out: dict[str, str] = {}
        while True:
            todo = [(i, conditions.holds(self.tasks[i], self.tasks, findings_of))
                    for i in self.ready_ids() if self.tasks[i].get("when") and i not in keep]
            todo = [(i, why) for i, (ok, why) in todo if not ok]
            if not todo:
                return out
            for i, why in todo:
                self.bypass(i, why)
                out[i] = why

    def defer(self, tid: str) -> None:
        """Take back a start that never launched (the cap dropped meanwhile): pending again."""
        if self.status[tid] != "running":
            raise ValueError(f"task {tid} is not running")
        self._set(tid, "pending")  # keeps the running and ready sets in step
        self.attempts[tid] -= 1

    def finish(self, tid: str, ok: bool, retry: bool = True) -> str:
        """Record an outcome; a failed task with attempts left goes back to pending (retry),
        unless `retry` is False (a launch whose result is unknown must not start a second agent)."""
        if self.status[tid] != "running":
            raise ValueError(f"task {tid} is not running")
        if ok:
            self._set(tid, "done")
        elif retry and self.attempts[tid] < task_attempts(self.tasks[tid]):
            self._set(tid, "pending")
        else:
            self._set(tid, "failed")
        return self.status[tid]

    def invalidate(self, changed: list[str] | tuple[str, ...]) -> list[str]:
        """An upstream task's commit changed: send its transitive dependents (and only them) back
        to pending so they re-run; the changed tasks and unrelated tasks keep their status.
        Returns the reset ids, sorted. Refused while an affected task is running."""
        for tid in changed:
            if tid not in self.tasks:
                raise ValueError(f"unknown task {tid}")
        affected, stack = set(), list(changed)
        while stack:
            for d in self._dependents[stack.pop()]:
                if d not in affected:
                    affected.add(d)
                    stack.append(d)
        affected -= set(changed)  # a cycle-free graph never reaches them, but stay safe
        busy = sorted(affected & (self._running | self.held))
        if busy:
            raise ValueError(f"cannot re-run running or held task(s): {', '.join(busy)}")
        for tid in affected:
            self.status[tid] = "pending"
            self.attempts[tid] = 0
            self.skipped.pop(tid, None)
        self._unmet = {i: sum(self.status[d] != "done" for d in ds) for i, ds in self.deps.items()}
        self._ready = {i for i, s in self.status.items() if s == "pending" and not self._unmet[i]}
        self._dead = [i for i, s in self.status.items() if s in DEAD]
        return sorted(affected)

    def finished(self) -> bool:
        self.propagate_blocked()
        return not self.running() and not self.ready()


def run_mock(data: dict, cap: int, fail: frozenset | set = frozenset(), facts_of=None) -> dict:
    """Run the workflow with a mock provider: every launch succeeds unless its task ID is in
    `fail`. Each round starts the ready set and then completes it, so rounds show parallelism.
    Returns {"rounds": [{"start": [...], "results": {id: status}, "blocked": [...]}],
    "status": {id: status}, "attempts": {id: n}} plus "skipped": {id: reason} only when a task was skipped. A ready task whose `when`
    is false is bypassed (status done, never started) and listed under the round it preceded as
    "skipped"; the mock cannot read findings, so an unknown finding counts as holding.
    `facts_of(task, prior, info) -> dict` (info: launched, status, skipped, log) makes each started
    task that sets `reuse` get pool.decide's answer in its round's "workers" {id: [decision, reasons]};
    nothing is reused, the mock launches nothing."""
    sched = Scheduler(data, cap)
    rounds, skipped = [], {}
    log: list[str] = []
    by_id = {t["id"]: t for t in data["tasks"]}
    while True:
        bypassed = sched.bypass_false()  # a false `when` skips; an unknown finding holds
        skipped.update(bypassed)
        batch = sched.ready()
        if not batch:
            if bypassed:
                rounds.append({"start": [], "results": {}, "blocked": [], "skipped": sorted(bypassed)})
            break
        workers = {}
        for tid in batch:
            sched.start(tid)
            if facts_of and "reuse" in by_id[tid]:
                prior = by_id.get(by_id[tid]["reuse"])
                info = {"launched": set(log), "status": dict(sched.status),
                        "skipped": set(skipped), "log": list(log)}
                workers[tid] = list(pool.decide(by_id[tid], prior, facts_of(by_id[tid], prior, info)))
            log.append(tid)
        results = {tid: sched.finish(tid, tid not in fail) for tid in sorted(batch)}
        rounds.append({"start": batch, "results": results,
                       "blocked": sched.propagate_blocked()})
        if workers:
            rounds[-1]["workers"] = workers
        if bypassed:
            rounds[-1]["skipped"] = sorted(bypassed)
    sched.propagate_blocked()
    result = {"rounds": rounds, "status": dict(sched.status), "attempts": dict(sched.attempts)}
    if skipped:  # only a version 2 `when` adds the key: a version 1 result keeps its shape
        result["skipped"] = skipped
    return result
