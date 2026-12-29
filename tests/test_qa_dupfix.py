"""CEO-1228-DUPFIX: the QA scan must answer a seller Q: exactly once even when
both gunicorn workers wake in the same slot (the duplicate-answer race).

Root cause fixed: job_runner.run_lock was a check-then-write (TOCTOU) - two
workers both saw no lock, both wrote it, both ran qa_scan, and a Q: got two A:
notes. The fix makes acquisition atomic via os.open(O_CREAT|O_EXCL): the OS
guarantees exactly one creator. That guarantee holds across gunicorn's separate
worker PROCESSES exactly as it does across the threads used here (O_EXCL is a
filesystem-level lock); threads give a deterministic, fast test of the same
mechanism.

Conditions exercised:
  1. Exactly one answer on overlap/retry  -> test_concurrent_same_slot_runs_once
  2. Crashed worker must not block forever -> test_stale_lock_is_reclaimed
     A live lock must never be stolen       -> test_live_lock_is_not_stolen
     (the per-record "failed post leaves Q: eligible" half of condition 2 lives
      in qa_processor: the [ai-qa re:<id>] marker is inside the posted note, so a
      failed add_note writes no marker and the Q: stays pending - unchanged here.)
"""
import importlib
import os
import threading
import time


def _fresh_runner(tmp_path, monkeypatch):
    """Import job_runner with RUN_STATE_DIR pointed at a clean temp dir."""
    monkeypatch.setenv("RUN_STATE_DIR", str(tmp_path))
    monkeypatch.syspath_prepend(
        os.path.join(os.path.dirname(__file__), "..", "ops_server"))
    import job_runner
    importlib.reload(job_runner)
    return job_runner


def test_concurrent_same_slot_runs_once(tmp_path, monkeypatch):
    jr = _fresh_runner(tmp_path, monkeypatch)

    N = 12
    barrier = threading.Barrier(N)
    runs = []          # one entry per time the job BODY actually executed
    runs_lock = threading.Lock()
    results = [None] * N

    def body(run_id, dry_run):
        # Record that the body ran, then hold the lock briefly so the window in
        # which a second worker could (wrongly) also enter is wide open.
        with runs_lock:
            runs.append(run_id)
        time.sleep(0.05)
        return {"ok": True}

    def worker(i):
        barrier.wait()  # release all threads into the lock at once
        results[i] = jr.run_job("qa_scan", body, slot="2026-12-29T18:00")

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(N)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Exactly one worker ran the body; the rest were skipped (locked or slot_done).
    assert len(runs) == 1, f"body ran {len(runs)} times, expected exactly 1"
    ran = [r for r in results if r and "result" in r]
    skipped = [r for r in results if r and r.get("skipped")]
    assert len(ran) == 1, f"{len(ran)} workers reported a run, expected 1"
    assert len(skipped) == N - 1, f"{len(skipped)} skipped, expected {N - 1}"
    for r in skipped:
        assert r["skipped"] in ("locked", "slot_done")


def test_second_wake_same_slot_is_skipped(tmp_path, monkeypatch):
    """After one worker completes a slot, a later wake in the same slot must not
    run again (slot marker), so a retry cannot double-answer."""
    jr = _fresh_runner(tmp_path, monkeypatch)
    calls = []

    def body(run_id, dry_run):
        calls.append(run_id)
        return {"ok": True}

    first = jr.run_job("qa_scan", body, slot="2026-12-29T18:15")
    second = jr.run_job("qa_scan", body, slot="2026-12-29T18:15")

    assert "result" in first
    assert second.get("skipped") == "slot_done"
    assert len(calls) == 1


def test_live_lock_is_not_stolen(tmp_path, monkeypatch):
    """A fresh lock held by another (live) worker must raise LockBusy -> the
    job is skipped, not run concurrently."""
    jr = _fresh_runner(tmp_path, monkeypatch)
    lock = jr.RUN_STATE_DIR / "qa_scan.lock"
    lock.write_text("99999 live")  # pretend another worker holds it, just now

    ran = []
    out = jr.run_job("qa_scan", lambda run_id, dry_run: ran.append(1),
                     slot=None, stale_seconds=900)
    assert out.get("skipped") == "locked"
    assert ran == []


def test_stale_lock_is_reclaimed(tmp_path, monkeypatch):
    """A lock older than stale_seconds (a crashed worker) is reclaimed so the
    next slot is not blocked forever."""
    jr = _fresh_runner(tmp_path, monkeypatch)
    lock = jr.RUN_STATE_DIR / "qa_scan.lock"
    lock.write_text("12345 dead")
    old = time.time() - 4000  # well past the 900s window
    os.utime(lock, (old, old))

    ran = []
    out = jr.run_job("qa_scan", lambda run_id, dry_run: ran.append(1),
                     slot=None, stale_seconds=900)
    assert "result" in out, out
    assert ran == [1]


def test_atomic_lock_contended_create(tmp_path, monkeypatch):
    """Directly hammer run_lock from many threads: exactly one holds it at a
    time, and contenders raise LockBusy rather than both entering."""
    jr = _fresh_runner(tmp_path, monkeypatch)
    N = 16
    barrier = threading.Barrier(N)
    entered = []
    busy = []
    ent_lock = threading.Lock()

    def worker():
        barrier.wait()
        try:
            with jr.run_lock("qa_scan", stale_seconds=900):
                with ent_lock:
                    entered.append(1)
                time.sleep(0.03)
        except jr.LockBusy:
            busy.append(1)

    threads = [threading.Thread(target=worker) for _ in range(N)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(entered) == 1, f"{len(entered)} threads entered the lock, expected 1"
    assert len(busy) == N - 1
    # Lock file cleaned up after release.
    assert not (jr.RUN_STATE_DIR / "qa_scan.lock").exists()
