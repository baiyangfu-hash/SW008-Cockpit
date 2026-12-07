"""Installed B1/B2 receipts. All ledgers, projects, account profiles and backup records are synthetic."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import sysconfig
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from auto_pm.contracts.pm_facade import PlanningDraft, PmIntent
from auto_pm.infrastructure.continuity_backup import ContinuityBackupService


EXPECTED_FILES = ("", "-wal", "-shm", "-journal")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot(path):
    result = {}
    for suffix in EXPECTED_FILES:
        file = Path(str(path) + suffix)
        result[suffix or "main"] = sha(file) if file.exists() else None
    return result


def cli(*args, cwd, observer=False):
    program = Path(sysconfig.get_path("scripts")) / ("auto-pm.exe" if os.name == "nt" else "auto-pm")
    prefix = [sys.executable, "-I", "-B", __file__, "observe"] if observer else [program]
    return subprocess.run([*prefix, *map(str, args)], cwd=cwd, input="", capture_output=True,
                          encoding="utf-8", timeout=60)


def options(root, source, dest, digest):
    return ["--workspace", root, "continuity", "inspect-backup-copy", source,
            "--sha256", digest, "--output-dir", dest]


def recorded(request, payload):
    request.node.user_properties.append(("receipt", json.dumps(payload, ensure_ascii=False)))


@pytest.fixture
def sample(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_DATA_HOME", "APPDATA"):
        monkeypatch.setenv(key, str(profile))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.setenv("PYTHONUTF8", "1")
    monkeypatch.delenv("AUTO_PM_CALLER_CWD", raising=False)
    monkeypatch.delenv("AUTO_PM_CONTROL_ROOT", raising=False)

    def create(name):
        root = tmp_path / name
        root.mkdir()
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        service = ContinuityBackupService(root)
        service.initialize("2099-01-01T00:00:00+00:00", "synthetic")
        draft = PlanningDraft.from_intent(PmIntent(
            request_id=f"REQ-SYNTHETIC-{name}", subject_project_id="SW-2099-001",
            objective=f"Ledger {name}", acceptance_criteria=("Read sealed copy",)))
        service.create_planning_draft(draft)
        backup, report = service.backup()
        service.close_read_snapshot()
        source = tmp_path / ("archive " + name) / "sealed.db"
        source.parent.mkdir()
        shutil.copyfile(backup, source)
        return root, service.db_path, source, report
    return create


def test_two_same_named_seals_have_distinct_chains_and_unknown_origin(sample, tmp_path, request):
    root, live, first, a = sample("ALPHA")
    _, other_live, second, b = sample("BETA")
    assert first.name == second.name and a.head_event_hash != b.head_event_hash and a.events == b.events == 1
    originals = [live, other_live, first, second]
    before = [snapshot(f) for f in originals]
    receipts = []
    for index, (source, report) in enumerate(((first, a), (second, b))):
        # A movable adjacent claim is deliberately false and must confer no authority.
        source.with_suffix(".json").write_text('{"origin":"ALPHA","latest":true}', encoding="utf-8")
        dest = tmp_path / f"isolated {index}"
        done = cli(*options(root, source, dest, report.sha256), "--json", cwd=tmp_path)
        assert done.returncode == 0, done.stderr
        data = json.loads(done.stdout)
        copy = Path(data["path"])
        assert copy.parent == dest and not source.samefile(copy) and list(dest.iterdir()) == [copy]
        assert sha(copy) == report.sha256 == data["sha256"] and data["integrity"] == "ok" and data["ok"]
        assert data["events"] == report.events and data["head_event_hash"] == report.head_event_hash
        assert data["origin"] == data["freshness"] == "unknown"
        with source.open("rb") as reader:
            def metadata(info):
                return {k: getattr(info, k) for k in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_nlink")}
            data["source_path_stat"] = metadata(source.stat())
            data["source_handle_stat"] = metadata(os.fstat(reader.fileno()))
        receipts.append(data)
    human = cli(*options(root, second, tmp_path / "human", b.sha256), cwd=tmp_path)
    assert human.returncode == 0 and "来源未知" in human.stdout and "最新备份未知" in human.stdout
    after = [snapshot(f) for f in originals]
    assert before == after
    recorded(request, dict(before=before, after=after, verified=receipts, user_text=human.stdout))


@pytest.mark.parametrize("reason", ["active", "sidecars", "only-wal", "linked-parent", "bad-header", "broken-chain", "wrong-digest",
                                    "existing", "source-as-dir", "hardlink", "inside-project", "private-data"])
def test_refuses_without_overwriting(sample, tmp_path, reason, request):
    root, live, source, report = sample("ALPHA")
    dest = tmp_path / "isolated"
    if reason == "active":
        source = live
    elif reason == "sidecars":
        for suffix in EXPECTED_FILES[1:]:
            Path(str(source) + suffix).write_bytes(suffix.encode())
    elif reason == "only-wal":
        source.unlink()
        Path(str(source) + "-wal").write_bytes(b"synthetic unmerged log")
    elif reason == "linked-parent":
        link = tmp_path / "alias-folder"
        if os.name == "nt":
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(root)], check=True)
        else:
            link.symlink_to(root, target_is_directory=True)
        dest = link / "isolated"
    elif reason == "bad-header":
        source.write_bytes(b"synthetic corrupt header")
    elif reason == "broken-chain":
        with closing(sqlite3.connect(source)) as db:
            db.execute("UPDATE events SET event_hash=?", ("0" * 64,))
            db.commit()
    elif reason == "existing":
        dest.mkdir()
        (dest / "receipt").write_bytes(b"keep")
    elif reason == "source-as-dir":
        dest = source
    elif reason == "hardlink":
        alias = tmp_path / "alias.db"
        os.link(source, alias)
        source = alias
    elif reason == "inside-project":
        dest = root / "isolated"
    elif reason == "private-data":
        from auto_pm.infrastructure.personal_workspace import personal_data_directory
        parent = personal_data_directory()
        parent.mkdir(parents=True, exist_ok=True)
        dest = parent / "isolated"
    before = [snapshot(live), snapshot(source)]
    digest = "0" * 64 if reason == "wrong-digest" else report.sha256 if reason == "only-wal" else sha(source)
    done = cli(*options(root, source, dest, digest), cwd=tmp_path)
    assert done.returncode == 1 and done.stderr and "Traceback" not in done.stderr, done
    expected = {
        "active": "活动账本", "sidecars": "SQLite 旁文件", "only-wal": "sealed.db",
        "linked-parent": "symlink/junction", "bad-header": "文件头", "broken-chain": "链断裂",
        "wrong-digest": "SHA-256 不符", "existing": "目标已存在", "source-as-dir": "目标已存在",
        "hardlink": "拒绝链接", "inside-project": "数据区之外", "private-data": "数据区之外",
    }
    assert expected[reason] in done.stderr
    if reason == "existing":
        assert (dest / "receipt").read_bytes() == b"keep" and len(list(dest.iterdir())) == 1
    elif reason != "source-as-dir":
        assert not dest.exists()
    after = [snapshot(live), snapshot(source)]
    assert before == after
    recorded(request, dict(reason=reason, before=before, after=after, exit=done.returncode, message=done.stderr))


def test_changed_input_during_real_copy(sample, tmp_path, request):
    root, live, source, report = sample("ALPHA")
    dest = tmp_path / "isolated"
    before = [snapshot(live), snapshot(source)]
    done = cli(*options(root, source, dest, report.sha256), cwd=tmp_path, observer=True)
    after = [snapshot(live), snapshot(source)]
    assert done.returncode == 1 and "发生变化" in done.stderr, done
    assert before[0] == after[0] and before[1] != after[1] and not dest.exists()
    recorded(request, dict(before=before, after=after, exit=done.returncode, message=done.stderr,
                           writer="test subprocess appended to selected synthetic input"))


@pytest.mark.parametrize("phase", ["publish", "cleanup"])
@pytest.mark.parametrize("kind", [stat.S_IFDIR, stat.S_IFREG], ids=["directory", "staging"])
@pytest.mark.parametrize("reason", ["unknown-inode", "unknown-device", "mismatch"])
def test_unproven_output_is_preserved(sample, tmp_path, monkeypatch, request, phase, kind, reason):
    from auto_pm.infrastructure import isolated_backup as backup

    root, live, source, report = sample("OUTPUT")
    dest = tmp_path / "isolated"
    before = [snapshot(live), snapshot(source)]
    verification_reached = False
    verify_file = backup.verify_backup_file
    same_output = backup._same_output
    observed = []

    def verify(path):
        nonlocal verification_reached
        result = verify_file(path)
        verification_reached = True
        if phase == "cleanup":
            raise backup.ContinuityBackupError("synthetic verification error")
        return result

    def compare(current, created, file_kind):
        if verification_reached and file_kind == kind:
            fields = dict(st_dev=current.st_dev, st_ino=current.st_ino, st_mode=current.st_mode)
            attr = "st_dev" if reason == "unknown-device" else "st_ino"
            fields[attr] = created.st_ino + 1 if reason == "mismatch" else 0
            current = SimpleNamespace(**fields)
            if reason != "mismatch":
                # Equal placeholders on both observations must still refuse.
                created = SimpleNamespace(**fields)
            observed.append(reason)
        return same_output(current, created, file_kind)

    monkeypatch.setattr(backup, "verify_backup_file", verify)
    monkeypatch.setattr(backup, "_same_output", compare)
    with pytest.raises(backup.ContinuityBackupError, match="无法确认核验输出的身份"):
        backup.inspect_backup_copy(source, dest, report.sha256, workspace=root, control_root=root)
    assert verification_reached and observed == [reason]
    partial = dest / ".unverified.partial"
    assert list(dest.iterdir()) == [partial] and sha(partial) == report.sha256
    assert before == [snapshot(live), snapshot(source)]
    recorded(request, dict(phase=phase, kind=kind, reason=reason, partial_preserved=True, published=False))


if __name__ == "__main__":
    # Synchronise a genuine external writer with the copy operation. No production flags
    # or mocked filesystem/SQLite calls. Other cases invoke the installed console binary.
    from importlib.metadata import distribution
    args = sys.argv[2:]
    selected = args[args.index("inspect-backup-copy") + 1]

    def start_writer(event, values):
        if event == "open" and str(values[0]).endswith(".unverified.partial") and values[2] & os.O_CREAT:
            subprocess.run([sys.executable, "-I", "-c",
                            "import sys; f=open(sys.argv[1],'ab'); f.write(b'changed'); f.close()", selected],
                           check=True, timeout=10)
    sys.addaudithook(start_writer)
    entry, = [e for e in distribution("auto-pm").entry_points if e.name == "auto-pm"]
    entry.load()(args)
