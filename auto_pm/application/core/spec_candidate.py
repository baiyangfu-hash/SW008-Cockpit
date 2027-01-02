"""Read-only verification of one externally pinned specification snapshot."""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import re
import stat
import sysconfig
import unicodedata
from datetime import date
from email.parser import BytesHeaderParser
from pathlib import Path, PureWindowsPath
from typing import Any

import yaml

import auto_pm
from auto_pm import __version__
from auto_pm.application.core.pm_session_service import select_pm_session
from auto_pm.application.core.project_scanner import ProjectScanner
from auto_pm.application.core.project_service import ProjectService
from auto_pm.application.core.project_specification import _source_id
from auto_pm.domain.models import ProjectInfo
from auto_pm.domain.plc.spec_snapshot import parse_spec_snapshot
from auto_pm.domain.spec.core.adoption_ledger import has_adoption_ledger, load_adoption_ledger
from auto_pm.domain.spec.core.vault import SpecVaultError, resolve_spec_vault
from auto_pm.infrastructure.control_root_guard import clean_git_environment, is_link_like
from auto_pm.infrastructure.git_timeout import run_git_bounded_strict_text

_MANIFEST = "manifest.json"
_REGISTRY = "spec_registry.json"
_SHA = re.compile(r"[0-9a-f]{64}")
_VERSION = re.compile(r"[Vv]?\d+(?:\.\d+)+")
_FIELDS = {
    "bundle_id",
    "domain",
    "members",
    "snapshot_id",
    "source_bundle_sha256",
    "spec_id",
    "synthetic_only",
    "target",
    "version",
}


def _installed_commit(root: Path) -> str:
    """Check this distribution's local consistency, not the publisher's authenticity."""
    info = f"auto_pm-{__version__}.dist-info"
    record = f"{info}/RECORD"
    metadata = f"{info}/METADATA"
    identity = f"{info}/extra_metadata/product.json"
    names = (
        identity,
        metadata,
        "auto_pm/__init__.py",
        "auto_pm/application/core/spec_candidate.py",
    )
    try:
        if [p.name for p in root.glob("auto_pm-*.dist-info")] != [info]:
            return ""
        files = {name: _ordinary(root / name) for name in (*names, record)}
        rows = csv.reader(io.StringIO(_read(root, record, files).decode("utf-8")), strict=True)
        # Only read fixed paths. RECORD can also refer to console scripts outside site-packages.
        rows_by_name: dict[str, tuple[str, str]] = {}
        for path, digest, size in rows:
            if path in rows_by_name:
                return ""
            rows_by_name[path] = digest, size
        if rows_by_name.get(record) != ("", ""):
            return ""
        data = {name: _read(root, name, files) for name in names}
        for name, raw in data.items():
            encoded = base64.urlsafe_b64encode(hashlib.sha256(raw).digest()).decode().rstrip("=")
            if rows_by_name.get(name) != (f"sha256={encoded}", str(len(raw))):
                return ""
        headers = BytesHeaderParser().parsebytes(data[metadata])
        if headers.get_all("Name") != ["auto-pm"] or headers.get_all("Version") != [__version__]:
            return ""
        detail = _object(data[identity])
        commit = detail.get("commit")
        if (
            set(detail) == {"product", "version", "commit"}
            and detail["product"] == "SW008-Cockpit"
            and detail["version"] == __version__
            and isinstance(commit, str)
            and re.fullmatch("[a-f0-9]{40}", commit)
            and all(_ordinary(root / name) == stamp for name, stamp in files.items())
        ):
            return commit
    except (OSError, RuntimeError, ValueError, csv.Error):
        return ""
    return ""


