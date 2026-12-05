"""A personal checkpoint stays local; explicit team operations retain their remote protocol."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import click
import pytest

from auto_pm.infrastructure import state_backup
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui.cli import continuity as continuity_cli


def test_personal_checkpoint_never_contacts_claim_remote(tmp_path, monkeypatch):
    workspace, profile = tmp_path / "checkout", tmp_path / "user"
    workspace.mkdir()
    for name in ("XDG_DATA_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(profile))
    ctx = click.Context(click.Command("checkpoint"), obj=SimpleNamespace(control_root=workspace))
    claim_class = Mock()
    claim_class.return_value.keepalive_warnings = []
    monkeypatch.setattr(continuity_cli, "ClaimService", claim_class)
    monkeypatch.setattr(continuity_cli, "recorder", lambda: "synthetic")
    continuity_cli._keep_claims_alive(ctx, ["drawing.md"])
    claim_class.return_value.renew_held.assert_called_once_with("synthetic", paths=["drawing.md"])
    claim_class.reset_mock()

    register_personal_workspace(workspace)
    continuity_cli._keep_claims_alive(ctx, ["drawing.md"])
    claim_class.assert_not_called()


def test_personal_backup_can_only_read_destination_from_own_profile(tmp_path, monkeypatch):
    workspace, profile = tmp_path / "checkout", tmp_path / "user"
    workspace.mkdir()
    for name in ("XDG_DATA_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(profile))
    tracked_config = workspace / state_backup.PROJECT_RELATIVE / state_backup.CONFIG_RELATIVE
    tracked_config.parent.mkdir(parents=True)
    tracked_config.write_text(
        json.dumps({"remote_url": "https://example.invalid/team/received"}), encoding="utf-8"
    )
    assert state_backup.load_config(workspace).remote_url.endswith("/team/received")

    local = register_personal_workspace(workspace)
    with pytest.raises(state_backup.StateBackupError, match="缺少配置文件"):
        state_backup.StateBackupService(workspace).push()
    assert state_backup.read_state_backup_status(workspace).state == "local_only"
    cfg = local / state_backup.CONFIG_RELATIVE
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(
        json.dumps({"remote_url": "https://example.invalid/owner/private"}), encoding="utf-8"
    )
    assert state_backup.load_config(workspace).remote_url.endswith("/owner/private")
    assert state_backup.read_state_backup_status(workspace).state == "none"


def test_explicit_backup_round_trip_stays_outside_project(tmp_path, monkeypatch):
    workspace = tmp_path / "checkout"
    workspace.mkdir()
    subprocess.run(["git", "init", "--quiet", str(workspace)], check=True)
    profile = tmp_path / "user"
    for name in ("XDG_DATA_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(name, str(profile))
    private = register_personal_workspace(workspace)
    store = ContinuityStore(workspace)
    store.initialize("2099-01-01T00:00:00+00:00", "synthetic")
    remote = tmp_path / "private-backups.git"
    subprocess.run(["git", "init", "--quiet", "--bare", "--initial-branch=main", str(remote)], check=True)
    service = state_backup.StateBackupService(workspace, remote_url=str(remote))

    push = service.push()
    pulled = service.pull()
    assert push.remote_commit and pulled.report.ok
    assert pulled.report.events == push.events
    assert pulled.path.is_relative_to(private)
    assert (private / state_backup.MARKER_RELATIVE).is_file()
    assert (private / state_backup.REPO_RELATIVE).is_dir()
    assert {p.name for p in workspace.iterdir()} == {".git"}
