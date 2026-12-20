"""Normal CLI, inert files and a separate display-only positive. Never enroll or sign."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from auto_pm.application.core.approval_proof_service import REGISTRY_RELATIVE_PATH
from auto_pm.contracts.planning_workflow import HumanProofReadiness
from auto_pm.ui.cli.__main__ import cli
from tests.unit_portable.test_agent_onboard import _git, _snapshot_tree, _team_fixture_project


def _commit(root: Path) -> None:
    _git(root, "add", ".")
    _git(
        root,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "--allow-empty",
        "-qm",
        "Synthetic revision",
    )


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for parent in tmp_path.resolve().parents:
        marker = parent / ".git"
        if os.path.lexists(marker) and (
            marker.is_symlink() or not marker.is_dir() or any(marker.iterdir())
        ):
            pytest.skip("Requires isolated temporary storage outside any existing repository")
    profile = tmp_path / "profile"
    for key in (
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
    ):
        monkeypatch.setenv(key, str(profile))
    (profile / ".auto-pm" / "logs").mkdir(parents=True)
    root = tmp_path / "synthetic"
    _team_fixture_project(root, "SW-2099-881")
    return root


def _read(selected: Path, control: Path, option: str = "--diagnostic-json") -> dict[str, Any]:
    result = CliRunner().invoke(
        cli,
        [
            "-w",
            str(selected),
            "--control-root",
            str(control),
            "pm",
            "approver-pin",
            "status",
            option,
        ],
        catch_exceptions=False,
    )
    assert result.exit_code == 0
    if option == "--diagnostic-json":
        assert all(
            s not in result.stdout
            for s in (
                str(control),
                "inert",
                'approvers"',
                "key_id",
                "salt",
                "verifier",
                "SW-2099-881",
            )
        )
    return dict(json.loads(result.stdout))


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("empty", "not_seen"),
        ("working", "working_only"),
        ("staged", "staged_uncommitted"),
        ("index_only", "staged_uncommitted"),
        ("historical", "history_missing"),
        ("historical_pending", "history_missing"),
        ("shallow", "unverified"),
        ("invalid", "head_present"),
    ],
)
def test_files_do_not_decide_policy(
    project: Path, tmp_path: Path, case: str, expected: str
) -> None:
    root = project
    path = root / REGISTRY_RELATIVE_PATH
    if case not in {"empty", "shallow"}:
        path.write_text("inert placeholder, not a registry", encoding="ascii")
    if case in {"staged", "index_only"}:
        _git(root, "add", REGISTRY_RELATIVE_PATH)
        if case == "index_only":
            path.rename(root / "inert-saved")
    if case in {"invalid", "historical", "historical_pending"}:
        _commit(root)
        if case != "invalid":
            path.rename(root / "inert-saved")
            _commit(root)
            if case == "historical_pending":
                path.write_text("inert replacement", encoding="ascii")
    if case == "shallow":
        _commit(root)
        root = tmp_path / "shallow"
        _git(tmp_path, "clone", "--no-local", "--depth=1", str(project), str(root))
        assert (root / ".git" / "shallow").is_file()
    before = _snapshot_tree(tmp_path)
    ordinary = _read(root, root, "--json")
    assert ordinary["schema_version"] == "approver-pin-status.v1"
    assert before == _snapshot_tree(tmp_path)
    data = _read(root, root)
    assert before == _snapshot_tree(tmp_path)
    assert data["state"] == ordinary["state"]
    assert data["registration"] == expected and data["source"] == "unverified"
    if data["state"] == "suspended":
        assert data["issue"] in ("ENCLOSING_POLICY", "LOCAL_POLICY")
    if case == "shallow":
        assert data["observation"] == "shallow"
    if case == "index_only":
        assert data["index_present"] and not data["working_present"]
    if case == "historical_pending":
        assert data["working_present"]
    print(case, data["observation"], data["registration"], data["state"], data["issue"])


def test_root_mismatch_stops_before_status(project: Path, tmp_path: Path) -> None:
    before = _snapshot_tree(tmp_path)
    for control, observation in ((project, "root_mismatch"), (project / "fixture", "not_git_root")):
        data = _read(project / "fixture", control)
        assert data["observation"] == observation
        assert data["state"] == data["source"] == "unverified"
    assert before == _snapshot_tree(tmp_path)


@pytest.mark.parametrize("change", ["head", "index", "working"])
def test_change_between_reads(project: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    from auto_pm.application.core import approval_registry_diagnostics as diagnostics

    path = project / REGISTRY_RELATIVE_PATH
    path.write_text("inert", encoding="ascii")
    original = diagnostics._registration_snapshot
    calls = 0

    def observe(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        result = original(*args, **kwargs)
        calls += 1
        if calls == 1:  # External writer in this test only. Never mock the approval result.
            if change == "head":
                _git(
                    project,
                    "-c",
                    "user.name=Fixture",
                    "-c",
                    "user.email=fixture@example.invalid",
                    "commit",
                    "--allow-empty",
                    "-qm",
                    "Unrelated update",
                )
            elif change == "index":
                _git(project, "add", REGISTRY_RELATIVE_PATH)
            else:
                path.write_text("inert change", encoding="ascii")
        return result

    monkeypatch.setattr(diagnostics, "_registration_snapshot", observe)
    data = _read(project, project)
    assert calls == 2 and data["observation"] == "changed_during_read"
    assert data["source"] == data["registration"] == data["state"] == "unverified"
    print(change, data["observation"], data["state"])


def test_source_message_only() -> None:
    from auto_pm.application.core.approval_registry_diagnostics import _source_label

    # Only the display function receives a synthetic status. No installed policy is replaced.
    original = HumanProofReadiness(status="PIN_REQUIRED")
    assert _source_label(original, "head_present") == "committed_head"
    assert _source_label(original, "staged_uncommitted") == "unverified"
    assert (
        _source_label(HumanProofReadiness(status="BLOCKED", issue="LOCAL_POLICY"), "head_present")
        == "unverified"
    )
