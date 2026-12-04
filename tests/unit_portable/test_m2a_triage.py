"""One recorded utterance survives routing, human review and hand-off without activating a second task."""

import hashlib
import json
import subprocess

import pytest
from click.testing import CliRunner

from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.daily_triage_service import DailyTriageService
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.pm_intake_service import PmIntakeError, PmIntakeService
from auto_pm.contracts.intake import IntakeItem
from auto_pm.infrastructure.continuity_store import ContinuityStoreError
from auto_pm.infrastructure.intake_store import IntakeStore
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui.cli.__main__ import cli

A, B = "SW-2099-011", "SW-2099-012"
PIN = "synthetic-lab-only-441"


def git(root, *args):
    subprocess.run(["git", "-C", str(root), "-c", "user.name=Test owner",
                    "-c", "user.email=synthetic@example.invalid", *args], capture_output=True, check=True)


@pytest.fixture
def office(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    for key in ("HOME", "USERPROFILE", "XDG_DATA_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(profile))
    for key in (*AGENT_MARKERS, "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
        monkeypatch.delenv(key, raising=False)
    root = tmp_path / "test-office"
    root.mkdir()
    git(root, "init", "-q")
    proof = ApprovalProofService(root)
    proof.write_working_keys([make_key("Test owner", PIN, n=1024)])
    entries = []
    for project_id in (A, B):
        child = root / project_id
        child.mkdir()
        (child / ".copier-answers.yml").write_text(json.dumps({
            "project_id": project_id, "project_name": "demo", "stack": "python", "business_line": "SW",
        }), encoding="utf-8")
        (child / "drawing.txt").write_text(f"dummy file for {project_id}", encoding="utf-8")
        entries.append(dict(project_id=project_id, project_root=project_id, development_root=project_id))
    registry = root / REGISTRY
    registry.parent.mkdir(exist_ok=True)
    registry.write_text(json.dumps({"schema_version":"workspace-registry.v1","projects":entries}), encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "Synthetic registrations and examples")
    register_personal_workspace(root)
    return root, DailyTriageService(root)


def test_confirmed_request_prefills_same_identity_and_checks_evidence(office):
    root, desk = office
    words = "  整理样例的说明。\n请保留这行。  "
    raw = desk.record(A, words, request_id="REQ-2099-TWO")
    assert raw == desk.record(A, words, request_id="REQ-2099-TWO")
    assert raw["original_words"] == words
    (root / A / "drawing.txt").unlink()
    with pytest.raises(PmIntakeError, match="登记工程内没有"):
        desk.propose(A, raw["note_id"], files=["drawing.txt"])
    assert desk.queue(A)["notes"] == [raw]
    (root / A / "drawing.txt").write_text("synthetic restored file", encoding="utf-8")
    options = dict(files=["drawing.txt"], acceptance=["说明可读回"])
    item = desk.propose(A, raw["note_id"], **options)
    assert item == desk.propose(A, raw["note_id"], **options)
    with pytest.raises(PmIntakeError):
        desk.propose(A, raw["note_id"], **{**options, "route":"LOG"})
    assert item["status"] == "PROPOSED" and not desk.queue(A)["notes"]
    with pytest.raises(PmIntakeError):
        desk.prefill(A, item["item_id"])
    with pytest.raises(PmIntakeError):
        desk.decide(B, item["item_id"], item["ticket_hash"], pin=PIN)
    confirmed = desk.decide(A, item["item_id"], item["ticket_hash"], pin=PIN)
    assert confirmed["status"] == "CONFIRMED"
    assert desk.decide(A, item["item_id"], item["ticket_hash"], pin=PIN) == confirmed
    template = desk.prefill(A, item["item_id"])
    assert template["request_id"] == item["request_id"] == raw["request_id"]
    assert template["original_words"] == words and template["acceptance_criteria"] == options["acceptance"]
    assert template["scope"] == template["declared"] == [A + "/drawing.txt"]
    assert template["missing"] and template["spec_problem"] and not template["spec_sources"]
    assert {m[0] for m in template["missing"]} == {"④", "⑤", "⑥", "⑦"}
    assert template["safety_circuit"] == "" and not desk.queue(A)["focus"] and not desk.queue(B)["items"]
    cli_result = CliRunner().invoke(cli, ["-w", str(root), "pm", "triage", A, "--prefill", item["item_id"]])
    assert cli_result.exit_code == 0, cli_result.output
    assert json.loads(cli_result.output[cli_result.output.index("{"):])["handoff"] == template["handoff"]
    with pytest.raises(ContinuityStoreError, match="沿用原"):
        IntakeStore(root).resolve_planning_classification("OTHER", A, None, item["item_id"])
    assert IntakeStore(root).resolve_planning_classification(item["request_id"], A, None)[1] == item["item_id"]


@pytest.mark.parametrize("route", ["DISCUSSION", "LOG", "CARD"])
def test_lightweight_endpoint_stays_timestamped_private_and_cannot_be_planned(office, route):
    root, desk = office
    raw = desk.record(A, f"记录 {route}", request_id=f"REQ-{route}")
    item = desk.propose(A, raw["note_id"], route=route)
    filed = desk.decide(A, item["item_id"], item["ticket_hash"], pin=PIN)
    assert filed["status"] == "FILED" and filed["decided_at"] and filed["route"] == route
    assert desk.queue(A)["items"] == [filed]
    with pytest.raises(PmIntakeError):
        desk.prefill(A, item["item_id"])
    with pytest.raises(ContinuityStoreError):
        IntakeStore(root).resolve_planning_classification(f"REQ-{route}", A, None, item["item_id"])


def test_daily_ticket_requires_bound_owner_even_via_existing_inbox(office, monkeypatch):
    root, desk = office
    raw = desk.record(A, "核对测试文件", request_id="REQ-SEC")
    item = desk.propose(A, raw["note_id"])
    inbox = PmIntakeService(root)
    params = dict(approver="Test owner", approval_evidence_ref="user-confirmation:written-reference")
    with pytest.raises(PmIntakeError):
        inbox.confirm(item["item_id"], ticket_hash=item["ticket_hash"], **params)
    with pytest.raises(PmIntakeError):
        desk.decide(A, item["item_id"], "0"*64, pin=PIN)
    args = ["-w", str(root), "pm", "inbox", "confirm", item["item_id"], "--ticket-hash", item["ticket_hash"],
            "--approver", "Test owner", "--approval-evidence-ref", "user-confirmation:written-reference"]
    result = CliRunner().invoke(cli, args)
    assert result.exit_code != 0 and "Test owner" != inbox.get(item["item_id"]).decided_by
    monkeypatch.setenv("AUTO_PM_AGENT", "Gemini")
    with pytest.raises(PmIntakeError, match="Agent"):
        desk.decide(A, item["item_id"], item["ticket_hash"], pin=PIN)
    assert inbox.get(item["item_id"]).status.value == "PROPOSED"
    monkeypatch.delenv("AUTO_PM_AGENT")
    rejected = desk.decide(A, item["item_id"], item["ticket_hash"], pin=PIN, reject=True)
    assert rejected["status"] == "REJECTED"


def test_legacy_ticket_content_hash_survives_optional_daily_routing(office):
    root, desk = office
    raw = desk.record(A, "旧版分诊编号", request_id="REQ-OLD")
    item = desk.propose(A, raw["note_id"])
    stored = IntakeStore(root).get_item(item["item_id"])
    old_ticket = stored.ticket.model_dump(mode="json", exclude={"daily"})
    old_hash = hashlib.sha256(json.dumps({
        "project_id":A,"title":stored.title,"classification":stored.classification.model_dump(mode="json"),
        "ticket":old_ticket,
    }, ensure_ascii=False, separators=(",",":"), sort_keys=True).encode()).hexdigest()
    row = stored.model_dump(mode="json")
    assert IntakeItem.model_validate({**row, "ticket":old_ticket, "ticket_hash":old_hash}).ticket_hash == old_hash
