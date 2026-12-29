"""Offline Linux store benchmark. No provider, accounts file or project DB is used.

python3 tools/bench_scale.py --workers 5 --seconds 60
python3 tools/bench_scale.py --workers 20 --mode batch --journal DELETE
Set TMPDIR on the data filesystem to measure disk contention. The in-process
workload adds event rows, explicit retries and lease renewals to the attempt
updates. Use --emit-only for a separate stream-json pipe fixture.
"""
from __future__ import annotations

import argparse
from collections import Counter
import contextlib
import json
import math
import os
import platform
import queue
import random
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from summon_core.capacity import admit_and_reserve
from summon_core.lease import pick_next_queued, release_leases, renew_lease
from summon_core.proc import process_birth_token
from summon_core.store import Store, now_ms, wal_reset_safe


def percentiles(values):
    ordered = sorted(values)
    return {f"p{q}": round(ordered[math.ceil(q * len(ordered) / 100) - 1], 3)
            if ordered else None for q in (50, 95, 99)}


def resources():
    status = Path("/proc/self/status").read_text().splitlines()
    rss = next(int(line.split()[1]) for line in status if line.startswith("VmRSS:"))
    return {"rss_mib": rss / 1024, "threads": len(os.listdir("/proc/self/task")),
            "fds": len(os.listdir("/proc/self/fd")) - 1}


def limits():
    """Report the tightest visible ancestor ceiling, without disclosing paths."""
    root = Path("/sys/fs/cgroup")
    group = next((line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines()
                  if line.startswith("0::")), None)
    if group is None:
        return None
    ceilings = {}
    leaf = root / group.lstrip("/")
    if ".." in leaf.parts or not leaf.is_dir():
        return None
    for key in ("memory.max", "pids.max", "cpu.max"):
        values = []
        for parent in (leaf, *leaf.parents):
            if (parent / key).is_file():
                parts = (parent / key).read_text().split()
                if parts[0] != "max":
                    values.append(int(parts[0]) / int(parts[1]) if len(parts) == 2 else int(parts[0]))
            if parent == root:
                break
        ceilings[key] = min(values, default="max")
    return ceilings


def environment(path):
    mem = Path("/proc/meminfo").read_text().splitlines()[0]
    return {"os": platform.freedesktop_os_release()["PRETTY_NAME"], "kernel": platform.release(),
            "python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
            "git": subprocess.check_output(["git", "--version"], text=True).strip(),
            "filesystem": subprocess.check_output(["findmnt", "-n", "-o", "FSTYPE", "-T", path.parent], text=True).strip(),
            "cpus": len(os.sched_getaffinity(0)), "ram_mib": int(mem.split()[1]) // 1024,
            "cgroup_v2": limits(), "wal_eligible": wal_reset_safe()}


def emit(task, seconds, start, delay, failure):
    """One heartbeat and ten tool events per second on a fixed monotonic schedule."""
    for tick in range(seconds * 10):
        due = start + tick / 10
        time.sleep(max(0, due - time.monotonic()))
        if delay:
            time.sleep(delay)
        if time.monotonic() >= start + seconds:
            break  # Record missed ticks under saturation instead of extending the workload.
        kinds = ("heartbeat", "tool") if tick % 10 == 0 else ("tool",)
        for kind in kinds:
            yield json.dumps({"type": kind, "task": task, "tick": tick, "at": time.monotonic_ns()})
    time.sleep(max(0, start + seconds - time.monotonic()))
    yield json.dumps({"type": "result", "task": task, "is_error": failure})


def reserve(store, count):
    """Measure startup with free slots, including each repeated queue scan."""
    store.upsert_account("mock", "claude", "default", slots=count, auth="authenticated")
    for _ in range(count):
        store.add_task({"role": "maker", "cli": "claude", "permission": "read-only"})
    selects = 0

    def trace(sql):
        nonlocal selects
        if sql.lstrip().upper().startswith("SELECT"):
            selects += 1

    jobs, times = [], []
    birth = process_birth_token(os.getpid())
    ready = time.monotonic()
    for i in range(count):
        store._conn.set_trace_callback(trace)
        try:
            task = pick_next_queued(store, dispatch_index=i)[0]["id"]
        finally:
            store._conn.set_trace_callback(None)
        key = f"mock:{task}"
        decision, attempt, fence = admit_and_reserve(
            store, task, birth, max_unread_results=count, ram_floor_mb=0,
            free_ram_mb=2048, lease_resource=key,
        )
        if decision.action != "admit" or attempt is None or fence is None:
            raise RuntimeError(f"admission failed at worker {i+1}: {decision.reason}")
        times.append((time.monotonic() - ready) * 1000)
        jobs.append((task, attempt, key, fence))
    return jobs, times, selects


