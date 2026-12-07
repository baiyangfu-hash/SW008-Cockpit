"""A shared norm with unchanged registry metadata must still match the owner-approved bytes."""

import hashlib
import json
import os
import subprocess
from pathlib import Path

import pytest

from auto_pm.application.core.agent_desk import AgentDeskService
from auto_pm.application.core.agent_registry import AgentRegistryService
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.desk_access import DeskCredentialStore
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.mission_switch_service import MissionSwitchError, MissionSwitchService
from auto_pm.application.core.pm_cockpit_service import PmCockpitService
from auto_pm.application.core.pm_facade_service import PmFacadeError, PmFacadeService
from auto_pm.contracts.intake import IntakeClassification
from auto_pm.contracts.plan_checklist import PlanChecklist, parse_acceptance_check
from auto_pm.contracts.pm_facade import (
    PlanningDraft,
    PlanningExecutionGrant,
    PlanningScopeCard,
    PmIntent,
)
from auto_pm.domain.spec.core.vault import SpecVaultError, bind_spec_vault
from auto_pm.infrastructure.continuity_store import ContinuityStore


def test_old_card_replays_original_json_and_plan_hash():
    grant = PlanningExecutionGrant(adapter="codex", approved_model="previous")
    draft = PlanningDraft.from_intent(PmIntent(request_id="REQ-OLD", subject_project_id="SW-2099-086",
                                     objective="Legacy", acceptance_criteria=("Review",)))
    card = PlanningScopeCard.from_draft(draft, change_id="CHG-SCPT-2099-007", scope_paths=("old.txt",),
        risks=("old risk",), non_goals=("no deployment",), spec_sources=(("V1", "S.md", "1.0"),), execution_grant=grant)
    legacy_payload = {"request_id": "REQ-OLD", "subject_project_id": "SW-2099-086", "change_id": "CHG-SCPT-2099-007",
                      "scope_paths": ["old.txt"], "acceptance_criteria": ["Review"], "risks": ["old risk"],
                      "non_goals": ["no deployment"], "spec_sources": [["V1", "S.md", "1.0"]],
                      "execution_grant": {"adapter": "codex", "approved_model": "previous",
                                          "required_worktree_mode": "ISOLATED", "declared_dirty_paths": []}}
    raw = json.dumps(legacy_payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    assert card.plan_hash == hashlib.sha256(raw).hexdigest()
    assert card.model_dump(mode="json") == dict(legacy_payload, schema_version="planning-scope-card.v1",
                                                executable=False, plan_hash=card.plan_hash)


def test_approved_bytes_guard_issue_focus_claim_submit_and_independent_verification(tmp_path, monkeypatch):
    root, vault = tmp_path / "studio", tmp_path / "shared library"
    root.mkdir()
    vault.mkdir()
    for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(tmp_path / "profile"))
    for key in tuple(os.environ):
        if key.startswith("CODEX_") or key in (*AGENT_MARKERS, "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
            monkeypatch.delenv(key, raising=False)
    pid, request_id, pin = "SW-2099-081", "REQ-SPEC-081", "synthetic-owner-proof-081"
    project = root / (pid + "_Drawing")
    project.mkdir()
    rel = project.name + "/drawing.txt"
    (root / rel).write_bytes(b"draft\n")
    (project / ".copier-answers.yml").write_text(
        f"project_id: {pid}\nproject_name: Drawing\nstack: python\nbusiness_line: SW\n")
    (project / "pyproject.toml").write_text('[project]\nname="drawing"\nversion="0.0.1"\n')
    governance = root / "SYS-2026-001_WorkspaceGovernance"
    governance.mkdir()
    (governance / "workspace_registry.json").write_text(json.dumps({"schema_version": "workspace-registry.v1",
        "projects": [{"project_id": pid, "project_root": project.name, "development_root": project.name}]}))
    (root / ".gitignore").write_text(".auto-pm/\n__pycache__/\n.pytest_cache/\n")
    ApprovalProofService(root).write_working_keys([make_key("Synthetic owner", pin, n=1024)])
    for args in (("init", "-q"), ("add", "."), ("-c", "user.name=Synthetic", "-c", "user.email=test@example.invalid",
                                               "commit", "-qm", "synthetic governance")):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)
    spec = vault / "guide.md"
    # The decoded text is identical after removing the BOM; the original bytes differ.
    original = b"\xef\xbb\xbf---\r\nspec_id: SYN\r\nversion: 1.0\r\n---\r\nSynthetic drawing guide.\r\n"
    changed = original[3:]
    spec.write_bytes(original)
    (vault / "spec_registry.json").write_text(json.dumps({"specs": {"SYN": {"domain": "python", "lifecycle": "active",
                                                                      "version": "1.0", "canonical_path": "guide.md"}}}))
    bind_spec_vault(vault)
    store = ContinuityStore(root)
    store.initialize("2099-01-01T00:00:00Z", "synthetic")
    AgentRegistryService(root).register("gemini")
    secret_file = tmp_path / "desk.key"
    DeskCredentialStore(root).issue_to_file("gemini", pin=pin, destination=secret_file)
    facade = PmFacadeService(root)
    intent = PmIntent(request_id=request_id, subject_project_id=pid, objective="Edit the drawing",
                      acceptance_criteria=("The drawing is checked",))
    terms = dict(scope_paths=(rel,), risks=("drawing conflict",), non_goals=("no deployment",),
        classification=IntakeClassification(kind="BUG", domain="SCPT", impact_scope=("MODULE",)),
        execution_grant=PlanningExecutionGrant(adapter="manual", approved_model="manual", allowed_providers=("gemini",),
            declared_dirty_paths=(rel,), plan_checklist=PlanChecklist(original_request=intent.objective, safety_circuit="否",
                rollback="restore the drawing", acceptance_checks=(parse_acceptance_check("git diff --check => 0"),))))
    old = facade.create_planning_scope_card(intent, **terms)
    expected = (("SYN", hashlib.sha256(original).hexdigest()),)
    assert old.spec_content_sha256 == expected
    pending = PmCockpitService(root).snapshot().pending_cards[0]
    assert (pending.plan_hash, pending.spec_content_sha256) == (old.plan_hash, expected)
    def approve(card):
        return facade.approve_pending_planning_scope_card(request_id, expected_plan_hash=card.plan_hash,
                                                         approver="", approval_evidence_ref="", approval_pin=pin)
    spec.write_bytes(changed)
    with pytest.raises(PmFacadeError, match="规范原文"):
        approve(old)
    assert not store.list_missions(pid) and not store.list_planning_drafts(pid)[0].approved
    # A caller cannot make up a digest and rehash a scope card to authorize stale bytes.
    forged = old.model_copy(update={"spec_content_sha256": (("SYN", "0" * 64),)})
    forged = forged.model_copy(update={"plan_hash": forged.recompute_plan_hash()})
    with pytest.raises(PmFacadeError, match="规范原文"):
        facade.approve_planning_scope_card(forged, expected_plan_hash=forged.plan_hash,
                                          approver="", approval_evidence_ref="", approval_pin=pin)
    new = facade.create_planning_scope_card(intent, **terms)
    assert new.plan_hash != old.plan_hash and new.spec_sources == old.spec_sources
    signed = approve(new)
    def focus():
        return MissionSwitchService(root).switch(project_id=pid, to_mission_id=signed.mission_id, as_owner="",
            approval_evidence_ref="", approval_pin=pin, reason="Work on drawing", summary="Prior drawing saved")
    spec.write_bytes(original)
    with pytest.raises(MissionSwitchError, match="规范原文"):
        focus()
    assert store.get_mission(signed.mission_id).state.value == "AWAITING_APPROVAL"
    spec.write_bytes(changed)
    focus()
    monkeypatch.setenv("AUTO_PM_AGENT", "gemini")
    monkeypatch.setenv("AUTO_PM_DESK_CREDENTIAL_FILE", str(secret_file))
    def desk(action):
        return AgentDeskService(root).act(action, project_id=pid, request_id=request_id)
    spec.write_bytes(original)
    with pytest.raises(SpecVaultError, match="规范原文"):
        desk("claim")
    assert not store.list_runs(signed.work_id, include_terminal=True)
    spec.write_bytes(changed)
    received = desk("claim")
    assert received["specifications"][0]["sha256"] == hashlib.sha256(changed).hexdigest()
    (Path(received["workstation"]) / rel).write_bytes(b"done\n")
    spec.write_bytes(original)
    with pytest.raises(SpecVaultError, match="规范原文"):
        desk("submit")
    assert store.get_run(received["run_id"]).state.value == "RUNNING"
    with pytest.raises(PmFacadeError, match="规范原文"):
        facade.verify_for_acceptance(signed.mission_id, lease_token="unused")
    spec.write_bytes(changed)
    assert desk("submit")["next_action"] == "AWAIT_HUMAN_ACCEPTANCE"
    spec.write_bytes(original)
    token = store.get_lease(received["run_id"]).lease_token
    with pytest.raises(PmFacadeError, match="规范原文"):
        facade.verify_for_acceptance(signed.mission_id, lease_token=token)
    monkeypatch.delenv("AUTO_PM_AGENT")
    cockpit = PmCockpitService(root)
    denied = cockpit.evidence(pid)
    assert denied.resume.user_action != "CONFIRM_ACCEPTANCE"
    assert "规范原文" in denied.evidence_currency_reason
    denied_home = cockpit.snapshot().projects[0]
    assert denied_home.blocked and denied_home.user_action == "REVIEW_ESCALATION"
    assert denied_home.next_user_action == denied.evidence_currency_reason == facade.acceptance_gate_reason(signed.mission_id)
    with pytest.raises(PmFacadeError, match="规范原文"):
        facade.accept(signed.mission_id, approval_pin=pin)
    assert store.get_mission(signed.mission_id).state.value == "ACCEPTANCE_PENDING"
    spec.write_bytes(changed)
    ready = cockpit.evidence(pid)
    assert ready.resume.user_action == "CONFIRM_ACCEPTANCE"
    assert ready.evidence_currency_reason == facade.acceptance_gate_reason(signed.mission_id) == ""
    ready_home = cockpit.snapshot().projects[0]
    assert not ready_home.blocked and ready_home.user_action == "CONFIRM_ACCEPTANCE" and ready_home.acceptance_pin_required
