"""Tests for locked_json(): read, change and save a JSON data file while it is
locked, so that two writers at the same moment wait for each other.

The interesting case is two at the same time: two threads each read the file,
each add a record, and each save. Without the lock the second save overwrites
the first one's change (a "lost update"). With the lock both changes are kept:
the second writer reads what the first one just saved, and adds to that.

We use threads because on the school machine Gunicorn runs this app with
several workers and threads. Python threads are exactly the case that breaks a
read-change-save without a lock: while one thread waits for the disk, the other
thread can run, so it can read after the first one's read but before the first
one's save. (Python's GIL, the rule that only one thread runs Python code at a
time, doesn't prevent this.)
"""

import threading

import webinterface


def test_locked_json_basic_roundtrip(tmp_path):
    """Reading, changing and saving through locked_json gives back what was saved.
    """
    p = str(tmp_path / "state.json")

    with webinterface.locked_json(p, {"items": []}) as (data, save):
        data["items"].append("a")
        save(data)

    # Re-read to confirm it was persisted.
    with webinterface.locked_json(p, {"items": []}) as (data, save):
        assert data == {"items": ["a"]}


def test_locked_json_skip_save_does_not_persist(tmp_path):
    p = str(tmp_path / "state.json")

    # First writer commits a baseline.
    with webinterface.locked_json(p, {"items": []}) as (data, save):
        data["items"].append("a")
        save(data)

    # Second writer mutates but doesn't call save() — file should be
    # unchanged. This mirrors a route that flashes a validation error
    # and returns without saving.
    with webinterface.locked_json(p, {"items": []}) as (data, save):
        data["items"].append("DROPME")
        # no save(data)

    with webinterface.locked_json(p, {"items": []}) as (data, save):
        assert data == {"items": ["a"]}


def test_locked_json_serializes_concurrent_writers(tmp_path):
    """Two threads that each add one item: without a lock, one item would be lost;
    with the lock, both are kept.
    """
    p = str(tmp_path / "state.json")

    # Seed the file with an empty list.
    with webinterface.locked_json(p, {"items": []}) as (data, save):
        save(data)

    n_threads = 20
    barrier = threading.Barrier(n_threads)

    def worker(i):
        """Add one number to the list in the file, while holding the lock."""
        # All threads wait at the barrier (a meeting point) until everyone is
        # there, so they reach the lock at about the same moment. That is the
        # hardest case for the lock.
        barrier.wait()
        with webinterface.locked_json(p, {"items": []}) as (data, save):
            data["items"].append(i)
            save(data)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    with webinterface.locked_json(p, {"items": []}) as (data, save):
        # Order isn't guaranteed (which thread got the lock first?),
        # but every value 0..n-1 must appear exactly once. If the lock
        # didn't work, len would be < n_threads.
        assert sorted(data["items"]) == list(range(n_threads))


def test_locked_json_lock_released_on_exception(tmp_path):
    """If the with-body raises, the lock must still be released so
    that subsequent writers can proceed. Without `finally:` releasing
    it, this test would hang."""
    p = str(tmp_path / "state.json")

    try:
        with webinterface.locked_json(p, {"items": []}) as (data, save):
            raise RuntimeError("boom")
    except RuntimeError:
        pass

    # If the lock leaked, this acquire would deadlock. pytest's
    # default timeout would catch it, but we'll just trust that
    # this returning at all means the lock was released.
    with webinterface.locked_json(p, {"items": []}) as (data, save):
        data["items"].append("ok")
        save(data)

    with webinterface.locked_json(p, {"items": []}) as (data, save):
        assert data == {"items": ["ok"]}
