"""Synthetic registration records. Never impersonate the owner or suppress a Git boundary."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from auto_pm.application.core import project_git_conversion as conversion
from auto_pm.application.core.project_center import center_project_for_path, center_projects
from auto_pm.contracts.pm_facade import PlanningDraft, PmIntent
from auto_pm.infrastructure import personal_workspace as personal
from auto_pm.infrastructure.continuity_store import ContinuityStore


def _git(root: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
        env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
        check=True, capture_output=True, timeout=10,
    )


def _snapshot(*roots: Path) -> dict[tuple[int, Path], str]:
    return {
        (i, path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
        for i, root in enumerate(roots) for path in root.rglob("*")
    }


@pytest.fixture
def pair(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path, Path]:
    profile = tmp_path / "profile"
    profile.mkdir()
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(profile))
    left, right = (tmp_path / name / "same-name" for name in ("left", "right"))
    for root in (left, right):
        root.mkdir(parents=True)
        (root / "note").write_text(root.parent.name, encoding="utf-8")
        _git(root, "init", "-q", "--template=", "--initial-branch=main")
        _git(root, "add", "note")
        _git(root, "commit", "-qm", "synthetic")
    a, b = (personal.register_personal_workspace(root) for root in (left, right))
    assert a != b
    # Unit fixture at the storage layer, using the existing direct binding writer.
    plan = personal.GitRebindPlan(right, b, personal.checkout_identity(right))
    assert personal.apply_git_rebind(plan, already_bound=True) == b
    store = ContinuityStore(right)
    store.create_planning_draft(PlanningDraft.from_intent(PmIntent(
        request_id="REQ-DIRECT", subject_project_id=plan.project_id,
        objective="合成草稿", acceptance_criteria=("原账本可读",),
    )))
    assert store.db_path.is_file()
    personal.detach_personal_root(right, b)
    return left, a, right, b


def test_bound_slot_never_uses_pre_git_lookup(pair: tuple[Path, Path, Path, Path]) -> None:
    left, a, root, slot = pair
    plain, current = personal.checkout_identities(root)
    assert plain != current and slot.name == current[:24] and not (slot.parent / plain[:24]).exists()
    assert personal.rebound_git_identity(slot) == current
    assert personal.personal_state_root(root, include_detached=True) == slot
    row = center_project_for_path(root)
    assert row and row.slot == slot and row.status == "已解除接管"
    before = _snapshot(root, slot.parent, left, a)
    # A spy preserves the original lookup and every enclosing-repository guard.
    with patch.object(conversion, "preview_git_rebind", wraps=conversion.preview_git_rebind) as pre_git:
        state = row.recovery_state
    assert _snapshot(root, slot.parent, left, a) == before
    print("slot=current[:24] plain_slot=absent binding=matched",
          "pre_git_calls=", pre_git.call_count, "state=", state, "unchanged=1")
    assert pre_git.call_count == 0, "direct Git registration routed to pre-Git lookup"
    if personal.has_git_boundary(root.parent):
        assert state == "原绑定不可用"
        with pytest.raises(personal.PersonalWorkspaceError, match="另一个 Git 仓库"):
            row.detached_recovery()
    else:
        assert state == "绑定已恢复，仍未接管"
        assert row.detached_recovery() == (personal.GitRebindPlan(root, slot, current, True), True)


def test_direct_storage_findback_preserves_ledger(pair: tuple[Path, Path, Path, Path]) -> None:
    """Storage contract only. No owner command or GUI confirmation is simulated."""
    left, a, root, slot = pair
    before = _snapshot(root, slot.parent, left, a)
    personal.archive_personal_root(root, slot)
    assert not any(row.slot == slot for row in center_projects())
    hidden = center_project_for_path(root)
    assert hidden and hidden.archived and hidden.slot == slot
    personal.restore_personal_listing(root, slot)
    row = center_project_for_path(root)
    assert row and not row.archived and row.status == "已解除接管"
    proof = personal.verify_detached_git_slot(root, slot)
    assert proof == personal.GitRebindPlan(root, slot, personal.checkout_identity(root), True)
    assert proof.project_id == row.project_id == hidden.project_id
    # Dismissal makes no apply call. Neither lookup nor ordinary registration can reattach.
    with pytest.raises(personal.PersonalWorkspaceError, match="已解除接管"):
        personal.register_personal_workspace(root)
    assert personal.verify_detached_git_slot(root, slot) == proof
    assert _snapshot(root, slot.parent, left, a) == before
    assert personal.register_personal_workspace(root, reattach=True) == slot
    assert personal.personal_state_root(root) == slot and personal.personal_state_root(left) == a
    assert (slot / "detached").exists() is False
    restored = ContinuityStore(root)
    try:
        assert restored.get_planning_draft("REQ-DIRECT").subject_project_id == proof.project_id
    finally:
        restored.close_read_snapshot()
    del before[1, slot.relative_to(slot.parent) / "detached"]
    assert _snapshot(root, slot.parent, left, a) == before
    print("storage: listing_only=1 no_apply_unchanged=1 explicit_same_slot=1 draft=1 sibling_unchanged=1")


@pytest.mark.parametrize("change", ["replace", "missing", "duplicate", "sibling", "mismatch", "control"])
def test_direct_slot_change_refused(pair: tuple[Path, Path, Path, Path], change: str) -> None:
    left, a, root, slot = pair
    row = center_project_for_path(root)
    assert row and row.slot == slot
    original = personal.verify_detached_git_slot(root, slot)
    target = root
    if change in {"replace", "missing"}:
        (root / ".git").rename(root.parent / "prior-git")
        if change == "replace":
            _git(root, "init", "-q", "--template=")
    elif change == "duplicate":
        (slot.parent / ("0" * 24)).mkdir()
    elif change == "sibling":
        target = left
        row = replace(row, folder=left, root=left)
    elif change == "mismatch":
        path = slot / "managed-git" / "identity.json"
        path.write_text(json.dumps({"schema": 1, "git_identity": personal.checkout_identity(left)}))
    else:
        # Directory identity still matches but the repository is no longer usable.
        (root / ".git" / "HEAD").rename(root / ".git" / "saved-head")
    before = _snapshot(root, slot.parent, left, a)
    with pytest.raises(RuntimeError):
        personal.verify_detached_git_slot(target, slot)
    with pytest.raises(RuntimeError):
        row.detached_recovery()
    assert row.recovery_state == "原绑定不可用"
    assert original.slot == slot and (slot / "detached").exists()
    assert _snapshot(root, slot.parent, left, a) == before


def test_pre_git_slot_keeps_old_lookup(pair: tuple[Path, Path, Path, Path]) -> None:
    left, _, _, _ = pair
    root = left.parent / "pre-git"
    root.mkdir()
    slot = personal.register_personal_workspace(root)
    personal.detach_personal_root(root, slot)
    _git(root, "init", "-q", "--template=")
    row = center_project_for_path(root)
    assert row and not personal.rebound_git_identity(slot)
    before = _snapshot(root, slot)
    with patch.object(conversion, "preview_git_rebind", wraps=conversion.preview_git_rebind) as pre_git:
        state = row.recovery_state
    pre_git.assert_called_once_with(root)
    assert state == ("原绑定不可用" if personal.has_git_boundary(root.parent) else "原登记待恢复")
    assert _snapshot(root, slot) == before


def test_team_marker_blocks_direct_binding(pair: tuple[Path, Path, Path, Path]) -> None:
    _, _, root, slot = pair
    row = center_project_for_path(root)
    assert row
    marker = root / personal.TEAM_REGISTRY
    marker.parent.mkdir()
    marker.write_text('{"schema_version":"workspace-registry.v1","projects":[]}', encoding="utf-8")
    before = _snapshot(root, slot.parent)
    with pytest.raises(personal.PersonalWorkspaceError, match="团队工程名册"):
        row.detached_recovery()
    assert _snapshot(root, slot.parent) == before
