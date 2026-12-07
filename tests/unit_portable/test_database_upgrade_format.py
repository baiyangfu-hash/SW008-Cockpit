"""Exercise writer gates against existing desktop files; all projects and credentials are synthetic."""

import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path

import pytest

from auto_pm.contracts.pm_facade import PlanningDraft, PmIntent
from auto_pm.infrastructure.continuity_backup import ContinuityBackupService, verify_backup_file
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreSchemaError
from auto_pm.infrastructure.sqlite_compat import MIN_WRITER, STUDIO_FORMAT
from auto_pm.infrastructure.studio_journal import (
    StudioStateError,
    append,
    initial,
    journal,
    records,
)


def draft(key):
    return PlanningDraft.from_intent(PmIntent(
        request_id=key, subject_project_id="SW-2099-001", objective="synthetic note",
        acceptance_criteria=("saved",),
    ))


@pytest.fixture
def ledger(tmp_path):
    root = tmp_path / "workspace"
    subprocess.run(["git", "init", "--quiet", "--", str(root)], check=True)
    store = ContinuityStore(root)
    store.initialize("2026-01-01T00:00:00Z", "1.3.3")
    store.create_planning_draft(draft("REQ-DATABASE-OLD"))
    yield store
    store.close_read_snapshot()


def edit(path, sql):
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(sql)
        conn.commit()


@pytest.mark.parametrize("bad_format", [
    "UPDATE schema_meta SET schema_version='continuity-store.v99'",
    "PRAGMA user_version=3000000",
])
def test_newer_business_ledger_refuses_ordinary_draft_and_init(ledger, bad_format):
    edit(ledger.db_path, "PRAGMA journal_mode=DELETE")
    edit(ledger.db_path, bad_format)
    original = ledger.db_path.read_bytes()
    for action in (lambda: ledger.create_planning_draft(draft("REQ-WRONG-WRITER")),
                   lambda: ledger.initialize("2026-02-01T00:00:00Z", "1.3.4")):
        with pytest.raises(ContinuityStoreSchemaError):
            action()
    assert ledger.db_path.read_bytes() == original
    assert [d.draft.request_id for d in ledger.list_planning_drafts("SW-2099-001")] == ["REQ-DATABASE-OLD"]


def test_explicit_legacy_migration_backs_up_before_changing_schema(ledger):
    edit(ledger.db_path, "UPDATE schema_meta SET schema_version='continuity-store.v7'")
    ledger.initialize("2026-02-01T00:00:00Z", "1.3.4")
    backup, = (ledger.db_path.parent / "backups/before-upgrade/continuity-store.v7-1.3.3").glob("*.db")
    before = verify_backup_file(backup)
    assert before.ok and before.schema_versions == ("continuity-store.v7",)
    assert before.events and before.head_event_hash == ContinuityBackupService(ledger.workspace_root).verify_live().head_event_hash
    with closing(sqlite3.connect(ledger.db_path)) as conn:
        assert conn.execute("SELECT schema_version FROM schema_meta").fetchone() == ("continuity-store.v8",)
        assert conn.execute("PRAGMA user_version").fetchone() == (MIN_WRITER,)


def test_failed_backup_leaves_prior_schema_and_event_chain(ledger, monkeypatch):
    edit(ledger.db_path, "UPDATE schema_meta SET schema_version='continuity-store.v7'")
    before = ContinuityBackupService(ledger.workspace_root).verify_live()

    def fail(*args):
        raise OSError("synthetic full backup disk")

    monkeypatch.setattr(ContinuityBackupService, "backup_before_migration", fail)
    with pytest.raises(OSError, match="full backup disk"):
        ledger.initialize("2026-02-01T00:00:00Z", "1.3.4")
    after = ContinuityBackupService(ledger.workspace_root).verify_live()
    assert before.schema_versions == after.schema_versions == ("continuity-store.v7",)
    assert before.head_event_hash == after.head_event_hash


