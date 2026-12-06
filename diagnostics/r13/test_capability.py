"""P1–P3, disposable local files only. No product import or live-file replacement."""
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import platform
import sqlite3
import subprocess
import sys
from contextlib import ExitStack, closing

import pytest

SUFFIXES = ("", "-wal", "-shm", "-journal")
MARKER = "only-in-synthetic-wal"
WINDOWS = os.name == "nt"


def windows_open(path, *, sharing, writable=False):
    import msvcrt
    from ctypes import wintypes as wt
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE]
    create.restype = wt.HANDLE
    access = 0xC0000000 if writable else 0x80000000
    handle = create(str(path), access, sharing, None, 3, 0x80, None)  # OPEN_EXISTING
    if handle == wt.HANDLE(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fd = msvcrt.open_osfhandle(handle, (os.O_RDWR if writable else os.O_RDONLY) | os.O_BINARY)
    except BaseException:
        kernel.CloseHandle(wt.HANDLE(handle))
        raise
    return os.fdopen(fd, "r+b" if writable else "rb")



def guard(path):
    if WINDOWS:
        return windows_open(path, sharing=0)

    import fcntl
    stream = path.open("r+b")
    try:
        fcntl.lockf(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        stream.close()
        raise
    return stream


def denied(error):
    if WINDOWS:
        return getattr(error, "winerror", None) == 32
    return error.errno in (errno.EACCES, errno.EAGAIN)


def info(blob):
    return {"size": len(blob), "sha256": hashlib.sha256(blob).hexdigest()}


def manifest(path, *, allow_busy=False):
    result = {}
    for suffix in SUFFIXES:
        p = Path(str(path) + suffix)
        try:
            result[p.name] = info(p.read_bytes())
        except FileNotFoundError:
            result[p.name] = None
        except PermissionError as error:
            if not allow_busy or not WINDOWS:
                raise
            result[p.name] = {"digest_unavailable_while_held": True, "size": p.stat().st_size,
                              "os_error": getattr(error, "winerror", None) or error.errno}
    return result


def environment(root):
    if WINDOWS:
        filesystem = subprocess.check_output(
            ["powershell", "-NoProfile", "-Command", f"(Get-Volume -DriveLetter {root.drive[0]}).FileSystem"],
            text=True, timeout=20,
        ).strip()
        assert filesystem == "NTFS"
    else:
        filesystem = subprocess.check_output(
            ["findmnt", "-n", "-o", "FSTYPE", "-T", str(root)], text=True, timeout=10,
        ).strip()
        assert filesystem and filesystem not in {"nfs", "nfs4", "cifs"}
    return dict(os=platform.platform(), filesystem=filesystem, sqlite=sqlite3.sqlite_version,
                python=sys.version.split()[0], commit=os.getenv("GITHUB_SHA"),
                mechanism="CreateFileW, share mode zero" if WINDOWS else "whole-file POSIX record lock")


def receipt(tmp, case, row):
    folder = Path(os.environ["CAPABILITY_OUTPUT"])
    folder.mkdir(parents=True, exist_ok=True)
    (folder / (case + ".json")).write_text(
        json.dumps(dict(case=case, **environment(tmp), **row), indent=2), encoding="utf-8")


def holder(path, mode, active):
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode=" + mode).fetchone()[0] == mode.lower()
        db.execute("CREATE TABLE sample(value)")
        db.execute("INSERT INTO sample VALUES ('initial')")
        db.commit()
        if active:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE sample SET value='pending'")
        print("holding", flush=True)
        assert input() == "check"
        print(db.execute("SELECT value FROM sample").fetchone()[0], flush=True)
        db.rollback()


@pytest.mark.parametrize("mode", ["DELETE", "WAL"])
@pytest.mark.parametrize("active", [False, True], ids=["idle", "writer"])
def test_existing(tmp_path, mode, active):
    path = tmp_path / "sample.db"
    # Spawn a plain Python subprocess so the module can be run outside any source checkout.
    proc = subprocess.Popen([sys.executable, __file__, "hold", str(path), mode, str(int(active))],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout.readline().strip() == "holding"
        before = manifest(path, allow_busy=True)
        try:
            with guard(path):
                acquired = True
        except OSError as error:
            if not denied(error):
                raise
            acquired = False
        after = manifest(path, allow_busy=True)
        value, _ = proc.communicate("check\n", timeout=25)
        assert proc.returncode == 0 and value.strip() == ("pending" if active else "initial")
        assert before == after
        if WINDOWS:
            assert not acquired
        receipt(tmp_path, f"P1-{mode}-{active}", dict(guard_acquired=acquired,
                holder_remained_usable=True, before=before, after=after,
                outcome="cannot_prove_exclusion" if acquired else "refused_held_file"))
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


def snapshot_files(tmp, case):
    path = tmp / "sample.db"
    if case == "bad":
        path.write_bytes(b"not a SQLite header" + bytes(512))
        Path(str(path) + "-wal").touch()
    else:
        # Build a cold WAL fixture from controlled seed bytes; no product database is opened.
        seed = tmp / "generator.db"
        subprocess.run([sys.executable, __file__, "wal-seed", str(seed)], check=True, timeout=30)
        for suffix in ("", "-shm", "-wal"):
            Path(str(path) + suffix).write_bytes(Path(str(seed) + suffix).read_bytes())
        assert MARKER.encode() in Path(str(path) + "-wal").read_bytes()
        assert MARKER.encode() not in path.read_bytes()
    return path


@pytest.mark.parametrize("case", ["wal", "bad"])
def test_new_open_and_preservation(tmp_path, case):
    path = snapshot_files(tmp_path, case)
    before = manifest(path)
    archive = Path(os.environ["CAPABILITY_OUTPUT"]) / ("raw-" + case)
    probes = {}
    with ExitStack() as stack:
        streams = {}
        for name, record in before.items():
            if record is not None:
                streams[name] = stack.enter_context(guard(tmp_path / name))
        # Child only opens files that already exist. No truncation, creation, SQLite recovery or writes.
        output = subprocess.check_output([sys.executable, __file__, "probe", *[str(tmp_path/n) for n in streams]],
                                         text=True, timeout=30)
        probes = json.loads(output)
        all_blocked = all(not allowed for item in probes.values() for allowed in item.values())
        assert set(probes) == set(streams)
        if WINDOWS:
            assert all_blocked
        else:
            assert not all_blocked
        if all_blocked:
            archive.mkdir(parents=True)
            for name, stream in streams.items():
                with (archive/name).open("xb") as target:
                    target.write(stream.read())
                    target.flush()
                    os.fsync(target.fileno())
            assert manifest(archive / path.name) == before
    after = manifest(path)
    assert before == after
    receipt(tmp_path, "P2-P3-" + case, dict(before=before, after=after, opens=probes,
            archive="readback_exact" if all_blocked else "not_attempted_open_not_exclusive",
            namespace_and_switch="not_tested", outcome="existing_members_excluded" if all_blocked
            else "cannot_prove_exclusion"))


if __name__ == "__main__":
    if sys.argv[1] == "wal-seed":
        # A completed seed transaction with its WAL left on disk. No live recovery operation.
        db = sqlite3.connect(sys.argv[2])
        assert db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        db.execute("PRAGMA wal_autocheckpoint=0")
        db.execute("CREATE TABLE sample(value)")
        db.execute("INSERT INTO sample VALUES (?)", (MARKER,))
        db.commit()
        os._exit(0)
    elif sys.argv[1] == "probe":
        result = {}
        for raw in sys.argv[2:]:
            p = Path(raw)
            result[p.name] = {}
            for mode in ("rb", "r+b"):
                try:
                    stream = windows_open(p, sharing=7, writable=mode == "r+b") if WINDOWS else p.open(mode)
                    with stream:
                        stream.read(1)
                        allowed = True
                except OSError as error:
                    if not denied(error):
                        raise
                    allowed = False
                result[p.name][mode] = allowed
        print(json.dumps(result))
    else:
        holder(Path(sys.argv[2]), sys.argv[3], bool(int(sys.argv[4])))
