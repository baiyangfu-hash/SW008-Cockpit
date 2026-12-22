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


def _schema_one(root: Path, case: str, revision: str) -> str:
    """Test-only wire format. No external spec, identity or approved artifact."""
    _setup(root, "ok", revision)
    candidate = root / "v1"
    rel = "单元夹具/示例/试件.md"
    doc = candidate / rel
    doc.parent.mkdir(parents=True)
    body = (
        f"---\r\nspec_id: {SPEC}\r\nversion: {VERSION}\r\ndomain: python\r\n"
        f"canonical_path: {rel}\r\nlifecycle: stable\r\n---\r\nunit item A\r\n"
    ).encode()
    if case == "body_path":
        body = body.replace(rel.encode(), b"elsewhere.md")
    if case == "lifecycle":
        body = body.replace(b"stable", b"active")
    if case == "identifier":
        body = body.replace(SPEC.encode(), b"UNIT-826")
    entry: dict[str, Any] = {
        "canonical_path": rel,
        "version": VERSION,
        "domain": "python",
        "sub_domain": "unit",
        "type_prefix": "UNIT",
        "number": "825",
        "title": "example",
        "lifecycle": "stable",
        "tags": ["unit"],
        "replaces": [],
        "replaced_by": [],
    }
    if case == "version":
        entry["version"] = "V3.3.0"
    if case == "domain":
        entry["domain"] = "plc"
    if case == "outside":
        entry["canonical_path"] = "../unit.md"
    if case == "array":
        entry["tags"] = "unit"
    if case == "extra_key":
        entry["owner"] = "unexpected"
    registry = _json({"specs": {SPEC: entry}, "last_updated": "2099-01-01", "version": "1.0.0"})
    if case == "duplicate_key":
        registry = b'{"specs":{},' + registry[1:]
    members = {"spec_registry.json": _sha(registry), rel: _sha(body)}
    if case in {"absolute", "dot", "backslash", "drive", "empty_segment", "parent"}:
        wrong = {
            "absolute": "/" + rel,
            "dot": "./" + rel,
            "drive": "C:/" + rel,
            "backslash": rel.replace("/", "\\"),
            "empty_segment": rel.replace("/", "//"),
            "parent": "../" + rel,
        }
        members[wrong[case]] = members.pop(rel)
    manifest: dict[str, Any] = {
        "schema_version": 1,
        "candidate_only": True,
        "synthetic_only": False,
        "approval_status": "not_granted",
        "bundle_id": _sha(b"test corpus ID"),
        "domain": "python",
        "spec_id": SPEC,
        "version": VERSION,
        "snapshot_id": "test-only",
        "members": members,
        "source_commit": "d" * 40,
        "source_document_blob": hashlib.sha1(
            b"blob %d\x00" % len(body) + body, usedforsecurity=False
        ).hexdigest(),
        "source_registry_sha256": _sha(b"not the packaged projection"),
        "target": {"product": "SW008-Cockpit", "version": "v" + __version__, "commit": revision},
    }
    if case == "unversioned":
        del manifest["schema_version"]
    if case == "bool_schema":
        manifest["schema_version"] = True
    if case == "status":
        manifest["approval_status"] = "unknown"
    if case == "blob":
        manifest["source_document_blob"] = "9" * 40
    if case == "bad_bundle":
        manifest["bundle_id"] = "invalid"
    if case == "missing_target":
        del manifest["target"]
    if case == "missing_commit":
        del manifest["target"]["commit"]
    if case == "wrong_product":
        manifest["target"]["product"] = "unit"
    if case == "wrong_commit":
        manifest["target"]["commit"] = "e" * 40
    if case == "wrong_version":
        manifest["target"]["version"] = "v0.0.0"
    if case == "extra_target":
        manifest["target"]["other"] = "extra"
    raw = _json(manifest)
    pin = _sha(raw)
    if case in {"one_byte", "rewrite"}:
        body = body.replace(b"item A", b"item B")
    if case == "rewrite":
        members[rel] = _sha(body)
        raw = _json(manifest)
    (candidate / "manifest.json").write_bytes(raw)
    (candidate / "spec_registry.json").write_bytes(registry)
    if case != "missing_doc":
        doc.write_bytes(body)
    if case == "extra_directory":
        (candidate / "empty").mkdir()
    if case == "extra_file":
        (doc.parent / "unexpected").write_text("extra", encoding="utf-8")
    if case == "collision":
        (candidate / "MANIFEST.JSON").write_bytes(raw)
        # On a case-insensitive volume a distinct file cannot be created.
        if len(list(candidate.iterdir())) == 3:
            (candidate / "manifest.json.duplicate").write_bytes(raw)
    if case == "hard_link":
        (root / "alias.md").hardlink_to(doc)
    if case == "linked_parent":
        original = root / "outside"
        doc.parent.rename(original)
        doc.parent.symlink_to(original, target_is_directory=True)
    return pin