def _source_commit() -> str:
    """Use the loaded package's installation or its own clean source checkout."""
    root = Path(__file__).absolute().parents[3]
    if root in {Path(sysconfig.get_path(key)) for key in ("purelib", "platlib")}:
        if Path(auto_pm.__file__).absolute() != root / "auto_pm/__init__.py":
            return ""
        return _installed_commit(root)
    if (
        root.name.casefold() in {"site-packages", "dist-packages"}
        or (root / f"auto_pm-{__version__}.dist-info").exists()
    ):
        return ""
    root = root.resolve()
    if not (root / ".git").exists() or not (root / "pyproject.toml").is_file():
        return ""
    env = dict(clean_git_environment(), GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1")
    try:
        changes = run_git_bounded_strict_text(
            [
                "git",
                "-C",
                str(root),
                "status",
                "--porcelain",
                "--",
                "auto_pm",
                "main.py",
                "pyproject.toml",
            ],
            default_timeout=5,
            error_cls=ValueError,
            where=root,
            capture_output=True,
            env=env,
        )
        if changes.returncode or changes.stdout or changes.stderr:
            return ""
        result = run_git_bounded_strict_text(
            ["git", "-C", str(root), "rev-parse", "--verify", "HEAD^{commit}"],
            default_timeout=5,
            error_cls=ValueError,
            where=root,
            capture_output=True,
            env=env,
        )
        return result.stdout.strip() if result.returncode == 0 and not result.stderr else ""
    except (ValueError, OSError):
        return ""


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _object(data: bytes) -> dict[str, Any]:
    obj = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_unique)
    if not isinstance(obj, dict):
        raise ValueError
    return obj


def _stamp(info: os.stat_result, *, cross_api: bool = False) -> tuple[int, ...]:
    # Reading the bytes can update atime. Compare identity, length and modification instead.
    # Windows 3.12 can report creation and change times under the same ctime name.
    # Use birth time across APIs only. Keep full ctime checks within each API.
    timestamp = info.st_ctime_ns
    if cross_api and os.name == "nt":
        timestamp = getattr(info, "st_birthtime_ns", timestamp)
    return (
        info.st_dev,
        info.st_ino,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        timestamp,
        info.st_mode,
    )


def _directory(root: Path) -> None:
    if ".." in root.parts:
        raise ValueError
    for parent in (*reversed(root.parents), root):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or is_link_like(parent):
            raise ValueError


def _ordinary(path: Path) -> tuple[int, ...]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or is_link_like(path):
        raise ValueError
    return _stamp(info)


def _inventory(root: Path) -> tuple[dict[str, tuple[int, ...]], dict[str, tuple[int, ...]]]:
    """Follow only the one observed chain of directories leading to the one document."""
    _directory(root)
    files: dict[str, tuple[int, ...]] = {}
    folders: dict[str, tuple[int, ...]] = {}
    folder = root
    while True:
        current = folder.lstat()
        if not stat.S_ISDIR(current.st_mode) or is_link_like(folder):
            raise ValueError
        folders[folder.relative_to(root).as_posix()] = _stamp(current)
        names: set[str] = set()
        child = None
        limit = 3 if folder == root else 1
        for path in folder.iterdir():
            if len(names) == limit:
                raise ValueError
            name = path.name
            key = unicodedata.normalize("NFC", name).casefold()
            if (
                key in names
                or any(ord(c) < 32 or c in '\\:*?"<>|' for c in name)
                or PureWindowsPath(name).is_reserved()
                or name.endswith((" ", "."))
                or is_link_like(path)
            ):
                raise ValueError
            names.add(key)
            relative = path.relative_to(root).as_posix()
            if stat.S_ISDIR(path.lstat().st_mode):
                if child is not None:
                    raise ValueError
                child = path
            else:
                files[relative] = _ordinary(path)
        if len(names) != limit:
            raise ValueError
        if child is None:
            break
        folder = child
    if len(files) != 3 or not {_MANIFEST, _REGISTRY} <= files.keys():
        raise ValueError
    return files, folders


def _read(root: Path, name: str, files: dict[str, tuple[int, ...]]) -> bytes:
    path = root / name
    _directory(path.parent)
    if _ordinary(path) != files[name]:
        raise ValueError
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        current = path.lstat()
        if _stamp(current) != files[name] or _stamp(opened, cross_api=True) != _stamp(
            current, cross_api=True
        ):
            raise ValueError
        data = stream.read()
        if _stamp(os.fstat(stream.fileno())) != _stamp(opened) or _ordinary(path) != files[name]:
            raise ValueError
        return data


