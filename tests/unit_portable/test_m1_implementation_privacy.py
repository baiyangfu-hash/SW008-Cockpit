"""Professional implementation drafts stay with their owner when a project is shared."""

import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from click.testing import CliRunner

from auto_pm.application.core.implementation_card_service import (
    ImplementationCardError,
    ImplementationCardService,
)
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.contracts.implementation_card import CardState
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui.cli.__main__ import cli

PID = "SW-2099-001"
CARD = "IMPL-SYNTHETIC-DRAFT"


def git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", *args],
        capture_output=True, encoding="utf-8", check=True,
    ).stdout.strip()


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "profile"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "profile"))
    monkeypatch.setenv("AUTO_PM_AGENT", "codex:synthetic")
    root = tmp_path / "甲"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / REGISTRY.parent).mkdir()
    project = f"{PID}_Sample"
    (root / project).mkdir()
    (root / project / ".copier-answers.yml").write_text(
        json.dumps({"project_id": PID, "project_name": "Sample", "stack": "python"}), encoding="utf-8"
    )
    (root / REGISTRY).write_text(json.dumps({
        "schema_version": "workspace-registry.v1",
        "projects": [{"project_id": PID, "project_root": project, "development_root": project}],
    }), encoding="utf-8")
    (root / "drawing.txt").write_text("synthetic\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "Initial sample")
    return root


def run(root, *args):
    return CliRunner().invoke(cli, ["-w", str(root), "--control-root", str(root), "implementation-card", *args])


def create(root, card_id=CARD):
    return run(root, "create", "--card-id", card_id, "--pid", PID, "--wbs-item-id", "WBS-TEST",
               "--milestone-id", "M-TEST", "--source-ref", "WBS:drawing.txt", "--intent", "FEATURE",
               "--base-commit", git(root, "rev-parse", "HEAD"), "--worktree", str(root),
               "--owned-path", "drawing.txt", "--commit-evidence-path", "quality.txt",
               "--decision-id", "DEC-SYNTHETIC", "--work-id", "WORK-SYNTHETIC", "--run-id", "RUN-SYNTHETIC",
               "--max-runs", "1", "--max-healing-attempts", "0", "--deadline-utc", "2099-01-01T00:00:00Z",
               "--quota-stop-remaining-percent", "10")


def test_two_clones_share_only_selected_files(checkout, tmp_path):
    private = register_personal_workspace(checkout)
    result = create(checkout)
    assert result.exit_code == 0, result.output
    private_files = [Path(name) for name in json.loads(result.stdout).values()]
    assert all(path.is_file() and path.is_relative_to(private) for path in private_files)
    assert git(checkout, "status", "--porcelain", "--untracked-files=all") == ""
    assert git(checkout, "add", "--dry-run", "--all") == ""

    # A real commit followed by a new clone reproduces the colleague's download.
    (checkout / "shared.txt").write_text("explicitly shared", encoding="utf-8")
    git(checkout, "add", "--", "shared.txt")
    git(checkout, "commit", "-qm", "Share final drawing")
    peer = tmp_path / "乙"
    git(tmp_path, "clone", "-q", "--no-local", str(checkout), str(peer))
    assert git(peer, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD") == "shared.txt"
    assert (peer / "shared.txt").read_text(encoding="utf-8") == "explicitly shared"
    assert not (peer / ".auto-pm").exists()
    register_personal_workspace(peer)
    with pytest.raises(ImplementationCardError, match="cannot be read"):
        ImplementationCardService(peer).load(CARD)

    # A fresh CLI invocation can read the owner's private draft through the ordinary validation path.
    assert ImplementationCardService(checkout).load(CARD).state is CardState.DRAFT
    result = run(checkout, "dispatch", CARD)
    assert result.exit_code == 1 and "requires external approval" in result.output
    assert run(checkout, "validate", CARD).exit_code == 1
    assert git(checkout, "status", "--porcelain", "--untracked-files=all") == ""


@pytest.mark.parametrize("tracked", [True, False], ids=["shared-in-history", "old-untracked-draft"])
def test_legacy_cards_preserved_and_unshared_work_warns(checkout, tracked):
    result = create(checkout)
    assert result.exit_code == 0, result.output
    prior = {k: Path(v) for k, v in json.loads(result.stdout).items()}
    assert all(path.is_relative_to(checkout / ".auto-pm" / "implementation-cards") for path in prior.values())
    prior["review"].write_text("previous handwritten review", encoding="utf-8")
    originals = {k: p.read_bytes() for k, p in prior.items()}
    if tracked:
        git(checkout, "add", "--", ".auto-pm/implementation-cards")
        git(checkout, "commit", "-qm", "Reviewed team card")
    register_personal_workspace(checkout)
    svc = ImplementationCardService(checkout)
    legacy = svc.load(CARD)
    assert legacy.state is CardState.DRAFT and not svc.directory.exists()
    result = create(checkout, "IMPL-SECOND")
    assert result.exit_code == 0, result.output
    assert ("全部添加" in result.stderr) is not tracked
    assert create(checkout).exit_code == 1
    assert run(checkout, "dispatch", CARD).exit_code == 1
    # A prospective private update can only change its own copy. Exercise the common
    # persistence path directly, without manufacturing a real approval or launching a Run.
    new_path = svc._write(legacy, originals["card"])
    assert new_path.is_relative_to(svc.directory)
    assert new_path.with_suffix(".md").read_bytes() == originals["review"]
    assert svc.load(CARD) == legacy
    assert {k: p.read_bytes() for k, p in prior.items()} == originals
    assert bool(git(checkout, "status", "--porcelain", "--untracked-files=all")) is not tracked


def test_changed_binding_prevents_fallback_to_checkout(checkout, monkeypatch):
    register_personal_workspace(checkout)
    result = create(checkout)
    assert result.exit_code == 0, result.output
    svc = ImplementationCardService(checkout)
    card = svc.load(CARD)
    other = checkout.parent / "another-account"
    monkeypatch.setenv("XDG_DATA_HOME", str(other))
    monkeypatch.setenv("LOCALAPPDATA", str(other))
    with pytest.raises(ImplementationCardError, match="绑定已变更"):
        svc.create(card)
    assert not os.path.lexists(checkout / ".auto-pm")


def test_concurrent_creators_publish_one_matching_pair(checkout):
    register_personal_workspace(checkout)
    assert create(checkout).exit_code == 0
    svc = ImplementationCardService(checkout)
    draft = svc.load(CARD)

    def compete(wbs_id):
        candidate = draft.model_copy(update={"card_id": "IMPL-RACE", "wbs_item_id": wbs_id})
        try:
            return svc.create(candidate)
        except ImplementationCardError:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        receipts = list(pool.map(compete, ["WBS-FIRST", "WBS-SECOND"]))
    (files,) = [pair for pair in receipts if pair is not None]
    assert svc.load("IMPL-RACE").wbs_item_id in files[1].read_text(encoding="utf-8")
    assert git(checkout, "status", "--porcelain", "--untracked-files=all") == ""
