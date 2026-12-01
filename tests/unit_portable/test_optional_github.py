from __future__ import annotations

import subprocess

import pytest

from auto_pm.application.core import github_integration as integration


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    root = tmp_path / "work"
    (root / ".git").mkdir(parents=True)
    config = tmp_path / "config" / ".auto-pm-workspace"
    monkeypatch.setattr(integration, "get_config_file_path", lambda: str(config))
    return root


def test_explicit_setting_takes_precedence_without_touching_legacy(workspace):
    assert not integration.github_enabled(workspace)
    legacy = workspace / integration.LEGACY
    legacy.parent.mkdir(parents=True)
    payload = '{"mode":"开"}'.encode()
    legacy.write_bytes(payload)
    assert integration.github_enabled(workspace)
    integration.save_github_enabled(workspace, False)
    assert not integration.github_enabled(workspace)
    assert legacy.read_bytes() == payload
    assert not integration.github_enabled(workspace.parent)


@pytest.mark.parametrize("remote", [
    "https://wrong.example/u/repo.git",
    "https://github.com.evil.example/u/repo.git",
    "https://user:secret@github.com/u/repo.git",
    "https://github.com/../repo",
], ids=["other-host", "wrong-domain", "credentials", "dot-path"])
def test_invalid_origin_never_reaches_github(workspace, remote, monkeypatch):
    integration.save_github_enabled(workspace, True)

    def fake_run(args, **kwargs):
        assert args[0] == "git"
        return subprocess.CompletedProcess(args, 0, remote, "")

    monkeypatch.setattr(integration.subprocess, "run", fake_run)
    state, message = integration.probe_github(workspace)
    assert state == "unconfigured"
    assert "secret" not in message


def test_disabled_does_not_start_any_process(workspace, monkeypatch):
    integration.save_github_enabled(workspace, False)

    def fake_run(args, **kwargs):
        pytest.fail(f"Unexpected subprocess: {args}")

    monkeypatch.setattr(integration.subprocess, "run", fake_run)
    assert not integration.github_enabled(workspace)
    assert integration.probe_github(workspace)[0] == "disabled"


def test_default_checks_configured_origin_without_persisting(workspace, monkeypatch):
    def fake_run(args, **kwargs):
        if args[0] == "git":
            return subprocess.CompletedProcess(args, 0, "git@github.com:Owner/repo.git", "")
        assert args == ["gh", "api", "--hostname", "github.com", "repos/Owner/repo", "--jq", ".full_name"]
        return subprocess.CompletedProcess(args, 0, "owner/repo", "")

    monkeypatch.setattr(integration.subprocess, "run", fake_run)
    assert integration.github_enabled(workspace)
    assert integration.probe_github(workspace)[0] == "connected"
    assert integration.github_preference(workspace) is None


def test_default_has_no_network_call_without_origin(workspace, monkeypatch):
    def fake_run(args, **kwargs):
        assert args[0] == "git"
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(integration.subprocess, "run", fake_run)
    assert not integration.github_enabled(workspace)
    assert integration.probe_github(workspace)[0] == "unconfigured"
