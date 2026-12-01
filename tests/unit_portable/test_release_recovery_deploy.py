from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from auto_pm.application.core import release_deploy as deploy
from auto_pm.application.core import release_deploy_check as check
from auto_pm.application.core import release_ops as ops
from auto_pm.application.core import release_wiring as wiring
from auto_pm.application.core.release_ledger import DeployPlan
from auto_pm.domain.change.generator import ChgGenerator
from auto_pm.domain.models.change import ChangeRequest

CONFIRM = "user-confirmation:2099-release-01"
CHG = "CHG-SCPT-2099-001"


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from release_recovery_fixture import create_fixture, write_json

    root = tmp_path / "控制根"
    data = create_fixture(root)
    commit, release, old = data["commit"], data["release"], data["old"]
    monkeypatch.setattr(
        check, "_read_release_books", lambda *_: ("IN_PROGRESS", "RUNNING", None), raising=False
    )
    original = ops.pointer_fingerprints(root)
    ops.build(root, root, commit)
    evidence = root / ".auto-pm" / "reports" / f"{check.EVIDENCE_PREFIX}{release}"
    backup = evidence / "pointer_backup_20990101"
    paths = tuple(
        (check.CONTAINER / name).as_posix()
        for name in (
            "deployment_manifest.json",
            "active_release.json",
            "previous_release.json",
            f"releases/{release}",
        )
    )
    plan = DeployPlan(release, old, commit, CONFIRM, "合成用户", paths, root / "工位", evidence)
    state = dict(
        release=release,
        commit=commit,
        old_release=old,
        original_previous_release=data["older"],
        original_active_sha256=original[ops.ACTIVE],
        original_previous_sha256=original[ops.PREVIOUS],
        approver=plan.approver,
        change_id=CHG,
        decision_id=plan.decision_id,
        confirmation=CONFIRM,
        backup=str(backup),
    )
    write_json(evidence / "state.json", state)
    decision = root / ".auto-pm" / "decisions" / f"{plan.decision_id}.json"
    write_json(
        decision,
        dict(
            decision_id=plan.decision_id,
            change_id=CHG,
            project_id="SW-2026-008",
            decision_conclusion="approved",
            approver=plan.approver,
            approved_files=list(paths),
        ),
    )
    order = root / check.PROJECT_DIR / "04_监控/01_变更管理/01_变更单/CHG-SCPT" / f"{CHG}.md"
    order.parent.mkdir(parents=True, exist_ok=True)
    cr = ChangeRequest(
        change_number=CHG,
        project_id="SW-2026-008",
        domain="SCPT",
        business_nature="CFG",
        status="implementing",
        applicant=plan.approver,
        references=f"RELEASE={release}; COMMIT={commit}; PREVIOUS={old}; {CONFIRM}",
    )
    order.write_text(ChgGenerator().render(cr), encoding="utf-8")
    return root, plan, backup, original, decision, order


def observe(root, plan):
    report = check.Preflight(commit=plan.commit, release_id=plan.release_id)
    check.check_release_slot(root, report, verify_trees=False)
    return report


def test_recognizes_real_install_partial_pointer_switch_and_approved_resume(candidate, monkeypatch):
    root, plan, backup, pointers, decision, _order = candidate
    assert observe(root, plan).resume_phase == "installed"
    original_decision = decision.read_bytes()
    decision.write_text("{}", encoding="utf-8")
    assert not observe(root, plan).ok
    decision.write_bytes(original_decision)

    class Interruption(BaseException):
        pass

    write = ops._atomic_bytes

    def after_previous(path, content):
        if path == root / check.CONTAINER / ops.ACTIVE:
            raise Interruption
        write(path, content)

    def identity(_root):
        return {"configured_release_id": plan.release_id, "effective_release_id": plan.release_id}

    with monkeypatch.context() as patch:
        patch.setattr(ops, "_atomic_bytes", after_previous)
        with pytest.raises(Interruption):
            ops.switch(
                root,
                plan.release_id,
                plan.old_release,
                backup,
                identity,
                original_pointers=pointers,
                commit=plan.commit,
            )
    partial = observe(root, plan)
    assert partial.ok and partial.resume_phase == "partial_switch"
    assert partial.resume_from == plan.old_release and Path(partial.resume_backup) == backup
    snapshot = {p.name: p.read_bytes() for p in backup.iterdir()}
    ops.switch(
        root,
        plan.release_id,
        plan.old_release,
        backup,
        identity,
        original_pointers=pointers,
        commit=plan.commit,
    )
    done = observe(root, plan)
    assert done.ok and done.resume_phase == "switched" and done.resume_after_switch
    assert {p.name: p.read_bytes() for p in backup.iterdir()} == snapshot