@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("matching", "passed"),
        ("one_byte", "digest_mismatch"),
        ("rewrite", "digest_mismatch"),
        ("no_pin", "unverified"),
        ("missing_commit", "unverified"),
        ("missing_target", "unverified"),
        ("wrong_version", "target_mismatch"),
        ("wrong_product", "target_mismatch"),
        ("wrong_commit", "target_mismatch"),
        ("unknown_revision", "unverified"),
        ("blob", "digest_mismatch"),
        ("version", "version_mismatch"),
        ("domain", "domain_mismatch"),
        *(
            (case, "invalid_structure")
            for case in (
                "unversioned",
                "bool_schema",
                "status",
                "extra_key",
                "duplicate_key",
                "bad_bundle",
                "missing_doc",
                "extra_file",
                "extra_directory",
                "absolute",
                "parent",
                "dot",
                "drive",
                "empty_segment",
                "backslash",
                "outside",
                "body_path",
                "array",
                "lifecycle",
                "identifier",
                "collision",
                "extra_target",
                "hard_link",
                "changed",
            )
        ),
        *([("linked_parent", "invalid_structure")] if os.name != "nt" else []),
    ],
)
def test_versioned_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, status: str
) -> None:
    root = tmp_path.resolve() / "sandbox"
    for key in ("HOME", "USERPROFILE", "APPDATA", "XDG_CONFIG_HOME", "LOCALAPPDATA"):
        monkeypatch.setenv(key, str(root / "home"))
    monkeypatch.setattr(Path, "home", lambda: root / "home")
    monkeypatch.setattr(
        spec_candidate, "_source_commit", lambda: "" if case == "unknown_revision" else REV
    )
    pin = _schema_one(root, case, REV)
    workspace = root / "workspace"
    cmd = ["snapshot", PID, "--dry-run", "--candidate-dir", str(root / "v1"), "--json"]
    if case != "no_pin":
        cmd += ["--expected-manifest-sha256", pin]
    if case == "changed":
        # Simulate a concurrent publisher replacing the manifest after its bytes were read.
        read = spec_candidate._read

        def changing(directory: Path, name: str, files: dict[str, tuple[int, ...]]) -> bytes:
            data = read(directory, name, files)
            if name == "spec_registry.json":
                (directory / "manifest.json").write_bytes(b"{}")
            return data

        monkeypatch.setattr(spec_candidate, "_read", changing)
    before = _snapshot(root)
    result = CliRunner().invoke(project_group, cmd, obj=AppContext(str(workspace)))
    after = _snapshot(root)
    if case == "changed":
        key = str(Path("v1") / "manifest.json")
        assert after.pop(key)[1] == b"{}" and before.pop(key)[1] != b"{}"
    assert before == after
    assert resolve_spec_vault(workspace).root == root / "bound"
    assert result.exit_code == (0 if status == "passed" else 1), (result.output, result.exception)
    assert str(root) not in result.output and "试件.md" not in result.output
    report = json.loads(result.output)
    assert report["status"] == status and not report["adoption_allowed"]
    assert report["dry_run"] and not report["updated"]
    if case in {
        "matching",
        "wrong_product",
        "wrong_commit",
        "unknown_revision",
        "missing_commit",
        "missing_target",
    }:
        assert report["project_status"] == report["content_status"] == "verified"
        assert report["target_status"] == ("verified" if case == "matching" else status)
        assert report["approval_status"] == "not_granted"
        assert report["metadata_status"] == "unverified"
        assert report["source_evidence"] == {
            "source_document_blob": "verified",
            "registry_projection": "verified",
            "source_commit": "unverified",
            "source_registry_sha256": "unverified",
            "bundle_id": "unverified",
        }
    if case == "matching":
        assert report["schema_status"] == "verified"
        assert report["unavailable_fields"] == [
            "owner",
            "last_verified",
            "source_bundle_sha256",
            "registry_entry.spec_id",
        ]
    if case in {"one_byte", "rewrite", "blob"}:
        failure = next(c["item"] for c in report["checks"] if c["status"] == status)
        assert (
            failure
            == {"one_byte": "document", "rewrite": "manifest", "blob": "source_document_blob"}[case]
        )