@pytest.mark.parametrize("mark", ["PRAGMA application_id=777", "PRAGMA user_version=4000000"])
def test_studio_legacy_reader_and_future_writer(tmp_path: Path, mark):
    slot = tmp_path / "cabinet"
    entry = {"action": "synthetic-pause", "state": {**initial(), "mode": "PAUSED"}}
    with journal(slot, write=True) as conn:
        append(conn, entry)
    db = slot / "studio-state.sqlite"
    edit(db, "PRAGMA application_id=0")
    edit(db, "PRAGMA user_version=0")
    with journal(slot, write=True) as conn:
        assert records(conn) == [entry]
        append(conn, entry)
    with closing(sqlite3.connect(db)) as c:
        assert c.execute("PRAGMA application_id").fetchone() == (STUDIO_FORMAT,)
        assert c.execute("PRAGMA user_version").fetchone() == (MIN_WRITER,)
    edit(db, mark)
    original = db.read_bytes()
    if "user_version" in mark:
        with journal(slot, create=False) as conn:
            assert records(conn) == [entry, entry]
    with pytest.raises(StudioStateError):
        with journal(slot, write=True) as conn:
            append(conn, entry)
    assert db.read_bytes() == original


def test_backup_export_allowed_for_known_format_but_restore_refused_under_higher_floor(ledger):
    from auto_pm.infrastructure.continuity_backup import ContinuityBackupError

    service = ContinuityBackupService(ledger.workspace_root)
    usable, _ = service.backup()
    edit(ledger.db_path, "PRAGMA user_version=5000000")
    newer, report = service.backup()
    assert report.ok and verify_backup_file(newer).head_event_hash == report.head_event_hash
    with pytest.raises(ContinuityBackupError, match="无法安全原地恢复"):
        service.restore(usable)
    with closing(sqlite3.connect(ledger.db_path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (5000000,)
    edit(ledger.db_path, f"PRAGMA user_version={MIN_WRITER}")
    with pytest.raises(ContinuityBackupError, match="无法安全原地恢复"):
        service.restore(newer)
    with closing(sqlite3.connect(ledger.db_path)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (MIN_WRITER,)


def test_wal_conversion_times_out_then_rechecks_new_writer_floor(ledger, monkeypatch):
    from auto_pm.infrastructure import continuity_store

    edit(ledger.db_path, "PRAGMA journal_mode=DELETE")
    monkeypatch.setattr(continuity_store, "_WRITE_LOCK_TIMEOUT_SECONDS", 0.15)
    with closing(sqlite3.connect(ledger.db_path)) as competing:
        competing.execute("BEGIN IMMEDIATE")
        competing.execute("PRAGMA user_version=5000000")
        with pytest.raises(continuity_store.ContinuityStoreError, match="等待账本启用 WAL 超时"):
            ledger.create_planning_draft(draft("REQ-LOCKED-WRITER"))
        competing.commit()

    original = ledger.db_path.read_bytes()
    with pytest.raises(ContinuityStoreSchemaError, match="较新"):
        ledger.create_planning_draft(draft("REQ-LOCKED-WRITER"))
    assert ledger.db_path.read_bytes() == original


def test_existing_wal_allows_a_writer_while_original_reader_holds_its_snapshot(ledger, monkeypatch):
    from auto_pm.infrastructure import continuity_store

    monkeypatch.setattr(continuity_store, "_WRITE_LOCK_TIMEOUT_SECONDS", 0.2)
    with closing(sqlite3.connect(ledger.db_path)) as reader:
        assert reader.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        reader.execute("BEGIN")
        count = reader.execute("SELECT count(*) FROM events").fetchone()[0]
        ledger.create_planning_draft(draft("REQ-DURING-READ"))
        assert reader.execute("SELECT count(*) FROM events").fetchone()[0] == count
    assert {row.draft.request_id for row in ledger.list_planning_drafts("SW-2099-001")} == {
        "REQ-DATABASE-OLD", "REQ-DURING-READ",
    }
