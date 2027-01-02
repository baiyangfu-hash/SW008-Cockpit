"""Same local specification evidence in CLI and project center, aligned with Wave 2 adoption ledgers."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from auto_pm.application.core import project_specification as specs
from auto_pm.application.core.agent_onboard_service import AgentOnboardService
from auto_pm.application.core.pm_session_service import select_pm_session
from auto_pm.domain.spec.core.adoption_ledger import (
    AdoptionBinding,
    AdoptionHistoryEntry,
    PinnedSnapshot,
    SpecAdoptionLedger,
    ledger_file_path,
    save_adoption_ledger,
    snapshots_dir_path,
    write_immutable_snapshot,
)
from auto_pm.infrastructure.intake_store import IntakeStore
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui.cli.__main__ import cli
from auto_pm.ui.onboarding_wizard import read_business_number
from auto_pm.ui.personal_cockpit import _handoff_text, _specification_text
from tests.unit_portable.test_agent_onboard import (
    _bind_synthetic_spec_vault,
    _git,
    _snapshot_tree,
    _team_fixture_project,
)


@pytest.fixture
def library(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    user = tmp_path / "user"
    for variable in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(variable, str(user))
    return _bind_synthetic_spec_vault(tmp_path)


def _revise(library: Path) -> None:
    for name in ("PY-101.md", "spec_registry.json"):
        file = library / name
        file.write_bytes(file.read_bytes().replace(b"1.0", b"2.0"))


def _write_synthetic_adoption(
    project_root: Path,
    *,
    project_id: str = "SW-2099-881",
    spec_id: str = "PY-101",
    version: str = "1.0",
    domain: str = "python",
    doc_bytes: bytes | None = None,
) -> tuple[bytes, str, str]:
    raw = doc_bytes if doc_bytes is not None else (
        f"---\nspec_id: {spec_id}\nversion: {version}\ndomain: {domain}\n---\nPinned rule {version}.\n"
    ).encode()
    doc_sha = hashlib.sha256(raw).hexdigest()
    manifest_sha = hashlib.sha256(f"manifest:{spec_id}@{version}".encode()).hexdigest()
    relpath = write_immutable_snapshot(project_root, doc_sha, raw)
    now = "2027-01-02T00:00:00Z"
    ledger = SpecAdoptionLedger(
        schema_version=1,
        project_id=project_id,
        declared_domain=domain,
        active_bindings={
            spec_id: AdoptionBinding(
                spec_id=spec_id,
                version=version,
                domain=domain,
                manifest_sha256=manifest_sha,
                document_sha256=doc_sha,
                snapshot_relpath=relpath,
                adopted_at_utc=now,
                adopted_by="synthetic-owner",
                approval_ref="user-confirmation:2027-01-02-synthetic",
            )
        },
        pinned_snapshots={
            f"{spec_id}@{version}": PinnedSnapshot(
                spec_id=spec_id,
                version=version,
                domain=domain,
                manifest_sha256=manifest_sha,
                document_sha256=doc_sha,
                snapshot_relpath=relpath,
                pinned_at_utc=now,
            )
        },
        history=(
            AdoptionHistoryEntry(
                seq=1,
                action="adopt",
                spec_id=spec_id,
                from_version=None,
                to_version=version,
                from_sha256=None,
                to_sha256=doc_sha,
                reason="synthetic adoption",
                approval_ref="user-confirmation:2027-01-02-synthetic",
                actor="synthetic-owner",
                timestamp_utc=now,
            ),
        ),
    )
    save_adoption_ledger(project_root, ledger)
    return raw, doc_sha, relpath


def test_registered_version_is_not_the_project_baseline(tmp_path: Path, library: Path) -> None:
    root, pid = tmp_path / "team", "SW-2099-881"
    _team_fixture_project(root, pid)
    session = root / "fixture" / f"PM_SESSION_{pid}.md"
    session.write_text("## Spec Snapshot\n| spec_id | version |\n| --- | --- |\n| PY-101 | 1.0 |\n", encoding="utf-8")
    _revise(library)
    runner = CliRunner()
    command = ["-w", str(root), "agent", "onboard", "--project-id", pid]

    def read(*args: str) -> str:
        result = runner.invoke(cli, [*command, *args], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        assert str(library) not in result.output and "Synthetic Python Spec" not in result.output
        return result.output

    before = _snapshot_tree(tmp_path)
    data = json.loads(read("--json"))
    project = data["specifications"]
    assert project["source"] == "external" and project["applicable"][0]["version"] == "2.0"
    for text in (read(), read("--report"), _specification_text(project)):
        assert "工程基线" in text and "PY-101" in text and "1.0" in text
        assert "登记" in text and "2.0" in text and "版本不符" in text and "未核验" in text
    assert project["baseline"]["items"][0]["version"] == "1.0"
    assert project["baseline"]["historical_content_verification"] == "unverified"
    assert _snapshot_tree(tmp_path) == before


def test_local_registration_uses_only_matching_project_metadata(tmp_path: Path, library: Path) -> None:
    project = tmp_path / "checkout"
    project.mkdir()
    (project / ".copier-answers.yml").write_text(
        "project_id: SW-2099-881\nproject_name: Synthetic\nstack: python\n", encoding="utf-8",
    )
    table = "## Spec Snapshot\n| spec_id | version |\n| --- | --- |\n| PY-101 | 1.0 |\n"
    (project / "PM_SESSION_SW-2099-882.md").write_text(table.replace("1.0", "9.0"), encoding="utf-8")
    local_id = "LOCAL-0000000000000001"
    assert specs.project_baseline(project, project, local_id)["status"] == "not_recorded"
    (project / "PM_SESSION_SW-2099-881.md").write_text(table, encoding="utf-8")
    assert specs.project_baseline(project, project, local_id)["status"] == "passed"
    (library / "spec_registry.json").rename(tmp_path / "offline.json")
    before = _snapshot_tree(tmp_path)
    evidence = specs.project_baseline(project, project, local_id)
    assert evidence["status"] == "unreadable"
    assert evidence["items"] == [{"spec_id": "PY-101", "version": "1.0", "status": "unreadable"}]
    assert _snapshot_tree(tmp_path) == before
    (project / ".plc.json").write_text('{"name":"SW-2099-882"}', encoding="utf-8")
    ambiguous = specs.project_baseline(project, project, local_id)
    assert ambiguous["source"] == "none" and ambiguous["status"] == "unverified" and not ambiguous["items"]


@pytest.mark.parametrize("case", [
    "folder_only", "plc_name_only", "plc_conflict", "copier_conflict", "plc_template", "plc_explicit",
])
def test_local_baseline_requires_consistent_explicit_identity(
    tmp_path: Path, library: Path, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    """The matching file must not become its own proof of identity."""
    pid = "SW-2099-881" if case == "folder_only" else "DJ-2099-881"
    other = "DJ-2099-882"
    root = tmp_path / f"{pid}_Synthetic"
    root.mkdir()
    _git(root, "init", "-b", "main")
    if case == "folder_only":
        (root / ".copier-answers.yml").write_text("project_name: Synthetic\nstack: python\n", encoding="utf-8")
    else:
        if case in {"plc_template", "copier_conflict"}:
            # plc-starter emits the same number as Copier project_id and PLC name.
            (root / ".copier-answers.yml").write_text(
                f"_src_path: templates/plc-starter\nproject_id: {pid}\nproject_name: Synthetic\nstack: plc\n",
                encoding="utf-8",
            )
        plc = {"name": pid}
        if case in {"plc_conflict", "copier_conflict"}:
            plc["project_id"] = other
        if case == "plc_explicit":
            plc = {"project_id": pid}
        (root / ".plc.json").write_text(json.dumps(plc), encoding="utf-8")
    table = "## Spec Snapshot\n| spec_id | version |\n| --- | --- |\n| PY-101 | 1.0 |\n"
    (root / f"PM_SESSION_{pid}.md").write_text(table, encoding="utf-8")
    if case in {"plc_conflict", "copier_conflict"}:
        (root / f"PM_SESSION_{other}.md").write_text(table.replace("1.0", "9.0"), encoding="utf-8")
    slot = register_personal_workspace(root)
    local_id = f"LOCAL-{slot.name[:16].upper()}"
    lookups = []

    def record_lookup(project: Path, project_id: str) -> Path:
        lookups.append(project_id)
        return select_pm_session(project, project_id)

    monkeypatch.setattr(specs, "select_pm_session", record_lookup)
    before = _snapshot_tree(tmp_path)
    visible = read_business_number(root, root, local_id, is_team=False)
    runner = CliRunner()
    command = ["-w", str(root), "agent", "onboard", "--project-id", local_id]

    def read(*flags: str) -> str:
        result = runner.invoke(cli, [*command, *flags], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        return result.output

    report = json.loads(read("--json"))["specifications"]
    baseline = report["baseline"]
    texts = (read(), read("--report"), _specification_text(report))
    assert _snapshot_tree(tmp_path) == before
    if case in {"plc_template", "plc_explicit"}:
        assert visible == pid and lookups == [pid] * 3
        assert baseline["status"] == "passed" and baseline["items"][0]["version"] == "1.0"
        assert all("版本一致" in text and "历史正文未核验" in text for text in texts)
        assert baseline["historical_content_verification"] == "unverified"
    else:
        if case in {"folder_only", "plc_name_only"}:
            assert not visible
        assert not lookups
        assert baseline == {"source": "none", "status": "unverified", "items": []}
        assert all("工程基线未核验" in text and "工程编号" in text and "PY-101 9.0" not in text for text in texts)


@pytest.mark.parametrize(("case", "reason"), [
    ("match", "verified"), ("version_only", "version_verified"), ("newer", "registration_changed"),
    ("edited", "content_mismatch"), ("missing", "missing_document"), ("offline", "source_unreadable"),
    ("relocated", "source_mismatch"), ("retired", "inactive"), ("absent", "missing_spec"),
])
def test_order_keeps_recorded_version_and_reason(tmp_path: Path, library: Path, case: str, reason: str) -> None:
    document = library / "PY-101.md"
    index = library / "spec_registry.json"
    sources = (("PY-101", str(document), "1.0"),)
    hashes = () if case == "version_only" else (("PY-101", hashlib.sha256(document.read_bytes()).hexdigest()),)
    if case == "newer":
        _revise(library)
    elif case == "edited":
        document.write_bytes(document.read_bytes() + b"edited")
    elif case == "missing":
        document.rename(tmp_path / "withheld.md")
    elif case == "offline":
        index.rename(tmp_path / "withheld.json")
    elif case == "relocated":
        document.rename(library / "other.md")
        index.write_bytes(index.read_bytes().replace(b"PY-101.md", b"other.md"))
    elif case == "retired":
        index.write_bytes(index.read_bytes().replace(b"active", b"retired"))
    elif case == "absent":
        index.write_text('{"specs": {}}', encoding="utf-8")
    before = _snapshot_tree(tmp_path)
    verification, items = specs.order_specification_status(tmp_path, sources, hashes)
    assert items == [{"spec_id": "PY-101", "version": "1.0"}]
    assert verification == (reason if case in ("match", "version_only") else "unverified")
    evidence = specs.order_specification_evidence(tmp_path, sources, hashes)
    assert evidence["approved_specifications"] == items and evidence["specification_verification"] == verification
    assert evidence["specification_evidence"] == {"source": "scope_card", "reason": reason}
    assert str(library) not in json.dumps(evidence, ensure_ascii=False)
    assert _snapshot_tree(tmp_path) == before


def test_order_evidence_in_copied_cli_and_project_center(
    tmp_path: Path, library: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Project an in-memory historical row over an empty test ledger. No approval or login."""
    root, pid = tmp_path / "team", "SW-2099-881"
    _team_fixture_project(root, pid)
    IntakeStore(root).initialize(datetime.now(UTC).isoformat(), "synthetic")
    handoff = AgentOnboardService(root).build_handoff(pid, cli_argv=["auto-pm", "-w", str(root)])
    command = json.loads(handoff["clipboard_text"].splitlines()[-1])
    doc = library / "PY-101.md"
    sources = (("PY-101", str(doc), "1.0"),)
    hashes = (("PY-101", hashlib.sha256(doc.read_bytes()).hexdigest()),)
    _revise(library)
    inspect = AgentOnboardService._inspect_ledger

    def project(service: AgentOnboardService, project_id: str, **kwargs: Any) -> tuple[bool, dict[str, Any], str]:
        present, orders, error = inspect(service, project_id, **kwargs)
        assert project_id == pid and present and not error and orders["zero_orders"]
        orders.update(zero_orders=False, active_missions=[{
            "mission_id": "MIS-SYN", "request_id": "REQ-SYN", "change_id": "CHG-SYN",
            "state": "ACTIVE", "run_id": "", "checkpoint_id": "", "checkpoint_summary": "",
            "scope_paths": [], "declared_dirty_paths": [], "acceptance_criteria": [],
            "workstation_path": "", "workstation_owner": "", "workstation_status": "待领单",
            "resume_action": "REVIEW_ORDER_SPECIFICATIONS",
            **specs.order_specification_evidence(root, sources, hashes, project_root=root / "fixture"),
        }])
        return present, orders, error

    monkeypatch.setattr(AgentOnboardService, "_inspect_ledger", project)
    runner = CliRunner()

    def read(*flags: str) -> str:
        result = runner.invoke(cli, [*command[1:-1], *flags], catch_exceptions=False)
        assert result.exit_code == 0, result.output
        assert str(library) not in result.output and "Synthetic Python Spec" not in result.output
        return result.output

    before = _snapshot_tree(tmp_path)
    report = json.loads(read("--json"))
    assert report["next_action"] == "REVIEW_ORDER_SPECIFICATIONS"
    row, = report["resume_pointers"]["missions"]
    assert row["specification_evidence"]["reason"] == "registration_changed"
    assert row["approved_specifications"] == [{"spec_id": "PY-101", "version": "1.0"}]
    assert report["specifications"]["baseline"]["status"] == "not_recorded"
    for text in (read(), read("--report"), _specification_text(report["specifications"]) + _handoff_text(report)):
        assert "外部只读规范库" in text and "工程基线未核验" in text
        assert "PY-101" in text and "1.0" in text and "2.0" in text
        assert "原范围卡规范未核验" in text and "登记版本与原卡不符" in text
        assert str(library) not in text and "Synthetic Python Spec" not in text
    assert before == _snapshot_tree(tmp_path)


