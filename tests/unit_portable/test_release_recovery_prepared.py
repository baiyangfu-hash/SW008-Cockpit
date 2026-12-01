"""Recover the original approved books when the process stopped just before build."""

import json
from types import SimpleNamespace

import pytest

from auto_pm.application.core import release_deploy_check as check
from auto_pm.application.core.release_ledger import DeployPlan
from auto_pm.application.core.release_ops import pointer_fingerprints
from auto_pm.domain.change.change_service import ChangeService


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    commit = "abcdef1" + "0" * 33
    new, old, older = "1.3-abcdef1", "1.2-aaaaaaa", "1.1-bbbbbbb"
    base = tmp_path / check.CONTAINER
    write(
        base / "deployment_manifest.json",
        {"releases": {old: {"source_commit": "a" * 40}, older: {"source_commit": "b" * 40}}},
    )
    write(base / "active_release.json", {"release_id": old})
    write(base / "previous_release.json", {"release_id": older})
    paths = tuple(
        (check.CONTAINER / name).as_posix()
        for name in (
            "deployment_manifest.json",
            "active_release.json",
            "previous_release.json",
            f"releases/{new}",
        )
    )
    evidence = tmp_path / ".auto-pm" / "reports" / f"{check.EVIDENCE_PREFIX}{new}"
    plan = DeployPlan(
        new,
        old,
        commit,
        "user-confirmation:synthetic-20261231",
        "合成负责人",
        paths,
        tmp_path / ".auto-pm" / "worktrees" / f"deploy-{new}",
        evidence,
    )
    change_id = "CHG-SCPT-2099-642"
    state = {
        "release": new,
        "commit": commit,
        "old_release": old,
        "original_previous_release": older,
        "confirmation": plan.confirm_ref,
        "approver": plan.approver,
        "change_id": change_id,
        "decision_id": plan.decision_id,
        "backup": str(evidence / "pointer_backup_original"),
    }
    hashes = pointer_fingerprints(tmp_path)
    for slot in ("active", "previous"):
        state[f"original_{slot}_sha256"] = hashes[f"{slot}_release.json"]
    write(plan.state_file, state)
    decision = {
        "project_id": "SW-2026-008",
        "decision_id": plan.decision_id,
        "change_id": change_id,
        "approver": plan.approver,
        "decision_conclusion": "approved",
        "approved_files": paths,
    }
    write(tmp_path / ".auto-pm" / "decisions" / f"{plan.decision_id}.json", decision)
    change = SimpleNamespace(
        change_number=change_id,
        project_id="SW-2026-008",
        status="implementing",
        references=f"RELEASE={new};COMMIT={commit};PREVIOUS={old};{plan.confirm_ref}",
    )
    monkeypatch.setattr(ChangeService, "get_change_request", lambda self, *args, **kwargs: change)
    work = SimpleNamespace(
        work_id=plan.work_id,
        state="IN_PROGRESS",
        authorization_ref=plan.decision_id,
        owner=plan.owner,
        subject_project_id="SW-2026-008",
        read_only=False,
        scope_paths=paths,
    )
    run = SimpleNamespace(
        run_id=plan.run_id,
        state="RUNNING",
        executor_id=plan.owner,
        work_id=plan.work_id,
        owned_paths=paths,
        worktree_path=str(plan.station),
    )
    store = SimpleNamespace(
        get_work=lambda key: work if key == plan.work_id else None,
        find_run=lambda key: run if key == plan.run_id else None,
        latest_checkpoint=lambda key: None,
        close_read_snapshot=lambda: None,
    )
    monkeypatch.setattr(check, "ContinuityStore", lambda root: store)
    return plan, state, change, run, store


def slot(root, plan):
    report = check.Preflight(commit=plan.commit, release_id=plan.release_id)
    check.check_release_slot(root, report)
    return report


