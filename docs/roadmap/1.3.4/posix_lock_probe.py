"""R1.3 / L03 feasibility experiment on disposable SQLite files (Linux)."""
import errno
import fcntl
import json
import multiprocessing
import os
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory


def hold_connection(path, mode, active, pipe):
    with sqlite3.connect(path) as db:
        journal, = db.execute(f"PRAGMA journal_mode={mode}").fetchone()
        assert journal == mode.lower()
        db.execute("CREATE TABLE items (n INTEGER)")
        db.execute("INSERT INTO items VALUES (1)")
        db.commit()
        if active:
            db.execute("BEGIN IMMEDIATE")
        assert db.execute("SELECT n FROM items").fetchone() == (1,)
        pipe.send("ready")
        if not pipe.poll(20) or pipe.recv() != "release":
            raise RuntimeError("parent did not finish")
        db.rollback()
        assert db.execute("SELECT n FROM items").fetchone() == (1,)


def available(path, operation):
    with path.open("r+b") as file:
        try:
            operation(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            if error.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            return False
        return True  # Closing the descriptor releases the probe's lock.


def probe(path, mode, active):
    ctx = multiprocessing.get_context("spawn")
    parent, child = ctx.Pipe()
    process = ctx.Process(target=hold_connection, args=(path, mode, active, child))
    process.start()
    child.close()
    try:
        if not parent.poll(20) or parent.recv() != "ready":
            raise RuntimeError("fixture failed to establish its connection")
        row = {"journal": mode, "active_writer": active,
               "flock_available": available(path, fcntl.flock),
               "db_full_range_available": available(path, fcntl.lockf)}
        if mode == "WAL":
            row["shm_full_range_available"] = available(Path(str(path) + "-shm"), fcntl.lockf)
        return row
    finally:
        if process.is_alive():
            parent.send("release")
        parent.close()
        process.join(25)
        if process.is_alive():
            process.terminate()
            process.join()
        if process.exitcode:
            raise RuntimeError(f"fixture exited with {process.exitcode}")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="sw008-lock-probe-") as tmp:
        rows = [probe(Path(tmp) / f"{mode}-{active}.db", mode, active)
                for mode in ("DELETE", "WAL") for active in (False, True)]
        print(json.dumps({"system": os.uname().sysname, "sqlite": sqlite3.sqlite_version,
                          "observations": rows}, indent=2))