def _metadata(raw: bytes) -> dict[str, str]:
    lines = raw.decode("utf-8-sig").splitlines()
    if not lines or lines[0].strip() != "---":
        raise ValueError
    end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() in ("---", "...")), 0)
    if not end or not any(line.strip() for line in lines[end + 1 :]):
        raise ValueError
    return _scalar_fields("\n".join(lines[1:end]))


def _scalar_fields(text: str) -> dict[str, str]:
    node = yaml.compose(text, Loader=yaml.SafeLoader)
    if not isinstance(node, yaml.MappingNode):
        raise ValueError
    values: dict[str, str] = {}
    for key, value in node.value:
        if not isinstance(key, yaml.ScalarNode) or key.value in values or key.value == "<<":
            raise ValueError
        values[key.value] = value.value if isinstance(value, yaml.ScalarNode) else ""
    return values


def _strings(obj: dict[str, Any], keys: set[str]) -> bool:
    return all(isinstance(obj.get(k), str) and obj[k].strip() for k in keys)


def _validate_manifest_v1(manifest: dict[str, Any]) -> None:
    strings = {
        "approval_status",
        "bundle_id",
        "domain",
        "snapshot_id",
        "source_commit",
        "source_document_blob",
        "source_registry_sha256",
        "spec_id",
        "version",
    }
    # Missing target evidence is reported separately. It can never pass _target.
    target = manifest.get("target")
    if (
        type(manifest["schema_version"]) is not int
        or manifest["schema_version"] != 1
        or set(manifest) - {"target"}
        != strings | {"schema_version", "candidate_only", "synthetic_only", "members"}
        or not _strings(manifest, strings)
        or manifest["candidate_only"] is not True
        or manifest["synthetic_only"] is not False
        or manifest["approval_status"] != "not_granted"
        or not all(_SHA.fullmatch(manifest[k]) for k in ("bundle_id", "source_registry_sha256"))
        or not all(
            re.fullmatch("[0-9a-f]{40}", manifest[k])
            for k in ("source_commit", "source_document_blob")
        )
        or (isinstance(target, dict) and target.keys() - {"product", "version", "commit"})
    ):
        raise ValueError


def _validate_projection(
    registry: dict[str, Any], entry: dict[str, Any], metadata: dict[str, str], sid: str
) -> None:
    strings = {
        "canonical_path",
        "domain",
        "lifecycle",
        "number",
        "sub_domain",
        "title",
        "type_prefix",
        "version",
    }
    if (
        not _strings(registry, {"last_updated", "version"})
        or date.fromisoformat(registry["last_updated"]).isoformat() != registry["last_updated"]
        or set(entry) != strings | {"tags", "replaces", "replaced_by"}
        or not _strings(entry, strings)
        or not re.fullmatch("[0-9]+", entry["number"])
        or not isinstance(entry["tags"], list)
        or not all(isinstance(t, str) and t.strip() for t in entry["tags"])
        or entry["replaces"] != []
        or entry["replaced_by"] != []
        or metadata.get("spec_id") != sid
        or any(metadata.get(k) != entry[k] for k in ("canonical_path", "lifecycle"))
        or not metadata.get("domain")
        or not metadata.get("version")
        or any(metadata[k] != entry[k] for k in ("number", "type_prefix") if k in metadata)
    ):
        raise ValueError