def test_open_books_before_install_are_verified_without_writing(tmp_path, prepared):
    plan, state, *_ = prepared
    before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    report = slot(tmp_path, plan)
    assert report.ok and report.resume_phase == "prepared"
    assert not report.resume_after_switch
    assert (report.resume_confirmation, report.resume_change_id, report.resume_backup) == (
        plan.confirm_ref,
        state["change_id"],
        state["backup"],
    )
    assert before == {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}


@pytest.mark.parametrize(
    "damage", ["run owner", "checkpoint", "approval", "pointer", "backup", "receipt", "payload"]
)
def test_unproved_prepared_attempt_is_refused(tmp_path, prepared, damage):
    plan, state, change, run, store = prepared
    if damage == "run owner":
        run.executor_id = "另一个实施人"
    elif damage == "checkpoint":
        store.latest_checkpoint = lambda key: SimpleNamespace(checkpoint_id="other", run_id=key)
    elif damage == "approval":
        change.references = change.references.replace(plan.confirm_ref, "other")
    elif damage == "pointer":
        write(
            tmp_path / check.CONTAINER / "active_release.json",
            {"release_id": plan.old_release, "changed": True},
        )
    elif damage == "backup":
        (plan.evidence_dir / "pointer_backup_original").mkdir()
    elif damage == "receipt":
        write(plan.evidence_dir / "receipt.json", {})
    else:
        (tmp_path / check.CONTAINER / "releases" / plan.release_id).mkdir(parents=True)
    report = slot(tmp_path, plan)
    assert not report.ok and not report.resume_from and not report.resume_phase


def test_fresh_slot_still_requires_no_preexisting_books(tmp_path, prepared):
    plan, *_ = prepared
    plan.state_file.unlink()
    report = slot(tmp_path, plan)
    assert report.ok and not report.resume_from and not report.resume_phase


@pytest.mark.parametrize(
    "phase,work_state,run_state,change_state,has_checkpoint,ok",
    [
        ("before_switch", "IN_PROGRESS", "RUNNING", "implementing", False, True),
        ("before_switch", "CLOSED", "SUCCEEDED", "completed", True, False),
        ("partial_switch", "IN_PROGRESS", "RUNNING", "implementing", False, True),
        ("partial_switch", "IN_PROGRESS", "VERIFYING", "implementing", True, False),
        ("switched", "IN_PROGRESS", "RUNNING", "implementing", False, True),
        ("switched", "IN_PROGRESS", "VERIFYING", "implementing", False, False),
        ("switched", "VERIFYING", "VERIFYING", "implementing", True, False),
        ("switched", "VERIFYING", "SUCCEEDED", "implementing", True, True),
        ("switched", "VERIFYING", "SUCCEEDED", "accepting", True, False),
        ("switched", "CLOSED", "SUCCEEDED", "completed", True, True),
    ],
)
def test_candidate_status_only_recognizes_original_closure_order(
    tmp_path, prepared, monkeypatch, phase, work_state, run_state, change_state, has_checkpoint, ok
):
    import hashlib

    from auto_pm.application.core import release_ops

    plan, _, change, run, store = prepared
    container = tmp_path / check.CONTAINER
    manifest = container / "deployment_manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    entry = {"source_commit": plan.commit}
    data["releases"][plan.release_id] = entry
    write(manifest, data)
    (container / "releases" / plan.release_id).mkdir(parents=True)
    change.status = change_state
    store.get_work(plan.work_id).state = work_state
    run.state = run_state
    if has_checkpoint:
        entry_sha = hashlib.sha256(
            json.dumps(entry, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        store.latest_checkpoint = lambda key: SimpleNamespace(
            checkpoint_id=plan.checkpoint_id,
            run_id=key,
            evidence=[
                f"release={plan.release_id} commit={plan.commit} manifest_entry_sha256={entry_sha}",
                "post_checks sha256=" + "a" * 64,
                "confirmation " + plan.confirm_ref,
            ],
        )
    monkeypatch.setattr(release_ops, "switch_phase", lambda *args, **kwargs: phase)
    report = check.Preflight(commit=plan.commit, release_id=plan.release_id)
    check.check_release_slot(tmp_path, report, verify_trees=False)
    assert report.ok is ok
