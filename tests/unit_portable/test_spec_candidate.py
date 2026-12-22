"""Self-authored unit fixtures only. No external package or project is used."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from auto_pm import __version__
from auto_pm.app_context import AppContext
from auto_pm.application.core import spec_candidate
from auto_pm.application.core.constants import get_workspace_subdir
from auto_pm.application.core.project_service import ProjectService
from auto_pm.domain.spec.core.vault import bind_spec_vault, resolve_spec_vault
from auto_pm.ui.cli.project import project_group

PID = "SW-2099-825"
SPEC = "UNIT-825"
REV = "a" * 40
VERSION = "V3.2.7"


def _json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True).encode()


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _snapshot(root: Path) -> dict[str, tuple[int, bytes]]:
    return {
        str(p.relative_to(root)): (p.lstat().st_mtime_ns, p.read_bytes() if p.is_file() else b"")
        for p in root.rglob("*")
        if p != root / "home"
        and not p.is_relative_to(root / "home" / ".auto-pm" / "logs")
        and p != root / "home" / ".auto-pm"
    }


def _setup(root: Path, case: str, revision: str) -> str:
    project = root / "workspace" / f"{PID}_unit"
    if case in {"directory_only", "explicit"}:
        project = project.parent / get_workspace_subdir("python") / project.name
    project.mkdir(parents=True)
    domain = "plc" if case in {"plc", "plc_only"} else "python"
    answers = project / ".copier-answers.yml"
    if case == "template_only":
        answers.write_bytes(_json({"project_id": PID, "_src_path": "templates/python-starter"}))
    elif case == "duplicate_stack":
        answers.write_text(f"project_id: {PID}\nstack: plc\nstack: python\n", encoding="utf-8")
    elif case not in {"directory_only", "plc_only"}:
        answers.write_bytes(_json({"project_id": PID, "project_name": "unit", "stack": domain}))
    if case in {"plc", "plc_only", "conflict"}:
        (project / ".plc.json").write_bytes(_json({"name": PID}))
    (project / f"PM_SESSION_{PID}.md").write_text(
        f"## Spec Snapshot\n| spec_id | version |\n|---|---|\n| {SPEC} | {VERSION} |\n",
        encoding="utf-8",
    )
    document = (
        f"---\nspec_id: {SPEC}\nversion: {VERSION}\ndomain: {domain}\n---\nunit test A\n"
    ).encode()
    entry = {
        "version": VERSION,
        "canonical_path": "unit.md",
        "domain": domain,
        "lifecycle": "stable",
        "number": SPEC,
        "last_verified": "2099-01-01",
        "owner": "fixture",
        "title": "unit",
    }
    registry = {"version": "1", "last_updated": "2099-01-01", "specs": {SPEC: entry}}
    original = root / "bound"
    original.mkdir()
    (original / "spec_registry.json").write_bytes(_json(registry))
    (original / "unit.md").write_bytes(document + b"old\n")
    bind_spec_vault(original)
    candidate = root / "candidate"
    candidate.mkdir()
    if case == "project_version":
        (project / f"PM_SESSION_{PID}.md").write_text(
            f"## Spec Snapshot\n| spec_id | version |\n|---|---|\n| {SPEC} | V1.1.3 |\n",
            encoding="utf-8",
        )
    if case == "outside":
        entry["canonical_path"] = "../bound/unit.md"
    if case == "version":
        entry["version"] = "V3.2.8"
    if case == "domain":
        entry["domain"] = "plc"
    registry_bytes = _json(registry)
    if case == "duplicate_registry":
        registry_bytes = b'{"specs": {},' + registry_bytes[1:]
    members = {"unit.md": _sha(document), "spec_registry.json": _sha(registry_bytes)}
    if case == "missing_member":
        del members["unit.md"]
    manifest: dict[str, Any] = {
        "bundle_id": "unit-pack",
        "snapshot_id": "unit-snapshot",
        "spec_id": SPEC,
        "synthetic_only": True,
        "source_bundle_sha256": _sha(b"unit source"),
        "version": VERSION,
        "domain": domain,
        "members": members,
        "target": {
            "commit": "b" * 40 if case == "commit" else revision,
            "version": "v0.1.0" if case == "target" else "v" + __version__,
        },
    }
    raw = _json(manifest)
    if case == "duplicate":
        raw = b'{"members": {},' + raw[1:]
    # The independent unit control is frozen before any filesystem specimen changes.
    expected = _sha(raw)
    if case in {"tamper", "rewrite"}:
        document = document.replace(b"test A", b"test B")
    if case == "rewrite":
        members["unit.md"] = _sha(document)
        raw = _json(manifest)
    (candidate / "manifest.json").write_bytes(raw)
    (candidate / "spec_registry.json").write_bytes(
        registry_bytes + b" " if case == "tamper_registry" else registry_bytes
    )
    if case == "extra":
        (candidate / "extra.md").write_bytes(b"extra")
    if case == "link" and os.name == "nt":
        (candidate / "unit.md").hardlink_to(original / "unit.md")
    elif case == "link":
        (candidate / "unit.md").symlink_to(original / "unit.md")
    elif case != "missing":
        (candidate / "unit.md").write_bytes(document)
    return expected


@pytest.mark.parametrize(
    ("case", "status", "content"),
    [
        ("ok", "passed", "verified"),
        ("explicit", "passed", "verified"),
        ("plc", "passed", "verified"),
        ("plc_only", "passed", "verified"),
        ("directory_only", "unverified", "verified"),
        ("template_only", "unverified", "verified"),
        ("duplicate_stack", "unverified", "verified"),
        ("conflict", "unverified", "verified"),
        ("tamper", "digest_mismatch", "digest_mismatch"),
        ("tamper_registry", "digest_mismatch", "digest_mismatch"),
        ("project_version", "version_mismatch", "verified"),
        ("rewrite", "digest_mismatch", "digest_mismatch"),
        ("unpinned", "unverified", "unverified"),
        ("target", "target_mismatch", "verified"),
        ("commit", "target_mismatch", "verified"),
        ("no_revision", "unverified", "verified"),
        ("version", "version_mismatch", "verified"),
        ("domain", "domain_mismatch", "verified"),
        ("duplicate", "invalid_structure", "unverified"),
        ("duplicate_registry", "invalid_structure", "verified"),
        ("missing_member", "invalid_structure", "unverified"),
        ("extra", "invalid_structure", "unverified"),
        ("missing", "invalid_structure", "unverified"),
        ("outside", "invalid_structure", "verified"),
        ("link", "invalid_structure", "unverified"),
        ("apply", "usage", "unverified"),
    ],
)
def test_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    status: str,
    content: str,
) -> None:
    root = tmp_path.resolve() / "sandbox"
    for key in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(root / "home"))
    monkeypatch.setattr(Path, "home", lambda: root / "home")
    monkeypatch.setattr(
        spec_candidate, "_source_commit", lambda: "" if case == "no_revision" else REV
    )
    expected = _setup(root, case, REV)
    workspace = root / "workspace"
    cmd = ["snapshot", PID, "--dry-run", "--candidate-dir", str(root / "candidate"), "--json"]
    if case != "unpinned":
        cmd += ["--expected-manifest-sha256", expected]
    if case == "apply":
        cmd += ["--apply"]
    before = _snapshot(root)
    result = CliRunner().invoke(project_group, cmd, obj=AppContext(str(workspace)))
    assert before == _snapshot(root)
    assert resolve_spec_vault(workspace).root == root / "bound"
    assert str(root) not in result.output
    if case == "apply":
        assert result.exit_code == 2 and "禁止" in result.output
        return
    assert result.exit_code == (0 if status == "passed" else 1), (result.output, result.exception)
    report = json.loads(result.output)
    assert report["project_id"] == PID and len(report["source_id"]) == 16
    assert report["dry_run"] is True and report["updated"] is False
    assert report["status"] == status and report["content_status"] == content, report
    assert report["checks"]
    if case in {"explicit", "directory_only", "template_only", "duplicate_stack", "conflict"}:
        # Existing project browsing still presents Python in each of these cases.
        visible = ProjectService(str(workspace)).get_project(PID)
        assert visible is not None and visible.stack == "python"
        check = next(c for c in report["checks"] if c["item"] == "project_snapshot")
        assert check["status"] == ("verified" if case == "explicit" else "unverified")
    if case in {"target", "commit"}:
        assert report["target_status"] == "target_mismatch"
