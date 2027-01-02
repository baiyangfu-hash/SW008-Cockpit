"""Credential readiness on disposable Git roots. No PIN or issuance."""
from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner
from test_agent_onboard import _git, _snapshot_tree

from auto_pm.application.core import studio_state_service
from auto_pm.application.core.desk_access import DeskAccessError, DeskCredentialStore
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui.cli.__main__ import cli


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(tmp_path / "profile"))
    root = tmp_path / "project"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    return root


def initialize(root: Path) -> None:
    ContinuityStore(root).initialize("2026-01-01T00:00:00Z", "fixture")


@pytest.mark.parametrize("personal", [True, False])
@pytest.mark.parametrize("state", ["missing", "empty", "incomplete", "future", "partial", "ready", "existing"])
def test_ledger_readiness(project: Path, personal: bool, state: str) -> None:
    if personal:
        register_personal_workspace(project)
    store = DeskCredentialStore(project)
    path = store.db_path
    if state == "empty":
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as db:
            db.execute("PRAGMA user_version=0")
        db.close()
    if state not in {"missing", "empty"}:
        initialize(project)
    if state in {"incomplete", "future", "partial", "existing"}:
        # Only freshly initialized synthetic ledgers with no orders or credentials.
        with sqlite3.connect(path) as db:
            if state == "incomplete":
                db.execute("ALTER TABLE events RENAME TO incomplete_events")
            elif state == "future":
                db.execute("PRAGMA user_version=99000000")
            elif state == "partial":
                db.execute("CREATE TABLE desk_provider_credentials(provider TEXT)")
            else:
                db.execute("CREATE TABLE desk_provider_credentials("
                           "provider TEXT PRIMARY KEY, digest TEXT NOT NULL, owner_key TEXT NOT NULL)")
        db.close()
    before = _snapshot_tree(project.parent)
    try:
        if state in {"ready", "existing"}:
            store.require_issue_ready()
            store.require_issue_ready()
        else:
            message = "先正常录入首条需求" if state == "missing" else "保留原数据"
            with pytest.raises(DeskAccessError, match=message):
                store.require_issue_ready()
    finally:
        store.close_read_snapshot()
    assert _snapshot_tree(project.parent) == before


