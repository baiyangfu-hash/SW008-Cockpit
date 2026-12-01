"""Filesystem fault boundaries of the Python release operations on a synthetic control root."""

import hashlib
import json
import sys
from pathlib import Path
from subprocess import check_output

import pytest

from auto_pm.application.core import release_ops as ops

NEW, OLD, OLDER = "1.3.4-ccccccc", "1.3.3-bbbbbbb", "1.3.2-aaaaaaa"
COMMIT = "c" * 40


def hashes(folder):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in folder.iterdir() if p.is_file()}


@pytest.fixture
def installation(tmp_path, monkeypatch):
    root = tmp_path / "临时 安装"
    base = ops.container_of(root)
    entries = {}
    for name, char in ((NEW, "c"), (OLD, "b"), (OLDER, "a")):
        folder = base / "releases" / name
        folder.mkdir(parents=True)
        payload = folder / "app.txt"
        payload.write_text(name, encoding="utf-8")
        entries[name] = {"source_commit": char * 40, "files": {payload.name: hashes(folder)[payload.name]}}
    (base / ops.MANIFEST).write_text(json.dumps({"releases": entries}), encoding="utf-8")
    for slot, name in ((ops.ACTIVE, OLD), (ops.PREVIOUS, OLDER)):
        (base / slot).write_bytes((json.dumps({"release_id": name, "release_path": name}) + "\r\n").encode())
    # Run selection in a separate process so the expected version cannot come from the test's cached state.
    def identity(control):
        read = ("import json,pathlib,sys; p=pathlib.Path(sys.argv[1]); "
                "r=json.loads((p/'active_release.json').read_bytes())['release_path']; "
                "print((p/'releases'/r/'app.txt').read_text())")
        release = check_output([sys.executable, "-I", "-B", "-c", read, str(ops.container_of(control))], text=True).strip()
        return {"configured_release_id": release, "effective_release_id": release}

    def verify(control, name):
        assert control == root
        folder = base / "releases" / name
        if hashes(folder) != entries[name]["files"]:
            raise ops.ReleaseOpsError(f"坏的合成树 {name}")
        return name

    monkeypatch.setattr(ops, "verify", verify)
    return root, root / ".auto-pm" / "reports" / ("release-deploy-" + NEW) / "pointer_backup_1", identity


def stop_one_replacement(monkeypatch, fault):
    replace = ops.os.replace

    def interrupted(src, dest):
        if Path(dest) == fault:
            raise OSError("synthetic sharing violation")
        replace(src, dest)

    monkeypatch.setattr(ops.os, "replace", interrupted)


def test_physical_switch_and_rollback_resume_from_original_bytes(installation, monkeypatch):
    root, backup, identity = installation
    base = ops.container_of(root)
    original = ops.pointer_fingerprints(root)
    initial_manifest = (base / ops.MANIFEST).read_bytes()
    (base / "database.fixture").write_bytes(b"synthetic unrelated data")
    assert ops.switch_phase(root, NEW, OLD, backup, original_pointers=original, commit=COMMIT) == "before_switch"

    with monkeypatch.context() as fault:
        stop_one_replacement(fault, base / ops.ACTIVE)
        with pytest.raises(ops.ReleaseOpsError, match="sharing violation"):
            ops.switch(root, NEW, OLD, backup, identity, original_pointers=original, commit=COMMIT)
    assert ops.switch_phase(root, NEW, OLD, backup, original_pointers=original, commit=COMMIT) == "partial_switch"
    assert identity(root)["effective_release_id"] == OLD
    saved = hashes(backup)
    assert (base / ops.PREVIOUS).read_bytes() != (backup / ops.PREVIOUS).read_bytes()
    assert not list(base.glob(".*.json.*"))
    switched = ops.switch(root, NEW, OLD, backup, identity, original_pointers=original, commit=COMMIT)
    assert switched["identity"]["effective_release_id"] == NEW
    activated = ops.pointer_fingerprints(root)
    assert ops.switch(root, NEW, OLD, backup, identity)["identity"]["effective_release_id"] == NEW
    assert ops.pointer_fingerprints(root) == activated and hashes(backup) == saved

    with monkeypatch.context() as fault:
        stop_one_replacement(fault, base / ops.ACTIVE)
        with pytest.raises(ops.ReleaseOpsError, match="sharing violation"):
            ops.rollback(root, backup, identity)
    assert (base / ops.PREVIOUS).read_bytes() == (backup / ops.PREVIOUS).read_bytes()
    assert identity(root)["effective_release_id"] == NEW
    with pytest.raises(ops.ReleaseOpsError, match="回退"):
        ops.switch_phase(root, NEW, OLD, backup, original_pointers=original)
    for _ in range(2):
        assert ops.rollback(root, backup, identity)["identity"]["effective_release_id"] == OLD
        assert ops.pointer_fingerprints(root) == original and hashes(backup) == saved
    assert (base / ops.MANIFEST).read_bytes() == initial_manifest
    assert (base / "database.fixture").read_bytes() == b"synthetic unrelated data"