def test_adoption_ledger_baseline_precedes_pm_session(
    tmp_path: Path, library: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, pid = tmp_path / "team", "SW-2099-881"
    _team_fixture_project(root, pid)
    project_dir = root / "fixture"
    _write_synthetic_adoption(project_dir, project_id=pid, spec_id="PY-101", version="1.0")
    # Leave a legacy PM_SESSION beside the ledger and assert it is never touched.
    (project_dir / f"PM_SESSION_{pid}.md").write_text(
        "## Spec Snapshot\n| spec_id | version |\n| --- | --- |\n| PY-101 | 9.9 |\n",
        encoding="utf-8",
    )

    def forbid_pm_session(*_args: object, **_kwargs: object) -> Path:
        raise AssertionError("select_pm_session must not be called when adoption_ledger exists")

    monkeypatch.setattr(specs, "select_pm_session", forbid_pm_session)
    baseline = specs.project_baseline(root, project_dir, pid)
    assert baseline == {
        "source": "adoption_ledger",
        "status": "passed",
        "items": [{"spec_id": "PY-101", "version": "1.0", "status": "verified"}],
        "historical_content_verification": "verified",
    }
    report = specs.inspect_project_specifications(root, frozenset({"python"}), project_root=project_dir)
    report["baseline"] = baseline
    notes = "\n".join(specs.baseline_notes(report))
    assert "工程基线（采用台账已固定快照）" in notes
    assert "已通过固定快照与内容摘要校验" in notes
    assert "PM_SESSION" not in notes


def test_adoption_ledger_corrupted_or_missing_snapshot_fails_closed(
    tmp_path: Path, library: Path,
) -> None:
    root, pid = tmp_path / "team", "SW-2099-881"
    _team_fixture_project(root, pid)
    project_dir = root / "fixture"
    _, doc_sha, relpath = _write_synthetic_adoption(project_dir, project_id=pid, spec_id="PY-101", version="1.0")
    # Advance the external vault to 2.0 to prove failed adoption readback never falls back to newer vault.
    _revise(library)

    # 1. Tamper snapshot bytes -> unreadable_document & content_mismatch
    snap_path = snapshots_dir_path(project_dir) / relpath
    snap_path.chmod(0o644)
    snap_path.write_bytes(b"corrupted-snapshot-bytes")
    baseline_bad = specs.project_baseline(root, project_dir, pid)
    assert baseline_bad["source"] == "adoption_ledger"
    assert baseline_bad["status"] == "unreadable"
    assert baseline_bad["historical_content_verification"] == "unverified"
    assert baseline_bad["items"] == [{"spec_id": "PY-101", "version": "1.0", "status": "unreadable_document"}]

    evidence_bad = specs.order_specification_evidence(
        root,
        (("PY-101", str(library / "PY-101.md"), "1.0"),),
        (("PY-101", doc_sha),),
        project_root=project_dir,
    )
    assert evidence_bad["specification_verification"] == "unverified"
    assert evidence_bad["approved_specifications"] == [{"spec_id": "PY-101", "version": "1.0"}]

    # 2. Corrupt ledger JSON -> unreadable fail-closed
    ledger_file_path(project_dir).write_text("{broken-json", encoding="utf-8")
    expected_unreadable: specs.ProjectBaseline = {
        "source": "adoption_ledger",
        "status": "unreadable",
        "items": [],
        "historical_content_verification": "unverified",
    }
    assert specs.project_baseline(root, project_dir, pid) == expected_unreadable


def test_multi_project_workspace_passes_project_root_to_clarify_onboard_and_mission_row(
    tmp_path: Path, library: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "team"
    pid_a = "SW-2099-881"
    pid_b = "SW-2099-882"
    _team_fixture_project(root, pid_a)
    # Add second project dir under the same control_root without an adoption ledger.
    proj_b = root / "other_proj"
    proj_b.mkdir(parents=True)
    (proj_b / ".copier-answers.yml").write_text(
        f"project_id: {pid_b}\nproject_name: Other\nstack: python\n", encoding="utf-8",
    )
    registry_path = root / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    registry["projects"].append({
        "project_id": pid_b,
        "project_name": "Other",
        "project_root": "other_proj",
        "development_root": "other_proj",
    })
    registry_path.write_text(json.dumps(registry), encoding="utf-8")

    # Only project A (root/fixture) has an adoption ledger; external vault is then removed
    # so only project_root propagation lets clarify/onboard/mission_row verify pid_a.
    project_a = root / "fixture"
    _, doc_sha, _ = _write_synthetic_adoption(project_a, project_id=pid_a, spec_id="PY-101", version="1.0")
    (library / "spec_registry.json").unlink()
    IntakeStore(root).initialize(datetime.now(UTC).isoformat(), "synthetic")

    service = AgentOnboardService(root)
    clarify_a = service.clarify(
        project_id=pid_a,
        scope_paths=["fixture/README.md"],
        acceptance_criteria=["verified"],
        objective="clarify A",
    )
    assert clarify_a["stage"] == "ready_for_scope_draft"
    assert clarify_a["next_action"] == "SUBMIT_PENDING_SCOPE_CARD"

    onboard_a = service.onboard(project_id=pid_a)
    assert onboard_a["specifications"]["source"] == "adoption_ledger"
    assert onboard_a["specifications"]["baseline"]["source"] == "adoption_ledger"
    assert onboard_a["specifications"]["baseline"]["status"] == "passed"

    onboard_b = service.onboard(project_id=pid_b)
    assert onboard_b["specifications"]["source"] == "external"
    assert onboard_b["specifications"]["verification"] == "unverified"
    assert onboard_b["specifications"]["baseline"]["status"] == "not_recorded"

    # Also prove mission_row passes project_root when checking pinned spec evidence.
    inspect = AgentOnboardService._inspect_ledger
    captured_evidence = specs.order_specification_evidence(
        root,
        (("PY-101", str(library / "PY-101.md"), "1.0"),),
        (("PY-101", doc_sha),),
        project_root=project_a,
    )
    assert captured_evidence["specification_verification"] == "verified"
    assert captured_evidence["specification_evidence"]["reason"] == "verified"

    def project(svc: AgentOnboardService, project_id: str, **kwargs: Any) -> tuple[bool, dict[str, Any], str]:
        present, orders, error = inspect(svc, project_id, **kwargs)
        orders.update(zero_orders=False, active_missions=[{
            "mission_id": "MIS-LEDGER",
            "request_id": "REQ-LEDGER",
            "change_id": "CHG-LEDGER",
            "state": "ACTIVE",
            "run_id": "",
            "checkpoint_id": "",
            "checkpoint_summary": "",
            "scope_paths": ["fixture/README.md"],
            "declared_dirty_paths": ["fixture/README.md"],
            "acceptance_criteria": ["verified"],
            "workstation_path": "",
            "workstation_owner": "",
            "workstation_status": "待领单",
            "resume_action": "CLAIM_ORDER",
            **captured_evidence,
        }])
        return present, orders, error

    monkeypatch.setattr(AgentOnboardService, "_inspect_ledger", project)
    report_with_mission = service.onboard(project_id=pid_a)
    row, = report_with_mission["resume_pointers"]["missions"]
    assert row["specification_verification"] == "verified"
    assert row["specification_evidence"] == {"source": "scope_card", "reason": "verified"}