def benchmark(path, args, stack):
    os.environ["SUMMON_JOURNAL_MODE"] = args.journal
    os.environ["SUMMON_MAX_WIP"] = str(args.workers)
    meta = environment(path)
    if meta["filesystem"] in {"tmpfs", "ramfs"}:
        print("Memory filesystem detected. Set TMPDIR on the data disk to measure storage latency.",
              file=sys.stderr)
    baseline = resources()
    peak = dict(baseline)
    db = stack.enter_context(Store(path))
    workers = [stack.enter_context(Store(path)) for _ in range(args.workers)]
    writer = stack.enter_context(Store(path)) if args.mode == "batch" else None
    reader = stack.enter_context(Store(path, read_only=True))
    for store in [db, *workers, *([writer] if writer else [])]:
        if (store.query_one("PRAGMA journal_mode")[0].upper() != args.journal or
                store.query_one("PRAGMA synchronous")[0] != 2):
            raise RuntimeError("journal or FULL synchronous setting did not take effect")
    jobs, admission, selects = reserve(db, args.workers)
    seconds = args.seconds + args.warmup
    start = 0.0
    transactions, visibility, retries, drift = [], [], [], []
    submitted, handled, worker_ids = {}, {}, set()
    backlog = queue.Queue(maxsize=4 * args.workers)
    failed = threading.Event()
    failures, lock_errors = [], []
    emitted = {task: 0 for task, *_ in jobs}
    wal = Path(str(path) + "-wal")
    wal_peak = 0
    sequence = db.latest_event_seq()
    generator = random.Random(args.seed)
    faults = [generator.random() < args.error_rate for _ in jobs]

    def locked(exc):
        return (getattr(exc, "sqlite_errorcode", 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)

    def measure_api(operation, *pos, **kw):
        # A provider-independent call can exceed SQLite's busy timeout. Count
        # the failed operation and let the next tick run, without hiding it.
        try:
            return operation(*pos, **kw)
        except sqlite3.OperationalError as exc:
            if not locked(exc):
                raise
            lock_errors.append(operation.__name__)
            return None

    def write(conn_store, batch):
        before = time.monotonic()
        while True:
            try:
                with conn_store.tx() as conn:
                    for attempt, event in batch:
                        conn_store.append_event("mock." + event["type"], event,
                                                task_id=event["task"], conn=conn)
                        cur = conn.execute(
                            "UPDATE attempt SET phase=?,last_event_at=? WHERE id=? AND ended IS NULL",
                            (event["type"], now_ms(), attempt),
                        )
                        if cur.rowcount != 1:
                            raise RuntimeError("attempt ended during telemetry")
                break
            except sqlite3.OperationalError as exc:
                if not locked(exc):
                    raise
                if failed.is_set() or time.monotonic() >= start + seconds:
                    lock_errors.append("telemetry")
                    return
                retries.append(time.monotonic())
                time.sleep(0.001)
        if before >= start + args.warmup:
            transactions.append((time.monotonic() - before) * 1000)

    def batch_writer():
        try:
            while True:
                try:
                    item = backlog.get(timeout=0.1)
                except queue.Empty:
                    if failed.is_set():
                        return
                    continue
                if item is None:
                    return
                batch = [item]
                until = time.monotonic() + args.batch_ms / 1000
                while len(batch) < args.workers * 2:
                    try:
                        item = backlog.get(timeout=max(0, until - time.monotonic()))
                    except queue.Empty:
                        break
                    if item is None:
                        write(writer, batch)
                        return
                    batch.append(item)
                write(writer, batch)
        except BaseException as exc:
            failures.append(exc)
            failed.set()
            raise

    def enqueue(item):
        while not failed.is_set():
            try:
                backlog.put(item, timeout=0.1)
                return
            except queue.Full:
                continue
        raise RuntimeError("batch writer failed")

    def sync():
        nonlocal start
        start = time.monotonic()

    barrier = threading.Barrier(args.workers + 1, action=sync)

    def worker(store, job, inject):
        task, attempt, key, fence = job
        try:
            worker_ids.add(threading.get_ident())
            barrier.wait()
            renewal = start
            for line in emit(task, seconds, start, args.latency_ms / 1000, inject):
                if failed.is_set():
                    raise RuntimeError("peer failed")
                event = json.loads(line)
                if time.monotonic() >= renewal and event["type"] != "result":
                    renewed = measure_api(renew_lease, store, key, attempt, fence, ttl_ms=30_000)
                    if renewed is False:
                        # Stop this worker. Let peers finish so the report includes lost work.
                        return None
                    if renewed:
                        renewal += 10
                for control in measure_api(store.poll_pending_controls, task, attempt) or ():
                    measure_api(store.mark_control, control["id"], "joined")
                    handled[control["id"]] = time.monotonic_ns()
                if event["type"] == "result":
                    return event["is_error"]
                emitted[task] += 1
                if writer:
                    enqueue((attempt, event))
                else:
                    write(store, [(attempt, event)])
        except BaseException as exc:
            failures.append(exc)
            failed.set()
            raise

    def observe():
        nonlocal sequence, wal_peak
        for row in reader.query("SELECT seq, data_json FROM event WHERE seq>? AND kind='mock.heartbeat' ORDER BY seq",
                                (sequence,)):
            sequence = row["seq"]
            event = json.loads(row["data_json"])
            if event["tick"] >= args.warmup * 10:
                visibility.append((time.monotonic_ns() - event["at"]) / 1e6)
                drift.append((event["at"] / 1e9 - start - event["tick"] / 10) * 1000)
        for metric, value in resources().items():
            peak[metric] = max(peak[metric], value)
        if wal.exists():
            wal_peak = max(wal_peak, wal.stat().st_size)

    with ThreadPoolExecutor(max_workers=args.workers + int(bool(writer))) as pool:
        drain = pool.submit(batch_writer) if writer else None
        futures = []
        try:
            for inputs in zip(workers, jobs, faults):
                futures.append(pool.submit(worker, *inputs))
            barrier.wait()
            sent = 0
            while not failed.is_set() and not all(f.done() for f in futures):
                now = time.monotonic() - start
                if args.warmup + sent <= now < seconds - 0.1:
                    task, attempt, *_ = jobs[sent % len(jobs)]
                    requested = time.monotonic_ns()
                    cid = measure_api(db.queue_control, task, "steer", attempt_id=attempt, require_live_attempt=True)
                    if cid is not None:
                        submitted[cid] = requested
                    sent += 1
                measure_api(observe)
                time.sleep(0.01)
            if failures:
                raise failures[0]
            if drain:
                if not failed.is_set():
                    enqueue(None)
                drain.result()
            results = [f.result() for f in futures]
        finally:
            failed.set()
            barrier.abort()
            if drain and not drain.done():
                with contextlib.suppress(queue.Full):
                    backlog.put_nowait(None)
    observe()
    elapsed = time.monotonic() - start
    controls = db.query("SELECT id FROM control WHERE status='joined'")
    latencies = [(handled[row[0]] - submitted[row[0]]) / 1e6 for row in controls]
    totals = db.query("""SELECT task,kind,count(*) AS n,count(DISTINCT json_extract(data_json,'$.tick')) AS unique_n
                         FROM event WHERE kind LIKE 'mock.%' GROUP BY task,kind""")
    expected = {(j[0], k): seconds * frequency for j in jobs
                for k, frequency in (("mock.heartbeat", 1), ("mock.tool", 10))}
    actual = {(r["task"], r["kind"]): r["unique_n"] for r in totals}
    missing = sum(max(0, n - actual.get(key, 0)) for key, n in expected.items())
    omitted = sum(expected.values()) - sum(emitted.values())
    duplicates = sum(r["n"] - r["unique_n"] for r in totals)
    extra_attempts = db.query_one("SELECT count(*) - count(DISTINCT task) FROM attempt")[0]
    lost = 0
    with db.tx() as conn:
        for (task, attempt, key, fence), error in zip(jobs, results):
            lease = conn.execute("SELECT 1 FROM lease WHERE resource=? AND holder=? AND fence=? "
                                 "AND expires>? AND indeterminate=0", (key, attempt, fence, now_ms())).fetchone()
            if error is None or not lease or release_leases(
                db, attempt, resource=key, fence=fence, conn=conn
            ) != 1:
                lost += 1
                continue  # Never finalize a task after losing its lease.
            state = "failed" if error else "done"
            conn.execute("UPDATE attempt SET ended=?,phase=? WHERE id=?", (now_ms(), state, attempt))
            conn.execute("UPDATE task SET state=? WHERE id=?", (state, task))
            db.append_event("attempt.end", {"attempt": attempt, "state": state}, task_id=task, conn=conn)
    finished = db.query_one(
        """SELECT count(*) FROM attempt a JOIN task t ON a.task=t.id
           WHERE a.ended IS NOT NULL AND a.phase=t.state AND t.state IN ('done','failed')"""
    )[0]
    remaining = db.query_one("SELECT count(*) FROM lease")[0]
    busy = sum(t >= start + args.warmup for t in retries)
    complete = (not any((missing, duplicates, extra_attempts, lost, lock_errors)) and results == faults
                and not remaining and finished == len(worker_ids) == args.workers
                and sent == len(submitted) == len(controls) == args.seconds
                and len(visibility) == args.workers * args.seconds)
    return {"integrity_ok": complete,
            "environment": meta, "settings": vars(args), "synchronous": "FULL", "peak_workers": len(worker_ids),
            "elapsed_s": round(elapsed, 3), "startup_queue_selects": selects,
            "startup_admission_ms": percentiles(admission), "write_tx_ms": percentiles(transactions),
            "transactions": len(transactions), "surfaced_busy_retries": busy,
            "surfaced_busy_pct": round(100 * busy / max(1, len(transactions) + busy), 4),
            "unhandled_lock_errors": len(lock_errors), "lock_errors_by_operation": dict(Counter(lock_errors)),
            "heartbeat_ms": percentiles(visibility), "heartbeats": len(visibility),
            "schedule_lag_ms": percentiles(drift), "control_ms": percentiles(latencies), "controls": len(controls),
            "control_requests": sent, "controls_queued": len(submitted),
            "terminal_attempts": finished, "remaining_leases": remaining,
            "incremental_peak": {k: round(peak[k] - baseline[k], 2) for k in peak},
            "wal_peak_bytes": wal_peak, "injected_failures": results.count(True),
            "refused_renewals": results.count(None),
            "scheduled": sum(expected.values()), "missed_schedule": omitted, "lost_events": missing - omitted,
            "duplicate_events": duplicates, "duplicate_admissions": extra_attempts, "lost_leases": lost}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--seconds", type=int, default=60)
    parser.add_argument("--warmup", type=int, default=0)
    parser.add_argument("--journal", choices=["DELETE", "WAL"], default="DELETE")
    parser.add_argument("--mode", choices=["per-worker", "batch"], default="per-worker")
    parser.add_argument("--batch-ms", type=int, default=10)
    parser.add_argument("--latency-ms", type=int, default=0)
    parser.add_argument("--error-rate", type=float, default=0)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--emit-only", action="store_true")
    parser.add_argument("--burst-mib", type=int, default=0)
    args = parser.parse_args()
    if (min(args.workers, args.seconds, args.batch_ms) <= 0 or min(args.warmup, args.latency_ms, args.burst_mib) < 0
            or not 0 <= args.error_rate <= 1 or (args.burst_mib and not args.emit_only)):
        parser.error("invalid workload; bursts require --emit-only")
    if args.emit_only:
        for _ in range(args.burst_mib * 16):
            for stream in (sys.stdout.buffer, sys.stderr.buffer):
                stream.write(b"x" * 65535 + b"\n")
        failure = random.Random(args.seed).random() < args.error_rate
        for line in emit(1, args.seconds, time.monotonic(), args.latency_ms / 1000, failure):
            print(line, flush=True)
        return int(failure)
    if args.journal == "WAL" and not wal_reset_safe():
        parser.error("the installed SQLite does not meet the repository WAL gate")
    with tempfile.TemporaryDirectory(prefix="summon-bench-") as td, contextlib.ExitStack() as stack:
        result = benchmark(Path(td) / "bench.db", args, stack)
    print(json.dumps(result, indent=2))
    return int(not result["integrity_ok"])


if __name__ == "__main__":
    sys.exit(main())