def test_backup_and_pointers_must_belong_to_candidate(installation):
    root, backup, identity = installation
    base = ops.container_of(root)
    original = ops.pointer_fingerprints(root)
    (base / ops.PREVIOUS).write_bytes((base / ops.PREVIOUS).read_bytes() + b" ")
    with pytest.raises(ops.ReleaseOpsError, match="原|最初"):
        ops.switch(root, NEW, OLD, backup, identity, original_pointers=original, commit=COMMIT)
    assert not backup.exists()
    (base / ops.PREVIOUS).write_bytes((base / ops.PREVIOUS).read_bytes()[:-1])
    ops.switch(root, NEW, OLD, backup, identity)
    saved = hashes(backup)
    with pytest.raises(ops.ReleaseOpsError, match="候选"):
        ops.switch(root, OLDER, OLD, backup, identity)
    with pytest.raises(ops.ReleaseOpsError, match="提交"):
        ops.switch_phase(root, NEW, OLD, backup, commit="f" * 40)

    # A manually modified pointer retaining the same release id is not a recognized partial switch.
    (base / ops.PREVIOUS).write_bytes((base / ops.PREVIOUS).read_bytes() + b" ")
    drifted = ops.pointer_fingerprints(root)
    with pytest.raises(ops.ReleaseOpsError, match="拒绝覆盖"):
        ops.rollback(root, backup, identity)
    assert ops.pointer_fingerprints(root) == drifted and hashes(backup) == saved


def test_damaged_backup_or_rollback_tree_refused_before_any_pointer_write(installation):
    root, backup, identity = installation
    base = ops.container_of(root)
    ops.switch(root, NEW, OLD, backup, identity)
    activated = ops.pointer_fingerprints(root)
    payload = base / "releases" / OLDER / "app.txt"
    payload.write_text("damaged", encoding="utf-8")
    with pytest.raises(ops.ReleaseOpsError, match=OLDER):
        ops.rollback(root, backup, identity)
    assert ops.pointer_fingerprints(root) == activated
    payload.write_text(OLDER, encoding="utf-8")
    (backup / ops.MANIFEST).write_bytes(b"{}")
    with pytest.raises(ops.ReleaseOpsError, match="备份"):
        ops.rollback(root, backup, identity)
    assert ops.pointer_fingerprints(root) == activated


def test_incomplete_backup_is_never_published(installation, monkeypatch):
    root, backup, identity = installation
    original = ops.pointer_fingerprints(root)
    copy = ops.shutil.copyfile
    def interrupt(source, target):
        if Path(source).name == ops.MANIFEST:
            raise OSError("synthetic backup interruption")
        return copy(source, target)

    with monkeypatch.context() as fault:
        fault.setattr(ops.shutil, "copyfile", interrupt)
        with pytest.raises(OSError, match="backup interruption"):
            ops.switch(root, NEW, OLD, backup, identity)
    assert not backup.exists() and not list(backup.parent.iterdir())
    assert ops.pointer_fingerprints(root) == original

    # A pre-existing incomplete backup belongs to the operator and must never be reset.
    backup.mkdir()
    (backup / "note.txt").write_bytes(b"synthetic")
    with pytest.raises(ops.ReleaseOpsError, match="SHA256SUMS"):
        ops.switch(root, NEW, OLD, backup, identity)
    assert (backup / "note.txt").read_bytes() == b"synthetic"
    assert ops.pointer_fingerprints(root) == original


def test_compatibility_with_three_file_backup_and_wrong_original_fingerprints(installation):
    root, backup, identity = installation
    original = ops.pointer_fingerprints(root)
    ops.switch(root, NEW, OLD, backup, identity)
    activated = ops.pointer_fingerprints(root)
    with pytest.raises(ops.ReleaseOpsError, match="原发布记录"):
        ops.rollback(root, backup, identity, original_pointers=activated)
    assert ops.pointer_fingerprints(root) == activated

    (backup / ops.INTENT).unlink()  # Model the older deployment format: the three originals and SHA256SUMS.
    assert ops.switch_phase(root, NEW, OLD, backup, commit=COMMIT) == "switched"
    assert ops.rollback(root, backup, identity)["identity"]["effective_release_id"] == OLD
    assert ops.pointer_fingerprints(root) == original


def test_changed_manifest_or_intent_cannot_resume_switch(installation):
    root, backup, identity = installation
    ops.switch(root, NEW, OLD, backup, identity)
    base = ops.container_of(root)
    activated = ops.pointer_fingerprints(root)
    saved_manifest = (base / ops.MANIFEST).read_bytes()
    changed = json.loads(saved_manifest)
    changed["releases"][NEW]["files"] = {"unrelated": "data"}
    (base / ops.MANIFEST).write_text(json.dumps(changed), encoding="utf-8")
    with pytest.raises(ops.ReleaseOpsError, match="清单条目"):
        ops.switch(root, NEW, OLD, backup, identity)
    (base / ops.MANIFEST).write_bytes(saved_manifest)
    intent = json.loads((backup / ops.INTENT).read_bytes())
    intent["candidate"] = OLDER
    (backup / ops.INTENT).write_text(json.dumps(intent), encoding="utf-8")
    with pytest.raises(ops.ReleaseOpsError, match="切换意图"):
        ops.rollback(root, backup, identity)
    assert ops.pointer_fingerprints(root) == activated


def test_legacy_backup_cannot_undo_another_candidate(installation):
    root, backup, identity = installation
    ops.switch(root, NEW, OLD, backup, identity)
    (backup / ops.INTENT).unlink()
    base = ops.container_of(root)
    # Another installed release, also present in the old manifest, is not the backed-up attempt.
    (base / ops.ACTIVE).write_text(json.dumps({"release_id": OLDER}), encoding="utf-8")
    unrelated = ops.pointer_fingerprints(root)
    with pytest.raises(ops.ReleaseOpsError, match="旧备份所属"):
        ops.rollback(root, backup, identity)
    assert ops.pointer_fingerprints(root) == unrelated