def _verify_payload_with_document(
    root: Path, expected: str, report: dict[str, Any]
) -> tuple[dict[str, Any] | None, bytes | None, str]:
    _directory(root)
    root_stamp = _stamp(root.lstat())
    initial = _ordinary(root / _MANIFEST)
    raw = _read(root, _MANIFEST, {_MANIFEST: initial})
    digest = hashlib.sha256(raw).hexdigest()
    report["manifest_sha256"] = digest
    if not _SHA.fullmatch(expected):
        report["checks"].append(
            {
                "item": "manifest",
                "status": "unverified",
                "reason": "请从独立可信回执提供清单 SHA-256，不能从候选目录自取。",
            }
        )
        return None, None, ""
    if digest != expected:
        report["checks"].append({"item": "manifest", "status": "digest_mismatch"})
        report["content_status"] = "digest_mismatch"
        return None, None, ""
    report["checks"].append({"item": "manifest", "status": "verified"})
    manifest = _object(raw)
    versioned = "schema_version" in manifest
    if versioned:
        _validate_manifest_v1(manifest)
        report.update(schema_version=1, candidate_only=True, approval_status="not_granted")
    elif (
        set(manifest) != _FIELDS
        or manifest["synthetic_only"] is not True
        or not _strings(manifest, _FIELDS - {"members", "synthetic_only", "target"})
        or not _SHA.fullmatch(manifest["source_bundle_sha256"])
    ):
        raise ValueError
    files, folders = _inventory(root)
    members = manifest.get("members")
    if (
        folders["."] != root_stamp
        or files[_MANIFEST] != initial
        or not isinstance(members, dict)
        or members.keys() != files.keys() - {_MANIFEST}
        or not all(isinstance(d, str) and _SHA.fullmatch(d) for d in members.values())
    ):
        raise ValueError
    doc = next(name for name in files if name not in {_MANIFEST, _REGISTRY})
    if not doc.lower().endswith(".md") or (not versioned and "/" in doc):
        raise ValueError
    payload = {}
    for name, label in ((_REGISTRY, "registry"), (doc, "document")):
        data = _read(root, name, files)
        valid = hashlib.sha256(data).hexdigest() == members[name]
        report["checks"].append(
            {"item": label, "status": "verified" if valid else "digest_mismatch"}
        )
        if not valid:
            report["content_status"] = "digest_mismatch"
        payload[name] = data
    if (files, folders) != _inventory(root):
        raise ValueError
    if report["content_status"] == "digest_mismatch":
        return None, None, ""
    report["content_status"] = "verified"
    report["target_status"] = _target(manifest.get("target"), versioned=versioned)
    report["synthetic_only"] = manifest["synthetic_only"]
    report["checks"].append({"item": "target", "status": report["target_status"]})
    registry = _object(payload[_REGISTRY])
    specs = registry.get("specs")
    sid = manifest["spec_id"]
    if (
        set(registry) != {"last_updated", "specs", "version"}
        or not isinstance(specs, dict)
        or set(specs) != {sid}
    ):
        raise ValueError
    entry = specs[sid]
    if (
        not isinstance(entry, dict)
        or entry.get("canonical_path") != doc
        or entry.get("lifecycle") not in ("stable", "active")
        or (not versioned and not {"number", "owner", "title", "last_verified"} <= entry.keys())
    ):
        raise ValueError
    metadata = _metadata(payload[doc])
    if (
        metadata.get("spec_id", metadata.get("id")) != sid
        or metadata.get("id", sid) != sid
        or entry.get("spec_id", sid) != sid
    ):
        raise ValueError
    if versioned:
        _validate_projection(registry, entry, metadata, sid)
        _record_source_evidence(manifest, payload[doc], report)
    version, domain = manifest["version"], manifest["domain"]
    report["checks"].extend(
        [
            {
                "item": "version",
                "status": "verified"
                if (
                    _VERSION.fullmatch(version)
                    and entry.get("version") == version == metadata.get("version")
                )
                else "version_mismatch",
            },
            {
                "item": "domain",
                "status": "verified"
                if (entry.get("domain") == domain == metadata.get("domain", domain))
                else "domain_mismatch",
            },
        ]
    )
    if (files, folders) != _inventory(root):
        report["content_status"] = "unverified"
        report.pop("source_evidence", None)
        raise ValueError
    doc_bytes = payload[doc]
    return manifest, doc_bytes, hashlib.sha256(doc_bytes).hexdigest()


def _verify_payload(root: Path, expected: str, report: dict[str, Any]) -> dict[str, Any] | None:
    manifest, _, _ = _verify_payload_with_document(root, expected, report)
    return manifest


def _record_source_evidence(manifest: dict[str, Any], raw: bytes, report: dict[str, Any]) -> None:
    target = manifest.get("target")
    if (
        isinstance(target, dict)
        and _strings(target, {"version", "product", "commit"})
        and re.fullmatch("[0-9a-f]{40}", target["commit"])
    ):
        report["schema_status"] = "verified"
    report["unavailable_fields"] = [
        "owner",
        "last_verified",
        "source_bundle_sha256",
        "registry_entry.spec_id",
    ]
    # Only the projection and the document bytes are present, never the upstream objects.
    blob = hashlib.sha1(f"blob {len(raw)}\0".encode() + raw, usedforsecurity=False).hexdigest()
    blob_status = "verified" if blob == manifest["source_document_blob"] else "digest_mismatch"
    report["source_evidence"] = {
        "registry_projection": "verified",
        "source_document_blob": blob_status,
        "source_registry_sha256": "unverified",
        "source_commit": "unverified",
        "bundle_id": "unverified",
    }
    report["checks"].append({"item": "source_document_blob", "status": blob_status})


