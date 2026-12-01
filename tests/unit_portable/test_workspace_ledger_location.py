from pathlib import Path
from subprocess import run

import pytest

from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreBindingError
from auto_pm.infrastructure.db.connection import DatabaseManager
from auto_pm.infrastructure.workspace_data import workspace_data_root


@pytest.fixture
def user_data(tmp_path, monkeypatch):
    home = tmp_path / "用户 数据"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("XDG_DATA_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home))
    return home


def test_same_named_workspaces_get_distinct_data_without_writing_project(tmp_path, user_data):
    roots = [tmp_path / name / "同名 工程" for name in ("甲", "乙")]
    for root in roots:
        root.mkdir(parents=True)
    ledgers = [ContinuityStore(root).db_path for root in roots]
    indexes = [DatabaseManager(str(root)) for root in roots]
    assert len(set(ledgers)) == len({manager.db_path for manager in indexes}) == 2
    for root, ledger, index in zip(roots, ledgers, indexes, strict=True):
        assert ledger.is_relative_to(user_data)
        assert Path(index.db_path).is_relative_to(user_data)
        assert not ledger.parent.exists()
        index.init_schema()
        index.close()
        assert not ledger.exists()
        assert list(root.iterdir()) == []


def test_legacy_and_new_location_conflict_is_refused_on_already_open_store(tmp_path, user_data):
    root = tmp_path / "旧 工程"
    root.mkdir()
    fresh = ContinuityStore(root)
    old = root / ".auto-pm" / "continuity.db"
    old.parent.mkdir()
    old.write_bytes(b"synthetic old database")
    legacy = ContinuityStore(root)
    assert legacy.db_path == old
    with pytest.raises(ContinuityStoreBindingError, match="只读"):
        legacy.initialize("2099-01-01T00:00:00Z", "1.0")
    with pytest.raises(ContinuityStoreBindingError, match="已变更"):
        fresh.list_works("SHARED")
    fresh.db_path.parent.mkdir(parents=True)
    fresh.db_path.write_bytes(b"synthetic user database")
    with pytest.raises(ContinuityStoreBindingError, match="均有账本"):
        legacy.list_works("SHARED")
    with pytest.raises(ContinuityStoreBindingError, match="均有账本"):
        ContinuityStore(root)
    assert old.read_bytes() == b"synthetic old database"
    assert fresh.db_path.read_bytes() == b"synthetic user database"


def test_governed_root_has_one_canonical_ledger_across_user_profiles(tmp_path, user_data, monkeypatch):
    control = tmp_path / "控制根"
    run(["git", "init", "--quiet", str(control)], check=True)
    store = ContinuityStore(control)
    canonical = control / ".auto-pm" / "continuity.db"
    assert store.db_path == canonical
    store.initialize("2026-01-01T00:00:00Z", "1.0")
    assert store.runtime_target_path() == ".auto-pm/continuity.db"
    other = tmp_path / "other profile"
    monkeypatch.setattr(Path, "home", lambda: other)
    monkeypatch.setenv("XDG_DATA_HOME", str(other))
    monkeypatch.setenv("LOCALAPPDATA", str(other))
    assert ContinuityStore(control).db_path == canonical
    assert store.list_works("SHARED") == ()


def test_user_data_directory_must_be_external_to_the_workspace(tmp_path, user_data):
    with pytest.raises(ValueError, match="工程"):
        workspace_data_root(tmp_path)
