"""Readers that use the selected ledger must also see records outside the project."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from auto_pm.application.core.agent_registry import AGENT_REGISTRY_DDL, registered_roster
from auto_pm.application.core.release_deploy_check import FAIL, Preflight, _check_deploy_conflicts
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.git_hook_enforcer import _enforce_no_open_run


@pytest.fixture
def ledger(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    project = tmp_path / "工程 A"
    project.mkdir()
    home = tmp_path / "用户"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("LOCALAPPDATA", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(home))
    database = ContinuityStore(project).db_path
    assert not database.is_relative_to(project)
    database.parent.mkdir(parents=True)
    return project, database


def test_release_conflict_and_roster_use_external_ledger(ledger: tuple[Path, Path]) -> None:
    root, database = ledger
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("CREATE TABLE work_items (work_id TEXT, state TEXT)")
        connection.execute("INSERT INTO work_items VALUES ('WORK-DEPLOY-TEST', 'READY')")
        connection.execute(AGENT_REGISTRY_DDL)
        connection.execute(
            "INSERT INTO agent_registry (name, branch_prefix, status, registered_by, registered_at, source_ref)"
            " VALUES ('tester', 'tester/', 'active', 'local', '2099-01-01', 'fixture')"
        )
        connection.commit()
    before = database.read_bytes()
    report = Preflight()
    _check_deploy_conflicts(root, report)
    assert report.checks[-1].status == FAIL
    assert "WORK-DEPLOY-TEST" in report.checks[-1].detail
    assert registered_roster(root) == {"tester": "tester/"}
    assert database.read_bytes() == before
    assert list(root.iterdir()) == []


def test_hook_reports_unreadable_external_ledger(ledger: tuple[Path, Path], tmp_path: Path) -> None:
    root, database = ledger
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    assert _enforce_no_open_run(worktree, root) == 0
    database.write_bytes(b"invalid database")
    assert _enforce_no_open_run(worktree, root) == 1
    assert database.read_bytes() == b"invalid database"