def _target(target: Any, *, versioned: bool) -> str:
    if versioned:
        if not isinstance(target, dict) or not _strings(target, {"product", "version", "commit"}):
            return "unverified"
        if target["product"] != "SW008-Cockpit":
            return "target_mismatch"
        target = {"version": target["version"], "commit": target["commit"]}
    if (
        not isinstance(target, dict)
        or set(target) != {"version", "commit"}
        or not isinstance(target["commit"], str)
        or not re.fullmatch("[a-f0-9]{40}", target["commit"])
    ):
        return "unverified"
    if not isinstance(target["version"], str) or not target["version"]:
        return "unverified"
    if target["version"] != f"v{__version__}":
        return "target_mismatch"
    commit = _source_commit()
    if not commit:
        return "unverified"
    return "verified" if target["commit"] == commit else "target_mismatch"


def _declared_domain(project: ProjectInfo) -> str:
    """Only explicit, consistent project-root evidence can establish Python or PLC."""
    root = Path(project.path)
    declarations: set[str] = set()
    try:
        for name in (ProjectScanner.COPIER_ANSWERS_FILE, ProjectScanner.PLC_JSON_FILE):
            marker = root / name
            try:
                info = marker.lstat()
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode) or is_link_like(marker):
                return ""
            raw = _read(root, name, {name: _stamp(info)})
            if name == ProjectScanner.COPIER_ANSWERS_FILE:
                fields = _scalar_fields(raw.decode("utf-8-sig"))
                if fields.get("project_id") != project.project_id:
                    return ""
                declarations.add(fields.get("stack", ""))
            else:
                plc = _object(raw)
                if plc.get("name") != project.project_id or plc.get("stack", "plc") != "plc":
                    return ""
                declarations.add("plc")
    except (OSError, ValueError, RuntimeError, yaml.YAMLError):
        return ""
    # The scanner may fill stack from a folder or template name. Never use it alone.
    if project.source not in {"copier", "plc_json"} or declarations != {project.stack}:
        return ""
    return project.stack if project.stack in {"python", "plc"} else ""


def _base_candidate_report() -> dict[str, Any]:
    return {
        "project_id": "",
        "source_id": "",
        "manifest_sha256": "",
        "checks": [],
        "content_status": "unverified",
        "target_status": "unverified",
        "project_status": "unverified",
        "approval_status": "unverified",
        "metadata_status": "unverified",
        "schema_status": "unverified",
        "adoption_allowed": False,
        "verification_scope": "candidate_preflight_only",
        "product_version": f"v{__version__}",
        "status": "unverified",
        "dry_run": True,
        "updated": False,
    }


