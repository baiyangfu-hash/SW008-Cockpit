"""Read a pinned, isolated team Git snapshot. Never grant authority or open a ledger."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from auto_pm.contracts.workspace_context import WorkspaceRegistry
from auto_pm.infrastructure.control_root_guard import (
    clean_git_environment,
    require_safe_workspace_path,
)
from auto_pm.infrastructure.git_timeout import run_git_bounded
from auto_pm.infrastructure.personal_workspace import TEAM_REGISTRY

_OID = re.compile("[0-9a-f]{40}")
_RUNTIME = "00_Infrastructure/auto_pm"
# First review scope: explicitly selected requirements and process diagrams only.
_DESIGN = re.compile(r"01_需求与设计/13_软件方案/[\w-]+(?:_REQ\.md|工艺流程图[\w-]*\.mmd)")


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError


def _git(source: Path, *args: str) -> bytes:
    env = clean_git_environment()
    env.update(GIT_ALLOW_PROTOCOL="", GIT_TERMINAL_PROMPT="0")
    result = run_git_bounded(
        [
            "git",
            "--no-optional-locks",
            "--no-replace-objects",
            "--no-lazy-fetch",
            f"--git-dir={source}",
            *args,
        ],
        default_timeout=10,
        error_cls=ValueError,
        where=source,
        capture_output=True,
        env=env,
    )
    _require(result.returncode == 0 and not result.stderr)
    return result.stdout


def _oid(source: Path, expression: str) -> str:
    value = _git(source, "rev-parse", "--verify", expression).decode("ascii").strip()
    _require(_OID.fullmatch(value) is not None)
    return value


def _blob(source: Path, commit: str, path: str) -> tuple[str, bytes]:
    entry = _git(source, "ls-tree", "-z", commit, "--", f":(literal){path}")
    match = re.fullmatch(
        rb"100644 blob ([0-9a-f]{40})\t" + re.escape(path.encode()) + rb"\0", entry
    )
    if not match:
        raise ValueError
    oid = match[1].decode("ascii")
    size = int(_git(source, "cat-file", "-s", oid))
    _require(0 < size <= 4 * 1024 * 1024)
    raw = _git(source, "cat-file", "blob", oid)
    _require(
        len(raw) == size
        and hashlib.sha1(b"blob %d\0" % size + raw, usedforsecurity=False).hexdigest() == oid
    )
    return oid, raw


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(items)
    _require(len(obj) == len(items))
    return obj


def _pointer(source: Path, commit: str) -> dict[str, str]:
    try:
        oid, raw = _blob(source, commit, _RUNTIME + "/active_release.json")
        data = json.loads(raw, object_pairs_hook=_unique)
        _require(isinstance(data, dict) and data.get("schema_version") == "release_pointer.v1")
        release = data.get("release_id")
        _require(
            isinstance(release, str)
            and re.fullmatch(r"\d+\.\d+\.\d+-[a-f0-9]{7,40}", release) is not None
        )
        return {"pointer_blob": oid, "declared_release": release, "payload": "unverified"}
    except ValueError:
        return {"declared_release": "unverified", "payload": "unverified"}


def _review_digest(report: dict[str, Any]) -> str:
    """Bind the review to the evidence, never to display text or a grant."""
    scope = {key: report[key] for key in ("source", "proposal", "history")}
    raw = json.dumps(scope, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(b"takeover-review.v1\0" + raw).hexdigest()


def preview_takeover(
    project_id: str,
    source: Path,
    commit: str,
    target: Path,
    files: tuple[str, ...],
    *,
    expected_review_sha256: str | None = None,
) -> dict[str, Any]:
    """Only a review list. No disposition input, apply mode or writable counterpart."""
    result: dict[str, Any] = {
        "status": "unverified",
        "dry_run": True,
        "updated": False,
        "takeover_allowed": False,
        "authority_inherited": False,
        "new_identity": None,
        "new_ledger": None,
        "review_status": "unverified",
        "governance_disposition": "unverified",
    }
    try:
        _require(re.fullmatch(r"DJ-[0-9]{4}-[0-9]{3,6}", project_id) is not None)
        _require(_OID.fullmatch(commit) is not None)
        _require(source.is_absolute() and target.is_absolute())
        source = require_safe_workspace_path(source.anchor, source, label="来源")
        target = require_safe_workspace_path(target.anchor, target, label="目标")
        _require(not target.is_relative_to(source) and not source.is_relative_to(target))
        _require(target.parent.is_dir())
        try:
            target.lstat()
        except FileNotFoundError:
            pass
        else:
            raise ValueError
        _require(0 < len(files) <= 32 and len({p.casefold() for p in files}) == len(files))
        _require(
            all(
                _DESIGN.fullmatch(p)
                and not re.search(r"口令|密码|密钥|凭据|secret|token|password|credential", p, re.I)
                for p in files
            )
        )
        _require(_git(source, "rev-parse", "--is-bare-repository").strip() == b"true")
        _require(_oid(source, commit + "^{commit}") == commit)
        root_tree = _oid(source, commit + "^{tree}")
        registry_oid, raw = _blob(source, commit, TEAM_REGISTRY.as_posix())
        data = json.loads(raw, object_pairs_hook=_unique)
        _require(isinstance(data, dict) and data.get("schema_version") == "workspace-registry.v1")
        registry = WorkspaceRegistry.model_validate(data)
        folder = f"0100_PLC自动化/{project_id}"
        matches = [
            r
            for r in registry.projects
            if r.project_id.casefold() == project_id.casefold()
            or r.project_root.casefold() == folder.casefold()
        ]
        _require(len(matches) == 1)
        row = matches[0]
        control = TEAM_REGISTRY.parent.name.split("_", 1)[0]
        _require(
            row.project_id == project_id and row.project_root == row.development_root == folder
        )
        _require(
            row.control_project_id == control
            and row.control_pm_session
            == f"{TEAM_REGISTRY.parent.as_posix()}/PM_SESSION_{control}.md"
        )
        _require(row.runtime_root == _RUNTIME and row.status in {"", "active"})
        subtree = _oid(source, f"{commit}:{folder}")
        selected = []
        for name in sorted(files):
            blob, content = _blob(source, commit, f"{folder}/{name}")
            selected.append(
                {
                    "path": name,
                    "git_blob": blob,
                    "bytes": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            )
        result.update(
            status="blocked",
            reason="governance_disposition_unverified",
            source={
                "project_id": project_id,
                "control_project_id": control,
                "commit": commit,
                "tree": root_tree,
                "project_tree": subtree,
                "registry_blob": registry_oid,
                "registry_sha256": hashlib.sha256(raw).hexdigest(),
                "runtime": _pointer(source, commit),
            },
            proposal={
                "relation": "new_independent_project",
                "target_path_sha256": hashlib.sha256(str(target).encode()).hexdigest(),
                "files": selected,
                "scope": "selected_design_documents_only",
                "excluded": [
                    "all_other_files",
                    "governance",
                    "credentials",
                    "runtime",
                    "ledger",
                    "workstations",
                ],
            },
            history={"ledger": "unverified", "spec_snapshot": "unverified", "restore": False},
            next_step="停止接手。由原治理负责人核定处置、目标和文件范围。新业务须另建身份、账本、工位，重新核验规范并批准范围。旧历史仅保全。",
        )
        digest = _review_digest(result)
        result.update(
            review_schema="takeover-review.v1", review_sha256=digest, review_status="not_provided"
        )
        if expected_review_sha256 is not None:
            if (
                re.fullmatch("[0-9a-f]{64}", expected_review_sha256)
                and digest == expected_review_sha256
            ):
                result["review_status"] = "matched"
            else:
                result.update(
                    review_status="mismatch",
                    reason="review_scope_mismatch",
                    next_step="停止接手。原审阅依据失效，请重新核对来源、治理归属、选定文件及摘要和目标路径。范围一致也不代表已获批准。",
                )
    except (OSError, RuntimeError, ValueError):
        result.update(
            reason="unverified_input",
            next_step="停止接手。核对原提交、团队登记、指定设计文件和独立未使用的目标路径。",
        )
    return result