@pytest.mark.parametrize(
    "case",
    ["ok", "name", "version", "product", "short", "absent", "changed", "duplicate", "wrong_module"],
)
def test_installed_product_record(tmp_path: Path, case: str) -> None:
    """Unit-only file-format checks. No product or project files are rewritten."""
    import base64

    info = f"auto_pm-{__version__}.dist-info"
    metadata = f"{info}/METADATA"
    identity = f"{info}/extra_metadata/product.json"
    module = "auto_pm/application/core/spec_candidate.py"
    records = {
        metadata: f"Name: {'other' if case == 'name' else 'auto-pm'}\nVersion: {__version__}\n".encode(),
        identity: _json(
            {
                "product": "unit" if case == "product" else "SW008-Cockpit",
                "version": "0" if case == "version" else __version__,
                "commit": REV[:8] if case == "short" else REV,
            }
        ),
        "auto_pm/__init__.py": b"unit",
        module: b"test",
    }
    lines = [f"{info}/RECORD,,"]
    for name, raw in records.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        digest = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
        lines.append(f"{name},sha256={digest},{len(raw)}")
    if case == "absent":
        (tmp_path / identity).unlink()
    if case == "changed":
        (tmp_path / identity).write_bytes(records[identity].replace(REV.encode(), b"b" * 40))
    if case == "wrong_module":
        (tmp_path / module).write_bytes(b"edit")
    if case == "duplicate":
        lines.append(lines[2])
    (tmp_path / info / "RECORD").write_text("\n".join(lines), encoding="utf-8")
    assert spec_candidate._installed_commit(tmp_path) == (REV if case == "ok" else "")


@pytest.mark.parametrize("case", ["stable", "other_file", "other_birth", "handle_changed", "path_changed"])
def test_windows_file_snapshots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    """Model different ctime semantics, never substitute a product commit or grant."""
    from types import SimpleNamespace

    path = tmp_path / "ordinary.json"
    path.write_bytes(b"{}")
    expected = path.lstat()
    files = {path.name: spec_candidate._ordinary(path)}
    calls = 0

    def handle_stat(fd: int) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        actual = os.fstat(fd)
        fields = {k: getattr(actual, k) for k in dir(actual) if k.startswith("st_")}
        # Windows 3.12 can expose creation time by path and change time by handle.
        fields["st_birthtime_ns"] = getattr(expected, "st_birthtime_ns", expected.st_ctime_ns)
        fields["st_ctime_ns"] = expected.st_ctime_ns + 100
        if case == "other_file":
            fields["st_ino"] += 1
        if case == "other_birth":
            fields["st_birthtime_ns"] += 100
        if calls == 2:
            if case == "handle_changed":
                fields["st_ctime_ns"] += 100
            if case == "path_changed":
                os.utime(path, ns=(expected.st_atime_ns, expected.st_mtime_ns - 2_000_000_000))
        return SimpleNamespace(**fields)

    # Limit the model to this reader. All path checks and file bytes remain real.
    monkeypatch.setattr(spec_candidate, "os", SimpleNamespace(name="nt", fstat=handle_stat))
    if case == "stable":
        assert spec_candidate._read(tmp_path, path.name, files) == b"{}"
    else:
        with pytest.raises(ValueError):
            spec_candidate._read(tmp_path, path.name, files)
    assert calls == (1 if case in {"other_file", "other_birth"} else 2)