@pytest.fixture
def synthetic_owner_session(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Model only the CLI's upstream session result. Never supply a PIN or allow issuance."""
    session = Mock(return_value=None)
    monkeypatch.setattr(studio_state_service, "require_owner_session", session)
    return session


def _stopped_credential(project: Path, output: Path, *, expect_preflight: bool) -> str:
    slot = register_personal_workspace(project)
    ledger = DeskCredentialStore(project).db_path
    assert not ledger.exists() and not output.exists()
    before = _snapshot_tree(project), _snapshot_tree(slot)
    with (
        patch("click.prompt", side_effect=AssertionError("unexpected prompt")) as prompt,
        patch.object(DeskCredentialStore, "issue_to_file", side_effect=AssertionError("unexpected issuance")) as issue,
        patch.object(
            DeskCredentialStore, "require_issue_ready", autospec=True,
            side_effect=DeskCredentialStore.require_issue_ready,
        ) as preflight,
    ):
        result = CliRunner().invoke(cli, ["-w", str(project), "agent", "credential", "codex", "--output", str(output)])
    prompt.assert_not_called()
    issue.assert_not_called()
    if expect_preflight:
        preflight.assert_called_once()
        assert preflight.call_args.args[0].db_path == ledger
    else:
        preflight.assert_not_called()
    assert result.exit_code == 1 and "工作室负责人口令" not in result.output
    assert not ledger.exists() and not output.exists()
    assert before == (_snapshot_tree(project), _snapshot_tree(slot))
    return result.output


def test_credential_stops_before_prompt(project: Path, tmp_path: Path, synthetic_owner_session: Mock) -> None:
    message = _stopped_credential(project, tmp_path / "unused", expect_preflight=True)
    synthetic_owner_session.assert_called_once_with()
    assert "当前工程尚无签发账本" in message and "先正常录入首条需求" in message
    assert "pm inbox note" in message and "若已有记录，请停止并核对原账本" in message


def test_credential_agent_stops_before_ledger(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AUTO_PM_AGENT", "synthetic-agent")
    message = _stopped_credential(project, tmp_path / "unused", expect_preflight=False)
    assert "这是 Agent 会话，工作室状态须由本人" in message
    assert "当前工程尚无签发账本" not in message


def test_writer_cannot_create_missing_ledger(project: Path) -> None:
    store = DeskCredentialStore(project)
    store.db_path.parent.mkdir(parents=True, exist_ok=True)
    before = _snapshot_tree(project)
    with pytest.raises(sqlite3.OperationalError):
        store._connect_writer(store.db_path, initializing=False)
    assert not store.db_path.exists() and before == _snapshot_tree(project)


def test_ledger_changed_after_readiness(project: Path) -> None:
    register_personal_workspace(project)
    initialize(project)
    store = DeskCredentialStore(project)
    store.require_issue_ready()
    store.close_read_snapshot()
    path = store.db_path
    original = path.with_suffix(".original")
    path.rename(original)
    before = _snapshot_tree(project.parent)
    with pytest.raises(DeskAccessError):
        store.require_issue_ready()
    with pytest.raises(DeskAccessError):
        store._connect_writer(path, initializing=False)
    assert not path.exists() and before == _snapshot_tree(project.parent)
    path.write_bytes(original.read_bytes())
    before = _snapshot_tree(project.parent)
    with pytest.raises(DeskAccessError):
        store.require_issue_ready()
    assert before == _snapshot_tree(project.parent)


@pytest.mark.parametrize("part", ["metadata", "event_keys", "provider_key", "provider_fields"])
def test_incomplete_issue_contract(project: Path, part: str) -> None:
    """Empty fixture tables with the expected names but an incomplete schema."""
    register_personal_workspace(project)
    initialize(project)
    store = DeskCredentialStore(project)
    with sqlite3.connect(store.db_path) as db:
        if part == "metadata":
            db.execute("ALTER TABLE schema_meta RENAME TO fixture_meta")
            db.execute("CREATE TABLE schema_meta AS SELECT * FROM fixture_meta")
        elif part == "event_keys":
            db.execute("ALTER TABLE events RENAME TO fixture_events")
            db.execute(
                "CREATE TABLE events(event_id TEXT PRIMARY KEY, aggregate_type TEXT NOT NULL,"
                "aggregate_id TEXT NOT NULL, event_type TEXT NOT NULL, payload_json TEXT NOT NULL,"
                "previous_hash TEXT NOT NULL, event_hash TEXT NOT NULL, created_at TEXT NOT NULL,"
                "idempotency_key TEXT NOT NULL)"
            )
        elif part == "provider_key":
            db.execute("CREATE TABLE desk_provider_credentials("
                       "provider TEXT, digest TEXT NOT NULL, owner_key TEXT NOT NULL)")
        else:
            db.execute("CREATE TABLE desk_provider_credentials("
                       "provider TEXT PRIMARY KEY, digest TEXT, owner_key TEXT NOT NULL)")
    db.close()
    before = _snapshot_tree(project.parent)
    try:
        with pytest.raises(DeskAccessError, match="停止签发"):
            store.require_issue_ready()
        # Exercise the writer's format check separately, without authorizing a write.
        with store._read_connection() as snapshot, pytest.raises(DeskAccessError, match="停止签发"):
            store._require_write_format(snapshot, initializing=False)
    finally:
        store.close_read_snapshot()
    assert _snapshot_tree(project.parent) == before


def test_compatible_unmarked_ledger(project: Path) -> None:
    """The normal writer still accepts an unmarked header with a current schema."""
    from auto_pm.infrastructure.continuity_store import AGENT_REGISTRY_DDL

    initialize(project)
    store = DeskCredentialStore(project)
    with sqlite3.connect(store.db_path) as db:
        db.execute("PRAGMA user_version=0")
        db.execute(AGENT_REGISTRY_DDL)
    db.close()
    before = _snapshot_tree(project.parent)
    store.require_issue_ready()
    with store._read_connection() as snapshot:
        assert store._require_write_format(snapshot, initializing=False) == 0
    store.close_read_snapshot()
    assert _snapshot_tree(project.parent) == before