def test_damaged_origin_or_closed_order_cannot_resume_before_switch(candidate):
    root, plan, _backup, _pointers, _decision, order = candidate
    state = json.loads(plan.state_file.read_text(encoding="utf-8"))
    original = plan.state_file.read_bytes()
    state["original_previous_sha256"] = "f" * 64
    plan.state_file.write_text(json.dumps(state), encoding="utf-8")
    assert not observe(root, plan).ok
    plan.state_file.write_bytes(original)
    order.write_text(
        order.read_text(encoding="utf-8").replace("| implementing |", "| completed |"),
        encoding="utf-8",
    )
    assert not observe(root, plan).ok


@pytest.mark.parametrize("automatic", [False, True])
def test_rollback_interruption_preserves_original_consent_boundary(
    candidate, monkeypatch, automatic
):
    root, plan, backup, pointers, _decision, _order = candidate

    def identity(_):
        current = ops.pointer_release(root / check.CONTAINER, ops.ACTIVE)
        return {"configured_release_id": current, "effective_release_id": current}

    ops.switch(
        root,
        plan.release_id,
        plan.old_release,
        backup,
        identity,
        original_pointers=pointers,
        commit=plan.commit,
    )
    original = deploy.update_deploy_state

    def stop_before_ack(path, **updates):
        if "rolled_back_with" in updates:
            raise KeyboardInterrupt
        return original(path, **updates)

    with monkeypatch.context() as patch:
        patch.setattr(deploy, "update_deploy_state", stop_before_ack)
        with pytest.raises(KeyboardInterrupt):
            if automatic:
                adapter = wiring.ReleaseOpsAdapter(
                    root, root, plan.commit, plan.release_id, identity
                )
                deploy._undo(
                    plan, adapter, backup, [], "synthetic failed self-check", ("identity",)
                )
            else:
                wiring.real_rollback(root, backup, identity=identity)
    assert ops.pointer_fingerprints(root) == pointers
    result = observe(root, plan)
    assert result.ok and result.resume_phase == "rolled_back"
    with pytest.raises(deploy.DeployError, match="新的确认引用"):
        deploy.require_new_confirmation(plan)
    wiring.real_rollback(root, backup, identity=identity)
    assert ops.pointer_fingerprints(root) == pointers


def test_manual_rollback_respects_active_deployment_lock(tmp_path):
    with wiring._deployment_lock(tmp_path), pytest.raises(deploy.DeployError, match="已有发布"):
        wiring.real_rollback(tmp_path, tmp_path / "unavailable")


def test_manual_rollback_recognizes_equivalent_recorded_path_and_keeps_its_spelling(candidate):
    root, plan, backup, pointers, _decision, _order = candidate

    def identity(_):
        active = ops.pointer_release(root / check.CONTAINER, ops.ACTIVE)
        return {"configured_release_id": active, "effective_release_id": active}

    ops.switch(
        root,
        plan.release_id,
        plan.old_release,
        backup,
        identity,
        original_pointers=pointers,
        commit=plan.commit,
    )
    alias = str(backup.parent / ".." / backup.parent.name / backup.name)
    assert alias != str(backup.resolve()) and backup.samefile(alias)
    deploy.update_deploy_state(plan.state_file, backup=alias)
    receipt = plan.evidence_dir / "receipt.json"
    original_receipt = json.dumps({"pointer_backup": alias}).encode()
    receipt.write_bytes(original_receipt)
    assert wiring.real_rollback(root, backup, identity=identity)["active"] == plan.old_release
    state = deploy.read_deploy_state(plan.state_file)
    assert state["rollback_intent"] == state["rolled_back_with"] == CONFIRM
    assert state["backup"] == state["rollback_backup"] == alias
    assert receipt.read_bytes() == original_receipt and ops.pointer_fingerprints(root) == pointers


@pytest.mark.parametrize("mismatch", ["copied_backup", "nested_backup", "release_id"])
def test_tracked_rollback_rejects_other_backup_or_release_before_mutation(candidate, mismatch):
    root, plan, backup, pointers, _decision, _order = candidate

    def identity(_):
        active = ops.pointer_release(root / check.CONTAINER, ops.ACTIVE)
        return {"configured_release_id": active, "effective_release_id": active}

    ops.switch(
        root,
        plan.release_id,
        plan.old_release,
        backup,
        identity,
        original_pointers=pointers,
        commit=plan.commit,
    )
    offered = backup
    if mismatch == "release_id":
        deploy.update_deploy_state(plan.state_file, release="different")
    else:
        offered = plan.evidence_dir / "foreign"
        if mismatch == "nested_backup":
            offered = offered / "nested"
        shutil.copytree(backup, offered)
    state = plan.state_file.read_bytes()
    active = ops.pointer_fingerprints(root)
    with pytest.raises(deploy.DeployError, match="核对"):
        wiring.real_rollback(root, offered, identity=identity)
    assert plan.state_file.read_bytes() == state and ops.pointer_fingerprints(root) == active
