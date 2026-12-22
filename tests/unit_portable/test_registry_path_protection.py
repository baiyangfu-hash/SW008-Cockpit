"""Both exact registry paths have the same safeguards. Only the original is in use."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from auto_pm.application.core.approval_proof_service import ApprovalProofService
from auto_pm.application.core.pm_facade_service import PmFacadeService
from auto_pm.contracts.protected_files import is_protected_path
from auto_pm.domain.change.track_classifier import ChangeTrack, ChangeTrackClassifier
from auto_pm.infrastructure.git_hook_enforcer import (
    filter_production_files,
    is_protected_production_file,
)

OLD = "SYS-2026-001_WorkspaceGovernance/approvers.json"
RESERVED = ".auto-pm-governance/approvers.json"
CASES = [
    (OLD, True),
    (RESERVED, True),
    ("SYS-2026-001_WorkspaceGovernance/notes.json", False),
    (".auto-pm-governance/notes.json", False),
    ("docs/notes.json", False),
]


@pytest.mark.parametrize(("path", "protected"), CASES)
def test_registry_policy(path: str, protected: bool, tmp_path: Path) -> None:
    assert ApprovalProofService(tmp_path).registry_path == tmp_path.resolve() / OLD
    assert is_protected_path(path) is protected
    assert filter_production_files([path]) == ([path] if protected else [])
    assert is_protected_production_file(path) is protected
    track = ChangeTrackClassifier.classify("SCPT", "DEF", ["MODULE"], [path])
    assert track == (ChangeTrack.FULL if protected else ChangeTrack.QUICK)
    print("classification", path, track.name)


@pytest.mark.parametrize(("path", "protected"), CASES)
def test_staged_registry_checks(
    path: str, protected: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    profile = tmp_path / "profile"
    profile.mkdir()
    for key in (
        "HOME",
        "USERPROFILE",
        "LOCALAPPDATA",
        "APPDATA",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
    ):
        monkeypatch.setenv(key, str(profile))
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    root = tmp_path / "synthetic"
    root.mkdir()

    def git(*args: str) -> bytes:
        return subprocess.check_output(["git", *args], cwd=root, timeout=30)

    git("init", "-q")
    git(
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.invalid",
        "commit",
        "--allow-empty",
        "-qm",
        "Synthetic baseline",
    )
    target = root / path
    target.parent.mkdir()
    sample = b'{"fixture":"inert"}\n'
    target.write_bytes(sample)
    git("add", "--", path)
    head, index = git("rev-parse", "HEAD"), git("write-tree")
    message = tmp_path / "message.txt"
    message.write_text("Synthetic note\n", encoding="utf-8")
    # Read-only public hooks. Never submit the staged file or create approval records.
    for action in ("commit-msg", "preflight"):
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "auto_pm",
                "-w",
                str(root),
                "--control-root",
                str(root),
                "git-hook",
                action,
                str(message),
            ],
            capture_output=True,
            timeout=60,
            encoding="utf-8",
        )
        assert result.returncode == int(protected), result.stdout + result.stderr
        if protected:
            assert "未绑定变更单" in result.stdout and path in result.stdout
        print("hook", path, action, result.returncode, "未绑定变更单" if protected else "OK")

    # Exercise the verifier against the real Git diff, using metadata only, no actual Run.
    run = SimpleNamespace(
        worktree_path=root,
        git_head=head.decode().strip(),
        run_id="SYNTHETIC",
        created_at="2099-01-01T00:00:00+00:00",
        owned_paths=(),
    )
    note, blocked = PmFacadeService(root)._protected_file_note(run)
    assert blocked is protected
    if protected:
        assert path in note
    else:
        assert not note
    assert git("rev-parse", "HEAD") == head and git("write-tree") == index
    assert target.read_bytes() == sample
    print("verification", path, "blocked", blocked, "head/index/sample unchanged")
