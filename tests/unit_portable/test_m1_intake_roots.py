"""Drive the installed inbox and triage against synthetic checkouts and their private ledgers."""
import hashlib
import json
import subprocess
import uuid

import pytest
from click.testing import CliRunner

from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.planning_change_service import planning_changes
from auto_pm.application.core.pm_intake_service import PmIntakeError, PmIntakeService
from auto_pm.domain.change.change_service import ChangeService
from auto_pm.infrastructure.intake_store import IntakeStore
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui.cli.__main__ import cli

A = "SW-2099-903"
B = "SW-2099-904"


def git(directory, *args):
    return subprocess.run(
        ["git", "-C", str(directory), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def invoke(selected, control, *args, refusal=""):
    result = CliRunner().invoke(cli, ["-w", str(selected), "--control-root", str(control), "pm", *args])
    if refusal:
        assert result.exit_code != 0 and refusal in result.output, (result.output, result.exception)
        return None
    assert result.exit_code == 0, (result.output, result.exception)
    # Click <8.2 mixes notices on stderr with the JSON response.
    return json.loads(result.output[result.output.index("{"):])


def add(selected, control, pid, request, *evidence, refusal="", note=""):
    return invoke(
        selected, control, "inbox", "add", "--project-id", pid, "--request-id", request, "--title", request,
        "--kind", "iteration", "--original-words", "Synthetic request", "--affects", "local fixture",
        "--duplicate-check", "checked inbox", "--disposition", "after_current", "--rationale", "finish current work",
        "--alternative", "defer", "--cost-risk", "fixture only",
        *(["--from-note", note] if note else []),
        *[arg for entry in evidence for arg in ("--evidence", entry)],
        refusal=refusal,
    )


@pytest.fixture
def studio(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(profile))
    root = tmp_path / "primary"
    entries = []
    for pid in (A, B):
        project = root / pid
        project.mkdir(parents=True)
        (project / ".copier-answers.yml").write_text(json.dumps({
            "project_id": pid, "project_name": pid, "stack": "python", "business_line": "SW",
        }), encoding="utf-8")
        (project / "sample.txt").write_text(pid, encoding="utf-8")
        entries.append(dict(project_id=pid, project_root=pid, development_root=pid))
    registry = root / REGISTRY
    registry.parent.mkdir()
    registry.write_text(json.dumps({"schema_version": "workspace-registry.v1", "projects": entries}), encoding="utf-8")
    git(root, "init", "-b", "main")
    git(root, "add", ".")
    git(root, "commit", "-m", "Synthetic workspace")
    slot = register_personal_workspace(root)
    return root, slot


def test_cli_linked_checkout_uses_its_registered_project_and_one_private_inbox(studio, tmp_path):
    root, slot = studio
    station = tmp_path / "station"
    git(root, "worktree", "add", "--detach", str(station), "HEAD")
    (station / A / "station-only.txt").write_text("A", encoding="utf-8")
    (root / A / "primary-only.txt").write_text("primary", encoding="utf-8")
    record = invoke(station, root, "inbox", "note", "--project-id", A, "--request-id", "REQ-RAW",
                    "--title", "Raw", "--original-words", "Synthetic request")
    item = add(station, root, A, "REQ-FILED", "file:station-only.txt", "file:sample.txt",
               note=record["note"]["note_id"])["item"]
    assert item["project_id"] == A
    assert invoke(root, root, "triage", A, "--json")["decide_now"][0]["item_id"] == item["item_id"]
    assert invoke(station, root, "inbox", "list", "--project-id", B)["items"] == []
    add(station, root, A, "REQ-BAD", "file:primary-only.txt", refusal="登记工程内没有")
    assert (slot / ".auto-pm" / "continuity.db").is_file()
    assert all(not (d / ".auto-pm" / "continuity.db").exists() for d in (station, root, root / A, root / B))


def test_sibling_file_debt_row_and_commit_cannot_supply_project_evidence(studio):
    root, _ = studio
    debt_id = "TD-SW904-001"
    for pid, row in ((A, "TD-SW903-001"), (B, debt_id)):
        directory = root / pid / "04_监控" / "02_整改项"
        directory.mkdir(parents=True)
        (directory / "rows.md").write_text(f"| {row} | synthetic |", encoding="utf-8")
    (root / A / "sample.txt").unlink()
    git(root, "add", B)
    git(root, "commit", "-m", "Touch only the sibling")
    sibling_commit = git(root, "rev-parse", "HEAD")
    add(root, root, A, "REQ-WRONG-FILE", "file:sample.txt", refusal="登记工程内没有")
    add(root, root, A, "REQ-WRONG-ROW", "ledger:" + debt_id, refusal="没有此台账行")
    add(root, root, A, "REQ-WRONG-COMMIT", "commit:" + sibling_commit, refusal="没有涉及登记工程")
    item = add(root, root, B, "REQ-CORRECT", f"file:{B}/sample.txt", "ledger:" + debt_id, "commit:" + sibling_commit)
    assert item["item"]["project_id"] == B
    assert invoke(root, root, "inbox", "list", "--project-id", A)["items"] == []


def test_change_evidence_is_scoped_and_namesakes_require_an_explicit_source(studio):
    root, _ = studio
    shared = ChangeService(str(root))
    reference = shared.create_change_request(B, "SCPT", "DEF", ["MODULE"], "fixture", "B change", "test")
    cite = "chg:" + reference.change_number
    add(root, root, A, "REQ-WRONG-CHANGE", cite, refusal="没有相符的变更单")
    add(root, root, B, "REQ-SHARED", cite)
    planning_changes(root).create_change_request(B, "SCPT", "DEF", ["MODULE"], "fixture", "private", "test",
                                                 change_number=reference.change_number)
    add(root, root, B, "REQ-AMBIGUOUS", cite, refusal="有多份")


def test_two_clones_with_same_projects_reject_crossed_roots_and_keep_separate_ledgers(studio, tmp_path):
    root, a_slot = studio
    other = tmp_path / "second"
    git(root, "clone", str(root), str(other))
    b_slot = register_personal_workspace(other)
    with pytest.raises(PmIntakeError, match="账本与指定控制根不一致"):
        PmIntakeService(root, store=IntakeStore(other))
    for owner, note in ((root, "First studio"), (other, "Second studio")):
        invoke(owner, owner, "inbox", "note", "--project-id", A, "--request-id", "REQ-SAME",
               "--title", note, "--original-words", note)
    add(other, root, A, "REQ-CROSSED", "file:sample.txt", refusal="无法核实分诊所属工程")
    invoke(other, root, "triage", A, "--json", refusal="无法核实分诊所属工程")
    for owner, note in ((root, "First studio"), (other, "Second studio")):
        inbox = invoke(owner, owner, "inbox", "list", "--project-id", A)
        assert [entry["original_words"] for entry in inbox["notes"]] == [note]
        assert inbox["items"] == []
    assert a_slot != b_slot
    assert all((slot / ".auto-pm" / "continuity.db").is_file() for slot in (a_slot, b_slot))


def test_preexisting_detached_ledger_remains_read_only(studio, tmp_path):
    template, _ = studio
    root = tmp_path / "legacy"
    git(template, "clone", str(template), str(root))
    record = invoke(root, root, "inbox", "note", "--project-id", A, "--request-id", "REQ-LEGACY",
                    "--title", "Existing note", "--original-words", "Keep this note")
    # Model an existing supported legacy binding on this disposable checkout, with the application closed.
    local = root / ".auto-pm" / "continuity.db"
    identity = str(uuid.uuid4())
    external = tmp_path / identity
    external.mkdir()
    detached = external / "continuity.db"
    local.rename(detached)
    (external / "workspace-identity.json").write_text(json.dumps({
        "workspace_id": identity, "workspace_root": str(root.resolve()),
    }), encoding="utf-8")
    (local.parent / "ledger-binding.json").write_text(json.dumps({
        "workspace_id": identity, "state_root": str(external.resolve()),
    }), encoding="utf-8")
    before = hashlib.sha256(detached.read_bytes()).digest()
    inbox = invoke(root, root, "inbox", "list", "--project-id", A)
    assert inbox["notes"][0]["note_id"] == record["note"]["note_id"]
    invoke(root, root, "inbox", "note", "--project-id", A, "--request-id", "REQ-SECOND",
           "--title", "Second", "--original-words", "Synthetic", refusal="仅可读取")
    assert before == hashlib.sha256(detached.read_bytes()).digest()
    assert not local.exists()
