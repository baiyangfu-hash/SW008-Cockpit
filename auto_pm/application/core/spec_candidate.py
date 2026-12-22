"""Read-only verification of one externally pinned, flat specification snapshot."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from pathlib import Path, PureWindowsPath
from typing import Any

import yaml

from auto_pm import __version__
from auto_pm.application.core.pm_session_service import select_pm_session
from auto_pm.application.core.project_scanner import ProjectScanner
from auto_pm.application.core.project_service import ProjectService
from auto_pm.application.core.project_specification import _source_id
from auto_pm.domain.models import ProjectInfo
from auto_pm.domain.plc.spec_snapshot import parse_spec_snapshot
from auto_pm.domain.spec.core.vault import resolve_spec_vault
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


def _source_commit() -> str:
    """Only the product source checkout can testify to its own Git revision."""
    root = Path(__file__).resolve().parents[3]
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


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    # Reading the bytes can update atime. Compare identity, length and modification instead.
    return info.st_dev, info.st_ino, info.st_nlink, info.st_size, info.st_mtime_ns


def _inventory(root: Path) -> dict[str, tuple[int, ...]]:
    # Enumerate actual direct children. Never join a path supplied by the manifest.
    if ".." in root.parts:
        raise ValueError
    for parent in (*reversed(root.parents), root):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError
    files = {p.name: p.lstat() for p in root.iterdir()}
    if len(files) != 3 or not {_MANIFEST, _REGISTRY} <= files.keys():
        raise ValueError
    for name, info in files.items():
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or any(char in name for char in "\\:")
            or PureWindowsPath(name).is_reserved()
            or name.endswith((" ", "."))
        ):
            raise ValueError
    return {name: _stamp(info) for name, info in files.items()}


def _read(root: Path, name: str, files: dict[str, tuple[int, ...]]) -> bytes:
    with (root / name).open("rb") as stream:
        if _stamp(os.fstat(stream.fileno())) != files[name]:
            raise ValueError
        data = stream.read()
        if _stamp(os.fstat(stream.fileno())) != files[name]:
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


def _verify_payload(root: Path, expected: str, report: dict[str, Any]) -> dict[str, Any] | None:
    files = _inventory(root)
    raw = _read(root, _MANIFEST, files)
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
        return None
    if digest != expected:
        report["checks"].append({"item": "manifest", "status": "digest_mismatch"})
        report["content_status"] = "digest_mismatch"
        return None
    report["checks"].append({"item": "manifest", "status": "verified"})
    manifest = _object(raw)
    members = manifest.get("members")
    if (
        set(manifest) != _FIELDS
        or not isinstance(members, dict)
        or members.keys() != files.keys() - {_MANIFEST}
        or not all(isinstance(d, str) and _SHA.fullmatch(d) for d in members.values())
        or not isinstance(manifest["synthetic_only"], bool)
        or not all(
            isinstance(manifest[k], str) and manifest[k].strip()
            for k in _FIELDS - {"members", "synthetic_only", "target"}
        )
        or not _SHA.fullmatch(manifest["source_bundle_sha256"])
    ):
        raise ValueError
    doc = next(name for name in files if name not in {_MANIFEST, _REGISTRY})
    if not doc.lower().endswith(".md"):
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
    if files != _inventory(root):
        raise ValueError
    if report["content_status"] == "digest_mismatch":
        return None
    report["content_status"] = "verified"
    report["target_status"] = _target(manifest["target"])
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
        or not {"number", "owner", "title", "last_verified"} <= entry.keys()
    ):
        raise ValueError
    metadata = _metadata(payload[doc])
    if (
        metadata.get("spec_id", metadata.get("id")) != sid
        or metadata.get("id", sid) != sid
        or entry.get("spec_id", sid) != sid
    ):
        raise ValueError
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
    return manifest


def _target(target: Any) -> str:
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


def check_candidate(
    workspace: Path, project_id: str, directory: Path, expected: str
) -> dict[str, Any]:
    """Never adopt a candidate. Content integrity, target and project locks are separate."""
    report: dict[str, Any] = {
        "project_id": "",
        "source_id": "",
        "manifest_sha256": "",
        "checks": [],
        "content_status": "unverified",
        "target_status": "unverified",
        "product_version": f"v{__version__}",
        "status": "unverified",
        "dry_run": True,
        "updated": False,
    }
    checks = report["checks"]
    try:
        vault = resolve_spec_vault(workspace)
        if vault.status() == "ready":
            report["source_id"] = _source_id(vault)
        project = ProjectService(str(workspace)).get_project(project_id)
        if project is None or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", project_id):
            raise ValueError
        report["project_id"] = project_id
        session = select_pm_session(Path(project.path), project_id)
        locks = parse_spec_snapshot(str(session))
    except (ValueError, OSError, RuntimeError):
        checks.append({"item": "project", "status": "unverified"})
        return report
    try:
        manifest = _verify_payload(directory.absolute(), expected.lower(), report)
    except (OSError, RuntimeError, ValueError, yaml.YAMLError, OverflowError):
        checks.append({"item": "structure", "status": "invalid_structure"})
        manifest = None
    if manifest:
        domain = _declared_domain(project)
        if not report["source_id"] or not locks or not domain:
            status = "unverified"
        elif manifest["domain"] != domain:
            status = "domain_mismatch"
        elif set(locks) != {manifest["spec_id"]}:
            status = "missing_spec"
        elif locks[manifest["spec_id"]] != manifest["version"]:
            status = "version_mismatch"
        else:
            status = "verified"
        check = {"item": "project_snapshot", "status": status}
        if not domain:
            check["reason"] = "工程技术栈未明确声明或来源冲突，请核对原工程登记与技术栈。"
        checks.append(check)
    report["status"] = next((c["status"] for c in checks if c["status"] != "verified"), "passed")
    return report
