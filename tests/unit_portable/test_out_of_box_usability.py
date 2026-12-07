"""Verify out-of-the-box Python quality gate runtime dependencies and personal CLI onboarding."""

from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

import auto_pm
from auto_pm.application.core.evidence_collection_service import (
    EvidenceCollectionService,
    _QualityTargets,
)
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.infrastructure.personal_workspace import personal_state_root
from auto_pm.ui.cli.__main__ import cli


@pytest.fixture
def isolated_account(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = tmp_path / "profile"
    profile.mkdir()
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(profile))
    for marker in (*AGENT_MARKERS, "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
        monkeypatch.delenv(marker, raising=False)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    return tmp_path


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    return result.stdout


def _init_git_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    (root / "app.py").write_text("RESULT = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(
        root,
        "-c",
        "user.name=Synthetic",
        "-c",
        "user.email=synthetic@example.invalid",
        "commit",
        "-qm",
        "initial baseline",
    )


def test_runtime_metadata_declares_python_quality_gate_tools() -> None:
    """Both source pyproject.toml and installed auto-pm wheel metadata must declare pytest, ruff, and mypy."""
    source_pyproject = Path(auto_pm.__file__).resolve().parents[1] / "pyproject.toml"
    if source_pyproject.is_file():
        data = tomllib.loads(source_pyproject.read_text(encoding="utf-8"))
        requirements = list(data.get("project", {}).get("dependencies", ()))
    else:
        requirements = importlib.metadata.requires("auto-pm") or []
    base_names = {
        req.split(";", 1)[0].split("[", 1)[0].split("<", 1)[0].split(">", 1)[0].split("=", 1)[0].strip().lower()
        for req in requirements
        if "extra ==" not in req
    }
    assert {"pytest", "ruff", "mypy"} <= base_names, sorted(base_names)


def test_quality_gate_reports_missing_tool_and_missing_test_scope_clearly(tmp_path: Path) -> None:
    commands = EvidenceCollectionService._python_quality_commands(
        _QualityTargets(tests=(), python=("app.py",), production=("app.py",))
    )
    pytest_name, _, pytest_error = commands[0]
    assert pytest_name == "pytest"
    assert pytest_error is not None
    assert "缺少已批准的 test_*.py 质量门目标" in pytest_error
    assert "--scope" in pytest_error

    missing_proc = subprocess.CompletedProcess(
        args=(sys.executable, "-m", "ruff", "check", "--no-cache", "app.py"),
        returncode=1,
        stdout="",
        stderr="python.exe: No module named ruff\n",
    )
    with patch("auto_pm.application.core.evidence_collection_service.subprocess.run", return_value=missing_proc):
        gate = EvidenceCollectionService._run_quality_gate(
            "ruff", (sys.executable, "-m", "ruff", "check", "--no-cache", "app.py"), tmp_path, None
        )
    assert not gate.passed and gate.exit_code == 1
    assert "质量门依赖缺失" in gate.output_summary
    assert "ruff" in gate.output_summary


def test_studio_open_enables_plain_git_repo_and_preserves_security_guards(
    isolated_account: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = CliRunner()
    repo = isolated_account / "plain-git-demo"
    _init_git_repo(repo)

    # 1. Lookup / unopened write must NEVER auto-register, and should guide the user to studio open.
    unopened = runner.invoke(
        cli,
        ["-w", str(repo), "pm", "inbox", "note", "--project-id", "LOCAL-0000000000000000", "--title", "t", "--original-words", "w"],
    )
    assert unopened.exit_code != 0
    assert "Workspace Registry 不存在" in unopened.output
    assert "studio open" in unopened.output
    assert personal_state_root(repo) is None

    # 2. Agent sessions MUST be refused from binding a workspace.
    monkeypatch.setenv("AUTO_PM_AGENT", "deepseek")
    agent_denied = runner.invoke(cli, ["-w", str(repo), "studio", "open"])
    assert agent_denied.exit_code != 0
    assert personal_state_root(repo) is None
    monkeypatch.delenv("AUTO_PM_AGENT", raising=False)

    # 3. Subdirectory inside a Git repo MUST be refused cleanly without creating a binding.
    nested = repo / "subdir"
    nested.mkdir()
    nested_denied = runner.invoke(cli, ["-w", str(nested), "studio", "open"])
    assert nested_denied.exit_code != 0
    assert "根目录" in nested_denied.output
    assert personal_state_root(nested) is None

    # 4. Owner explicitly binds the Git repo -> clean JSON, repo untouched, idempotent, pm inbox note works!
    opened = runner.invoke(cli, ["-w", str(repo), "studio", "open"])
    assert opened.exit_code == 0, opened.output
    data = json.loads(opened.output)
    assert data["schema_version"] == "studio-open.v1"
    assert data["mode"] == "personal_git"
    assert data["has_git"] is True
    project_id = data["project_id"]
    assert project_id.startswith("LOCAL-")
    assert _git(repo, "status", "--porcelain=v1", "--ignored", "--untracked-files=all").strip() == ""

    opened_again = runner.invoke(cli, ["-w", str(repo), "studio", "open"])
    assert opened_again.exit_code == 0, opened_again.output
    assert json.loads(opened_again.output)["project_id"] == project_id

    noted = runner.invoke(
        cli,
        [
            "-w",
            str(repo),
            "pm",
            "inbox",
            "note",
            "--project-id",
            project_id,
            "--title",
            "首条个人需求",
            "--original-words",
            "普通 Git 目录开箱记需求",
        ],
    )
    assert noted.exit_code == 0, noted.output
    note_payload = json.loads(noted.output)
    assert note_payload["created"] is True
    assert note_payload["note"]["project_id"] == project_id

    listed = runner.invoke(cli, ["-w", str(repo), "pm", "inbox", "list", "--project-id", project_id])
    assert listed.exit_code == 0, listed.output
    assert len(json.loads(listed.output)["notes"]) == 1
    assert _git(repo, "status", "--porcelain=v1", "--ignored", "--untracked-files=all").strip() == ""


def test_studio_open_refuses_deleted_team_registry_and_handles_team_and_plain_folders(
    isolated_account: Path,
) -> None:
    runner = CliRunner()

    # Team-registered repo stays read-only team_registered without creating a personal slot.
    team_repo = isolated_account / "team-studio"
    _init_git_repo(team_repo)
    registry = team_repo / REGISTRY
    registry.parent.mkdir(parents=True)
    registry.write_text(
        json.dumps(
            {
                "schema_version": "workspace-registry.v1",
                "projects": [{"project_id": "SW-2099-901", "project_root": ".", "development_root": "."}],
            }
        ),
        encoding="utf-8",
    )
    _git(team_repo, "add", ".")
    _git(
        team_repo,
        "-c",
        "user.name=Synthetic",
        "-c",
        "user.email=synthetic@example.invalid",
        "commit",
        "-qm",
        "add team registry",
    )

    team_open = runner.invoke(cli, ["-w", str(team_repo), "studio", "open"])
    assert team_open.exit_code == 0, team_open.output
    team_payload = json.loads(team_open.output)
    assert team_payload["mode"] == "team_registered"
    assert team_payload["project_ids"] == ["SW-2099-901"]
    assert personal_state_root(team_repo) is None

    # Deleting a committed team registry MUST be refused BEFORE creating any personal slot.
    registry.unlink()
    deleted_open = runner.invoke(cli, ["-w", str(team_repo), "studio", "open"])
    assert deleted_open.exit_code != 0
    assert "登记" in deleted_open.output
    assert personal_state_root(team_repo) is None

    # Plain non-Git folder opens as draft-only without writing files inside the folder.
    plain_folder = isolated_account / "plain-docs"
    plain_folder.mkdir()
    (plain_folder / "spec.txt").write_text("draft\n", encoding="utf-8")
    if any(os.path.lexists(parent / ".git") for parent in (plain_folder, *plain_folder.parents)):
        pytest.skip("Temporary path has an enclosing .git marker on this host.")
    plain_open = runner.invoke(cli, ["-w", str(plain_folder), "studio", "open"])
    assert plain_open.exit_code == 0, plain_open.output
    plain_payload = json.loads(plain_open.output)
    assert plain_payload["mode"] == "personal_plain_draft_only"
    assert plain_payload["has_git"] is False
    assert plain_payload["project_id"].startswith("LOCAL-")
    assert [p.name for p in plain_folder.iterdir()] == ["spec.txt"]