def check_candidate(
    workspace: Path, project_id: str, directory: Path, expected: str
) -> dict[str, Any]:
    """Never adopt a candidate. Content integrity, target and project locks are separate."""
    report = _base_candidate_report()
    checks = report["checks"]
    try:
        vault = resolve_spec_vault(workspace)
        if vault.status() == "ready":
            report["source_id"] = _source_id(vault)
        project = ProjectService(str(workspace)).get_project(project_id)
        if project is None or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", project_id):
            raise ValueError
        report["project_id"] = project_id
        project_root = Path(project.path)
        from_ledger = has_adoption_ledger(project_root)
        if from_ledger:
            ledger = load_adoption_ledger(project_root)
            if ledger is None or ledger.project_id != project_id:
                raise ValueError
            locks = {sid: binding.version for sid, binding in ledger.active_bindings.items()}
            ledger_domain = ledger.declared_domain
        else:
            session = select_pm_session(project_root, project_id)
            locks = parse_spec_snapshot(str(session))
            ledger_domain = ""
    except (ValueError, OSError, RuntimeError):
        checks.append({"item": "project", "status": "unverified"})
        return report
    try:
        manifest = _verify_payload(directory.absolute(), expected.lower(), report)
    except (OSError, RuntimeError, ValueError, yaml.YAMLError, OverflowError):
        report["schema_status"] = "unverified"
        checks.append({"item": "structure", "status": "invalid_structure"})
        manifest = None
    if manifest:
        domain = _declared_domain(project)
        if (
            not report["source_id"]
            or not locks
            or not domain
            or (from_ledger and ledger_domain != domain)
        ):
            status = "unverified"
        elif manifest["domain"] != domain:
            status = "domain_mismatch"
        elif (
            (manifest["spec_id"] not in locks)
            if from_ledger
            else (set(locks) != {manifest["spec_id"]})
        ):
            status = "missing_spec"
        elif locks[manifest["spec_id"]] != manifest["version"]:
            status = "version_mismatch"
        else:
            status = "verified"
        check = {"item": "project_snapshot", "status": status}
        if not domain:
            check["reason"] = "工程技术栈未明确声明或来源冲突，请核对原工程登记与技术栈。"
        checks.append(check)
        report["project_status"] = status
    report["status"] = next((c["status"] for c in checks if c["status"] != "verified"), "passed")
    return report


def verify_candidate_for_adoption(
    workspace: Path, project_id: str, directory: Path, expected: str
) -> dict[str, Any]:
    """Run full TOCTOU-isolated candidate verification for explicit project adoption without PM_SESSION."""
    report = _base_candidate_report()
    try:
        vault = resolve_spec_vault(workspace)
        if vault.status() == "ready":
            report["source_id"] = _source_id(vault)
        project = ProjectService(str(workspace)).get_project(project_id)
        if project is None or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", project_id):
            raise SpecVaultError(f"无法识别或不存在工程：{project_id}")
        report["project_id"] = project_id
        project_root = Path(project.path)
        domain = _declared_domain(project)
        if not domain:
            raise SpecVaultError("工程技术栈未明确声明或来源冲突，拒绝采用规范。")
        if has_adoption_ledger(project_root):
            ledger = load_adoption_ledger(project_root)
            if ledger is None or ledger.project_id != project_id or ledger.declared_domain != domain:
                raise SpecVaultError("工程采用台账与当前工程身份或声明域不一致")
    except SpecVaultError:
        raise
    except (ValueError, OSError, RuntimeError) as exc:
        raise SpecVaultError(f"工程前置校验失败：{exc}") from exc

    try:
        manifest, doc_bytes, doc_sha256 = _verify_payload_with_document(
            directory.absolute(), expected.lower(), report
        )
    except (OSError, RuntimeError, ValueError, yaml.YAMLError, OverflowError) as exc:
        raise SpecVaultError(f"候选规范包结构或链接校验失败：{exc}") from exc

    if manifest is None or doc_bytes is None or not doc_sha256:
        failed = [
            f"{c.get('item')}:{c.get('status')}"
            for c in report["checks"]
            if c.get("status") != "verified"
        ]
        raise SpecVaultError(f"候选规范包完整性校验未通过（{', '.join(failed) or 'unverified'}）")

    if manifest["domain"] != domain:
        raise SpecVaultError(
            f"候选规范域 {manifest['domain']} 与工程声明域 {domain} 不匹配"
        )
    if report["content_status"] != "verified" or report["target_status"] != "verified":
        raise SpecVaultError(
            f"候选规范核验未通过：content={report['content_status']}, target={report['target_status']}"
        )
    unverified = [
        f"{c.get('item')}:{c.get('status')}"
        for c in report["checks"]
        if c.get("status") != "verified"
    ]
    if unverified:
        raise SpecVaultError(f"候选规范子项核验未通过：{', '.join(unverified)}")

    return {
        "report": report,
        "project_root": project_root,
        "declared_domain": domain,
        "spec_id": str(manifest["spec_id"]),
        "version": str(manifest["version"]),
        "domain": str(manifest["domain"]),
        "manifest_sha256": str(report["manifest_sha256"]),
        "document_sha256": doc_sha256,
        "document_bytes": doc_bytes,
    }
