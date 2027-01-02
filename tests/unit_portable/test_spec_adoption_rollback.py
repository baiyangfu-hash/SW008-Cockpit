"""Pure synthetic tests for Wave 2 (#89) project-level spec adoption, pinned readback, and rollback."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from auto_pm import __version__
from auto_pm.application.core import spec_candidate
from auto_pm.application.core.project_specification import (
    inspect_project_specifications,
    order_specification_status,
)
from auto_pm.application.core.spec_adoption_service import (
    adopt_candidate,
    get_adoption_status,
    read_pinned_specification,
    rollback_adoption,
)
from auto_pm.domain.spec.core.adoption_ledger import (
    ledger_file_path,
    load_adoption_ledger,
    snapshots_dir_path,
)
from auto_pm.domain.spec.core.vault import SpecVaultError, bind_spec_vault

PID = "SW-2099-889"
SPEC_ID = "SYN-889"
REV = "a" * 40


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _json_bytes(obj: object) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")


def _tree_snapshot(root: Path) -> dict[str, tuple[int, bytes]]:
    return {
        p.relative_to(root).as_posix(): (
            p.lstat().st_mtime_ns,
            p.read_bytes() if p.is_file() else b"",
        )
        for p in sorted(root.rglob("*"))
    }


def _create_synthetic_project(
    workspace: Path, *, domain: str = "python"
) -> Path:
    project = workspace / f"{PID}_synthetic"
    project.mkdir(parents=True, exist_ok=True)
    if domain == "plc":
        (project / ".plc.json").write_bytes(
            _json_bytes({"name": PID, "stack": "plc"})
        )
    else:
        (project / ".copier-answers.yml").write_bytes(
            _json_bytes(
                {
                    "project_id": PID,
                    "project_name": "synthetic",
                    "stack": domain,
                }
            )
        )
    return project


def _write_synthetic_vault(
    vault_dir: Path,
    *,
    spec_id: str = SPEC_ID,
    version: str = "V1.0.0",
    domain: str = "python",
    body_text: str = "Synthetic spec rule v1.",
) -> tuple[bytes, str]:
    vault_dir.mkdir(parents=True, exist_ok=True)
    doc_name = f"{spec_id}.md"
    doc_bytes = (
        f"---\nspec_id: {spec_id}\nversion: {version}\ndomain: {domain}\n---\n{body_text}\n"
    ).encode()
    (vault_dir / doc_name).write_bytes(doc_bytes)
    registry = {
        "version": "1.0.0",
        "last_updated": "2027-01-02",
        "specs": {
            spec_id: {
                "canonical_path": doc_name,
                "version": version,
                "domain": domain,
                "lifecycle": "stable",
                "number": "889",
                "owner": "synthetic",
                "title": "Synthetic Spec",
                "last_verified": "2027-01-02",
            }
        },
    }
    (vault_dir / "spec_registry.json").write_bytes(_json_bytes(registry))
    return doc_bytes, _sha256(doc_bytes)


def _create_synthetic_candidate(
    candidate_dir: Path,
    *,
    spec_id: str = SPEC_ID,
    version: str = "V1.0.0",
    domain: str = "python",
    body_text: str = "Synthetic spec rule v1.",
    target_commit: str = REV,
    target_version: str | None = None,
) -> tuple[str, bytes, str]:
    if candidate_dir.exists():
        raise AssertionError(f"candidate_dir already exists: {candidate_dir}")
    candidate_dir.mkdir(parents=True)
    doc_name = f"{spec_id}.md"
    doc_bytes = (
        f"---\nspec_id: {spec_id}\nversion: {version}\ndomain: {domain}\n---\n{body_text}\n"
    ).encode()
    registry_bytes = _json_bytes(
        {
            "version": "1.0.0",
            "last_updated": "2027-01-02",
            "specs": {
                spec_id: {
                    "canonical_path": doc_name,
                    "version": version,
                    "domain": domain,
                    "lifecycle": "stable",
                    "number": "889",
                    "owner": "synthetic",
                    "title": "Synthetic Spec",
                    "last_verified": "2027-01-02",
                }
            },
        }
    )
    manifest = {
        "bundle_id": f"synthetic-bundle-{version}",
        "snapshot_id": f"synthetic-snap-{version}",
        "spec_id": spec_id,
        "synthetic_only": True,
        "source_bundle_sha256": _sha256(f"source-{version}".encode()),
        "version": version,
        "domain": domain,
        "members": {
            doc_name: _sha256(doc_bytes),
            "spec_registry.json": _sha256(registry_bytes),
        },
        "target": {
            "commit": target_commit,
            "version": target_version or f"v{__version__}",
        },
    }
    manifest_bytes = _json_bytes(manifest)
    manifest_sha = _sha256(manifest_bytes)
    (candidate_dir / "manifest.json").write_bytes(manifest_bytes)
    (candidate_dir / "spec_registry.json").write_bytes(registry_bytes)
    (candidate_dir / doc_name).write_bytes(doc_bytes)
    return manifest_sha, doc_bytes, _sha256(doc_bytes)


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    root = tmp_path.resolve() / "sandbox"
    home = root / "home"
    home.mkdir(parents=True)
    for key in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME", "LOCALAPPDATA", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(home))
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(spec_candidate, "_source_commit", lambda: REV)

    workspace = root / "workspace"
    workspace.mkdir(parents=True)
    vault = root / "synthetic_vault"
    project = _create_synthetic_project(workspace, domain="python")
    _write_synthetic_vault(vault, version="V1.0.0", domain="python", body_text="Rule v1 content.")
    bind_spec_vault(vault)
    return {
        "root": root,
        "workspace": workspace,
        "vault": vault,
        "project": project,
    }


def test_t1_explicit_adoption_initial_and_upgrade(env: dict[str, Path]) -> None:
    workspace = env["workspace"]
    vault = env["vault"]
    project = env["project"]
    vault_before = _tree_snapshot(vault)

    cand_v1 = env["root"] / "cand_v1"
    m_v1, bytes_v1, sha_v1 = _create_synthetic_candidate(
        cand_v1, version="V1.0.0", domain="python", body_text="Rule v1 content."
    )
    res_v1 = adopt_candidate(
        workspace,
        PID,
        cand_v1,
        m_v1,
        approval_ref="PM-APPROVE-001",
        actor="pm-owner",
        reason="initial v1 adoption",
    )
    assert res_v1["ok"] is True
    assert res_v1["from_version"] is None
    assert res_v1["version"] == "V1.0.0"
    assert res_v1["document_sha256"] == sha_v1

    cand_v2 = env["root"] / "cand_v2"
    m_v2, bytes_v2, sha_v2 = _create_synthetic_candidate(
        cand_v2, version="V2.0.0", domain="python", body_text="Rule v2 upgraded."
    )
    res_v2 = adopt_candidate(
        workspace,
        PID,
        cand_v2,
        m_v2,
        approval_ref="PM-APPROVE-002",
        actor="pm-owner",
        reason="upgrade to v2",
    )
    assert res_v2["ok"] is True
    assert res_v2["from_version"] == "V1.0.0"
    assert res_v2["version"] == "V2.0.0"
    assert res_v2["document_sha256"] == sha_v2

    ledger = load_adoption_ledger(project)
    assert ledger is not None
    assert ledger.schema_version == 1
    assert ledger.active_bindings[SPEC_ID].version == "V2.0.0"
    assert ledger.active_bindings[SPEC_ID].document_sha256 == sha_v2
    assert f"{SPEC_ID}@V1.0.0" in ledger.pinned_snapshots
    assert f"{SPEC_ID}@V2.0.0" in ledger.pinned_snapshots
    assert (snapshots_dir_path(project) / f"{sha_v1}.md").read_bytes() == bytes_v1
    assert (snapshots_dir_path(project) / f"{sha_v2}.md").read_bytes() == bytes_v2
    assert [h.action for h in ledger.history] == ["adopt", "adopt"]
    assert [h.seq for h in ledger.history] == [1, 2]
    assert ledger.history[0].from_version is None
    assert ledger.history[1].from_version == "V1.0.0"
    assert ledger.history[1].to_version == "V2.0.0"

    # check_candidate prefers adoption ledger without PM_SESSION
    dry_v2 = spec_candidate.check_candidate(workspace, PID, cand_v2, m_v2)
    assert dry_v2["status"] == "passed"
    assert _tree_snapshot(vault) == vault_before


def test_t2_reject_illegal_adoption_preserves_ledger_byte_for_byte(
    env: dict[str, Path],
) -> None:
    workspace = env["workspace"]
    project = env["project"]

    cand_v1 = env["root"] / "cand_v1"
    m_v1, _, _ = _create_synthetic_candidate(cand_v1, version="V1.0.0", domain="python")
    adopt_candidate(
        workspace,
        PID,
        cand_v1,
        m_v1,
        approval_ref="PM-APPROVE-001",
        actor="pm-owner",
    )
    ledger_path = ledger_file_path(project)
    before_bytes = ledger_path.read_bytes()
    auto_pm_before = sorted(p.name for p in (project / ".auto-pm").iterdir())

    # 1. Domain mismatch
    cand_plc = env["root"] / "cand_plc"
    m_plc, _, _ = _create_synthetic_candidate(cand_plc, version="V2.0.0", domain="plc")
    with pytest.raises(SpecVaultError, match="域"):
        adopt_candidate(
            workspace, PID, cand_plc, m_plc, approval_ref="PM-APPROVE-002", actor="pm-owner"
        )
    assert ledger_path.read_bytes() == before_bytes

    # 2. Manifest hash mismatch / tamper
    with pytest.raises(SpecVaultError):
        adopt_candidate(
            workspace, PID, cand_v1, "0" * 64, approval_ref="PM-APPROVE-002", actor="pm-owner"
        )
    assert ledger_path.read_bytes() == before_bytes

    # 3. Missing approval_ref or actor
    for bad_ref, bad_actor in (("", "pm-owner"), ("   ", "pm-owner"), ("PM-002", "")):
        with pytest.raises(SpecVaultError):
            adopt_candidate(
                workspace,
                PID,
                cand_v1,
                m_v1,
                approval_ref=bad_ref,
                actor=bad_actor,
            )
        assert ledger_path.read_bytes() == before_bytes

    # 4. Symlink candidate directory or document
    cand_link = env["root"] / "cand_link"
    try:
        cand_link.symlink_to(cand_v1, target_is_directory=True)
    except OSError:
        # Windows without symlink privilege: test hardlink alias inside candidate
        cand_hard = env["root"] / "cand_hard"
        m_hard, _, _ = _create_synthetic_candidate(cand_hard, version="V3.0.0", domain="python")
        (env["root"] / "hard_alias.md").hardlink_to(cand_hard / f"{SPEC_ID}.md")
        with pytest.raises(SpecVaultError):
            adopt_candidate(
                workspace, PID, cand_hard, m_hard, approval_ref="PM-003", actor="pm-owner"
            )
    else:
        with pytest.raises(SpecVaultError):
            adopt_candidate(
                workspace, PID, cand_link, m_v1, approval_ref="PM-003", actor="pm-owner"
            )
    assert ledger_path.read_bytes() == before_bytes
    assert sorted(p.name for p in (project / ".auto-pm").iterdir()) == auto_pm_before


def test_t3_historical_readback_after_vault_upgrades_and_removes_v1(
    env: dict[str, Path],
) -> None:
    workspace = env["workspace"]
    vault = env["vault"]
    project = env["project"]

    cand_v1 = env["root"] / "cand_v1"
    m_v1, bytes_v1, sha_v1 = _create_synthetic_candidate(
        cand_v1, version="V1.0.0", domain="python", body_text="Original v1 approved text."
    )
    adopt_candidate(
        workspace, PID, cand_v1, m_v1, approval_ref="PM-001", actor="pm-owner"
    )

    # Upgrade external synthetic vault to V2.0.0 and overwrite/remove V1.0.0
    _write_synthetic_vault(
        vault, version="V2.0.0", domain="python", body_text="New v2 text in vault."
    )

    doc = read_pinned_specification(
        project, SPEC_ID, "V1.0.0", expected_document_sha256=sha_v1, workspace=workspace
    )
    assert doc["verified"] is True
    assert doc["source"] == "pinned_snapshot"
    assert doc["version"] == "V1.0.0"
    assert doc["document_sha256"] == sha_v1
    assert doc["text"] == bytes_v1.decode("utf-8")

    # Project inspection and historical order status still resolve V1.0.0 cleanly
    report = inspect_project_specifications(
        workspace, frozenset({"python"}), project_root=project
    )
    assert report["source"] == "adoption_ledger"
    assert report["verification"] == "verified"
    assert report["applicable"] == [
        {"spec_id": SPEC_ID, "domain": "python", "version": "V1.0.0", "status": "verified"}
    ]
    order_status, items = order_specification_status(
        workspace,
        ((SPEC_ID, str(vault / f"{SPEC_ID}.md"), "V1.0.0"),),
        ((SPEC_ID, sha_v1),),
        project_root=project,
    )
    assert order_status == "verified"
    assert items == [{"spec_id": SPEC_ID, "version": "V1.0.0"}]


def test_t4_historical_readback_prevents_silent_fallback_and_tampering(
    env: dict[str, Path],
) -> None:
    workspace = env["workspace"]
    vault = env["vault"]
    project = env["project"]

    cand_v1 = env["root"] / "cand_v1"
    m_v1, _, sha_v1 = _create_synthetic_candidate(
        cand_v1, version="V1.0.0", domain="python", body_text="Pinned v1."
    )
    adopt_candidate(
        workspace, PID, cand_v1, m_v1, approval_ref="PM-001", actor="pm-owner"
    )
    _write_synthetic_vault(
        vault, version="V2.0.0", domain="python", body_text="Vault v2."
    )
    snap_file = snapshots_dir_path(project) / f"{sha_v1}.md"

    # Case A: tamper 1 byte in local pinned snapshot
    original = snap_file.read_bytes()
    snap_file.write_bytes(original.replace(b"Pinned v1.", b"Tamper v1."))
    with pytest.raises(SpecVaultError):
        read_pinned_specification(
            project, SPEC_ID, "V1.0.0", expected_document_sha256=sha_v1, workspace=workspace
        )
    status, _ = order_specification_status(
        workspace,
        ((SPEC_ID, str(vault / f"{SPEC_ID}.md"), "V1.0.0"),),
        ((SPEC_ID, sha_v1),),
        project_root=project,
    )
    assert status == "unverified"

    # Case B: delete local pinned snapshot (must NEVER fall back to vault v2.0 or even v1.0)
    snap_file.unlink()
    _write_synthetic_vault(vault, version="V1.0.0", domain="python", body_text="Pinned v1.")
    with pytest.raises(SpecVaultError):
        read_pinned_specification(
            project, SPEC_ID, "V1.0.0", expected_document_sha256=sha_v1, workspace=workspace
        )


def test_t5_controlled_rollback_retains_v2_snapshot_and_history(
    env: dict[str, Path],
) -> None:
    workspace = env["workspace"]
    project = env["project"]

    cand_v1 = env["root"] / "cand_v1"
    m_v1, bytes_v1, sha_v1 = _create_synthetic_candidate(
        cand_v1, version="V1.0.0", domain="python", body_text="Rule v1."
    )
    adopt_candidate(workspace, PID, cand_v1, m_v1, approval_ref="PM-001", actor="pm-owner")

    cand_v2 = env["root"] / "cand_v2"
    m_v2, bytes_v2, sha_v2 = _create_synthetic_candidate(
        cand_v2, version="V2.0.0", domain="python", body_text="Rule v2."
    )
    adopt_candidate(workspace, PID, cand_v2, m_v2, approval_ref="PM-002", actor="pm-owner")

    rb = rollback_adoption(
        project,
        SPEC_ID,
        "V1.0.0",
        reason="v2 regression detected",
        approval_ref="PM-ROLLBACK-003",
        actor="pm-owner",
    )
    assert rb["ok"] is True
    assert rb["action"] == "rollback"
    assert rb["from_version"] == "V2.0.0"
    assert rb["to_version"] == "V1.0.0"

    ledger = load_adoption_ledger(project)
    assert ledger is not None
    assert ledger.active_bindings[SPEC_ID].version == "V1.0.0"
    assert ledger.active_bindings[SPEC_ID].document_sha256 == sha_v1
    assert [h.action for h in ledger.history] == ["adopt", "adopt", "rollback"]
    assert ledger.history[2].from_version == "V2.0.0"
    assert ledger.history[2].to_version == "V1.0.0"
    assert ledger.history[2].reason == "v2 regression detected"

    # Both v1 and v2 remain readable for historical audit
    doc_v1 = read_pinned_specification(project, SPEC_ID, "V1.0.0", sha_v1)
    doc_v2 = read_pinned_specification(project, SPEC_ID, "V2.0.0", sha_v2)
    assert doc_v1["text"] == bytes_v1.decode("utf-8")
    assert doc_v2["text"] == bytes_v2.decode("utf-8")


def test_t6_illegal_rollback_fail_closed(env: dict[str, Path]) -> None:
    workspace = env["workspace"]
    project = env["project"]

    cand_v1 = env["root"] / "cand_v1"
    m_v1, _, sha_v1 = _create_synthetic_candidate(
        cand_v1, version="V1.0.0", domain="python", body_text="Rule v1."
    )
    adopt_candidate(workspace, PID, cand_v1, m_v1, approval_ref="PM-001", actor="pm-owner")

    cand_v2 = env["root"] / "cand_v2"
    m_v2, _, _ = _create_synthetic_candidate(
        cand_v2, version="V2.0.0", domain="python", body_text="Rule v2."
    )
    adopt_candidate(workspace, PID, cand_v2, m_v2, approval_ref="PM-002", actor="pm-owner")

    ledger_path = ledger_file_path(project)
    before = ledger_path.read_bytes()

    # 1. Missing version
    with pytest.raises(SpecVaultError):
        rollback_adoption(
            project, SPEC_ID, "V9.9.9", reason="missing", approval_ref="PM-R1", actor="pm-owner"
        )
    assert ledger_path.read_bytes() == before

    # 2. Missing reason or approval_ref
    for bad_reason, bad_ref in (("", "PM-R1"), ("fix", ""), ("   ", "PM-R1")):
        with pytest.raises(SpecVaultError):
            rollback_adoption(
                project, SPEC_ID, "V1.0.0", reason=bad_reason, approval_ref=bad_ref, actor="pm-owner"
            )
        assert ledger_path.read_bytes() == before

    # 3. Target snapshot tampered
    snap_v1 = snapshots_dir_path(project) / f"{sha_v1}.md"
    snap_v1.write_bytes(snap_v1.read_bytes() + b"corrupt")
    with pytest.raises(SpecVaultError):
        rollback_adoption(
            project, SPEC_ID, "V1.0.0", reason="bad snap", approval_ref="PM-R2", actor="pm-owner"
        )
    assert ledger_path.read_bytes() == before


@pytest.mark.parametrize(
    "corrupt_mode",
    ["invalid_json", "duplicate_key", "unknown_schema", "path_traversal"],
)
def test_t7_corrupted_ledger_fail_closed_across_all_ops(
    env: dict[str, Path], corrupt_mode: str
) -> None:
    workspace = env["workspace"]
    project = env["project"]

    cand_v1 = env["root"] / "cand_v1"
    m_v1, _, sha_v1 = _create_synthetic_candidate(
        cand_v1, version="V1.0.0", domain="python", body_text="Rule v1."
    )
    adopt_candidate(workspace, PID, cand_v1, m_v1, approval_ref="PM-001", actor="pm-owner")

    cand_v2 = env["root"] / "cand_v2"
    m_v2, _, _ = _create_synthetic_candidate(
        cand_v2, version="V2.0.0", domain="python", body_text="Rule v2."
    )

    ledger_path = ledger_file_path(project)
    valid_text = ledger_path.read_text(encoding="utf-8")
    if corrupt_mode == "invalid_json":
        corrupted = "{not-valid-json"
    elif corrupt_mode == "duplicate_key":
        corrupted = '{"schema_version": 1, ' + valid_text.lstrip()[1:]
    elif corrupt_mode == "unknown_schema":
        data = json.loads(valid_text)
        data["schema_version"] = 99
        corrupted = json.dumps(data)
    else:
        data = json.loads(valid_text)
        data["pinned_snapshots"][f"{SPEC_ID}@V1.0.0"]["snapshot_relpath"] = "../outside.md"
        corrupted = json.dumps(data)

    ledger_path.write_text(corrupted, encoding="utf-8")
    corrupt_bytes = ledger_path.read_bytes()

    with pytest.raises(SpecVaultError):
        load_adoption_ledger(project)
    with pytest.raises(SpecVaultError):
        read_pinned_specification(project, SPEC_ID, "V1.0.0", sha_v1)
    with pytest.raises(SpecVaultError):
        adopt_candidate(workspace, PID, cand_v2, m_v2, approval_ref="PM-002", actor="pm-owner")
    with pytest.raises(SpecVaultError):
        rollback_adoption(
            project, SPEC_ID, "V1.0.0", reason="test", approval_ref="PM-003", actor="pm-owner"
        )
    with pytest.raises(SpecVaultError):
        get_adoption_status(project)

    report = inspect_project_specifications(
        workspace, frozenset({"python"}), project_root=project
    )
    assert report["verification"] == "unverified"
    assert report["source_status"] == "unreadable"
    # Corrupted ledger is preserved byte-for-byte (never overwritten with empty ledger)
    assert ledger_path.read_bytes() == corrupt_bytes


def test_t8_redline_isolation_no_pm_session_and_vault_untouched(
    env: dict[str, Path],
) -> None:
    workspace = env["workspace"]
    vault = env["vault"]
    project = env["project"]

    vault_before = _tree_snapshot(vault)
    assert not list(project.glob("PM_SESSION*"))

    cand_v1 = env["root"] / "cand_v1"
    m_v1, _, sha_v1 = _create_synthetic_candidate(
        cand_v1, version="V1.0.0", domain="python", body_text="Rule v1."
    )
    cand_v2 = env["root"] / "cand_v2"
    m_v2, _, _ = _create_synthetic_candidate(
        cand_v2, version="V2.0.0", domain="python", body_text="Rule v2."
    )

    adopt_candidate(workspace, PID, cand_v1, m_v1, approval_ref="PM-001", actor="pm-owner")
    adopt_candidate(workspace, PID, cand_v2, m_v2, approval_ref="PM-002", actor="pm-owner")
    read_pinned_specification(project, SPEC_ID, "V1.0.0", sha_v1)
    rollback_adoption(
        project, SPEC_ID, "V1.0.0", reason="audit", approval_ref="PM-003", actor="pm-owner"
    )
    status = get_adoption_status(project)
    assert status["verified"] is True

    assert not list(project.rglob("PM_SESSION*"))
    assert _tree_snapshot(vault) == vault_before


def test_cli_adopt_read_pinned_rollback_and_status(env: dict[str, Path]) -> None:
    from auto_pm.ui.cli.spec import spec_group

    workspace = env["workspace"]
    project = env["project"]
    runner = CliRunner()
    ctx = SimpleNamespace(workspace_root=str(workspace))

    cand_v1 = env["root"] / "cand_cli_v1"
    m_v1, _, sha_v1 = _create_synthetic_candidate(
        cand_v1, version="V1.0.0", domain="python", body_text="CLI v1."
    )
    cand_v2 = env["root"] / "cand_cli_v2"
    m_v2, _, sha_v2 = _create_synthetic_candidate(
        cand_v2, version="V2.0.0", domain="python", body_text="CLI v2."
    )

    r1 = runner.invoke(
        spec_group,
        [
            "adopt",
            "--project-id",
            PID,
            "--candidate-dir",
            str(cand_v1),
            "--expected-manifest-sha256",
            m_v1,
            "--approval-ref",
            "PM-CLI-1",
            "--actor",
            "cli-tester",
            "--json",
        ],
        obj=ctx,
    )
    assert r1.exit_code == 0, r1.output
    assert json.loads(r1.output)["version"] == "V1.0.0"

    r2 = runner.invoke(
        spec_group,
        [
            "adopt",
            "--project-id",
            PID,
            "--candidate-dir",
            str(cand_v2),
            "--expected-manifest-sha256",
            m_v2,
            "--approval-ref",
            "PM-CLI-2",
            "--actor",
            "cli-tester",
            "--json",
        ],
        obj=ctx,
    )
    assert r2.exit_code == 0, r2.output
    assert json.loads(r2.output)["version"] == "V2.0.0"

    r_read = runner.invoke(
        spec_group,
        [
            "read-pinned",
            "--project-root",
            str(project),
            "--spec-id",
            SPEC_ID,
            "--version",
            "V1.0.0",
            "--expected-sha256",
            sha_v1,
            "--json",
        ],
        obj=ctx,
    )
    assert r_read.exit_code == 0, r_read.output
    read_payload = json.loads(r_read.output)
    assert read_payload["document_sha256"] == sha_v1
    assert "CLI v1." in read_payload["text"]

    r_rb = runner.invoke(
        spec_group,
        [
            "rollback",
            "--project-id",
            PID,
            "--spec-id",
            SPEC_ID,
            "--to-version",
            "V1.0.0",
            "--reason",
            "cli rollback test",
            "--approval-ref",
            "PM-CLI-3",
            "--actor",
            "cli-tester",
            "--json",
        ],
        obj=ctx,
    )
    assert r_rb.exit_code == 0, r_rb.output
    assert json.loads(r_rb.output)["to_version"] == "V1.0.0"

    r_status = runner.invoke(
        spec_group,
        ["adoption-status", "--project-id", PID, "--json"],
        obj=ctx,
    )
    assert r_status.exit_code == 0, r_status.output
    status_payload = json.loads(r_status.output)
    assert status_payload["verified"] is True
    assert status_payload["active_bindings"][SPEC_ID]["version"] == "V1.0.0"
    assert f"{SPEC_ID}@V2.0.0" in status_payload["pinned_snapshots"]
    assert status_payload["pinned_snapshots"][f"{SPEC_ID}@V2.0.0"]["document_sha256"] == sha_v2
