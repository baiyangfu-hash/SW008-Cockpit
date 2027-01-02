"""Path-free coverage reports from the selected read-only specification vault and project ledger."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any, NotRequired, TypedDict

from auto_pm.application.core.pm_session_service import select_pm_session
from auto_pm.application.core.project_scanner import ProjectScanner
from auto_pm.contracts.business_type import get_business_type
from auto_pm.contracts.project_id import is_project_id
from auto_pm.domain.plc.spec_snapshot import check_project_snapshot
from auto_pm.domain.spec.core.adoption_ledger import (
    has_adoption_ledger,
    load_adoption_ledger,
    read_verified_snapshot,
)
from auto_pm.domain.spec.core.vault import (
    SpecDocumentError,
    SpecVault,
    SpecVaultError,
    inspect_vault_document,
    read_agent_spec_documents,
    read_vault_registry,
    resolve_spec_vault,
)
from auto_pm.infrastructure.control_root_guard import (
    ControlRootGuardError,
    require_safe_workspace_path,
)


class SpecificationItem(TypedDict):
    spec_id: str
    domain: str
    version: str
    status: str


class ProjectBaseline(TypedDict):
    source: str
    status: str
    items: list[dict[str, str]]
    historical_content_verification: NotRequired[str]


class SpecificationReport(TypedDict):
    source: str
    source_id: str
    source_status: str
    verification: str
    applicable: list[SpecificationItem]
    missing: list[str]
    baseline: NotRequired[ProjectBaseline]


class OrderSpecifications(TypedDict):
    approved_specifications: list[dict[str, str]]
    specification_verification: str
    specification_evidence: dict[str, str]


def scope_spec_domains(stack: str, *, business_type: str = "") -> frozenset[str]:
    value = stack.lower()
    if value in {"python", "plc"}:
        return frozenset({value})
    controlled = get_business_type(business_type)
    if controlled is not None:
        return controlled.spec_domains
    return frozenset({"python", "plc"})


def _path_source_id(root: Path) -> str:
    return hashlib.sha256(os.fsencode(os.path.normcase(str(root.absolute())))).hexdigest()[:16]


def _inspect_adoption_ledger(
    project_root: Path, domains: frozenset[str], *, required: bool
) -> SpecificationReport:
    source_id = _path_source_id(project_root)
    try:
        ledger = load_adoption_ledger(project_root)
    except SpecVaultError:
        return {
            "source": "adoption_ledger",
            "source_id": source_id,
            "source_status": "unreadable",
            "verification": "unverified",
            "applicable": [],
            "missing": sorted(domains) if required else [],
        }
    if ledger is None:
        return {
            "source": "adoption_ledger",
            "source_id": source_id,
            "source_status": "unbound",
            "verification": "unverified" if required else "not_applicable",
            "applicable": [],
            "missing": sorted(domains) if required else [],
        }
    items: list[SpecificationItem] = []
    covered: set[str] = set()
    for spec_id, binding in sorted(ledger.active_bindings.items()):
        if binding.domain not in domains:
            continue
        pinned = ledger.pinned_snapshots.get(f"{spec_id}@{binding.version}")
        if pinned is None:
            status = "missing_snapshot"
        else:
            try:
                read_verified_snapshot(project_root, pinned)
                status = "verified"
            except SpecVaultError:
                status = "unreadable_document"
        items.append(
            {
                "spec_id": spec_id,
                "domain": binding.domain,
                "version": binding.version,
                "status": status,
            }
        )
        covered.add(binding.domain)
    missing = sorted(domains - covered) if required else []
    missing.extend(item["spec_id"] for item in items if item["status"] != "verified")
    return {
        "source": "adoption_ledger",
        "source_id": source_id,
        "source_status": "readable",
        "verification": (
            "unverified" if missing else ("verified" if items else "not_applicable")
        ),
        "applicable": items,
        "missing": missing,
    }


def inspect_project_specifications(
    workspace: Path,
    domains: frozenset[str],
    *,
    required: bool = True,
    project_root: Path | None = None,
) -> SpecificationReport:
    items: list[SpecificationItem] = []
    if not domains:
        return {"source": "none", "source_id": "", "source_status": "unbound",
                "verification": "not_applicable", "applicable": items, "missing": []}
    effective_root = project_root if project_root is not None else workspace
    if has_adoption_ledger(effective_root):
        return _inspect_adoption_ledger(effective_root, domains, required=required)
    try:
        vault = resolve_spec_vault(workspace)
    except SpecVaultError:
        return {"source": "none", "source_id": "", "source_status": "unreadable",
                "verification": "unverified", "applicable": items, "missing": sorted(domains) if required else []}
    return _inspect_vault(vault, domains, required=required)


def _inspect_vault(vault: SpecVault, domains: frozenset[str], *, required: bool) -> SpecificationReport:
    try:
        entries = read_vault_registry(vault)["specs"]
    except SpecVaultError:
        available = "unreadable" if vault.bound or os.path.lexists(vault.registry_path) else "unbound"
        return {
            "source": "external" if vault.bound else ("workspace" if available == "unreadable" else "none"),
            "source_id": _source_id(vault) if available != "unbound" else "",
            "source_status": available, "verification": "unverified", "applicable": [],
            "missing": sorted(domains) if required else [],
        }

    items: list[SpecificationItem] = []
    covered: set[str] = set()
    for spec_id, entry in sorted(entries.items()):
        domain = entry.get("domain")
        if not isinstance(domain, str) or domain not in domains or entry.get("lifecycle") not in ("stable", "active"):
            continue
        version = entry.get("version")
        try:
            path, _ = inspect_vault_document(vault, spec_id, entry)
            status = "verified" if vault.bound or path.is_relative_to(vault.root.parent) else "unreadable_document"
        except SpecDocumentError as error:
            status = error.status
        items.append({"spec_id": spec_id, "domain": domain,
                      "version": version if isinstance(version, str) else "", "status": status})
        covered.add(domain)
    missing = sorted(domains - covered) if required else []
    missing.extend(item["spec_id"] for item in items if item["status"] != "verified")
    return {
        "source": "external" if vault.bound else "workspace", "source_id": _source_id(vault),
        "source_status": "readable", "verification": (
            "unverified" if missing else ("verified" if items else "not_applicable")
        ),
        "applicable": items, "missing": missing,
    }


def _source_id(vault: SpecVault) -> str:
    return hashlib.sha256(os.fsencode(os.path.normcase(str(vault.root)))).hexdigest()[:16]


def _classify_adoption_error(error: SpecVaultError) -> str:
    if isinstance(error, SpecDocumentError):
        return error.status
    message = str(error)
    if "摘要" in message or "sha256" in message.lower():
        return "content_mismatch"
    if "固定快照" in message and "不可用" in message:
        return "missing_snapshot"
    if "外部库" in message and "不可用" in message:
        return "source_unreadable"
    if "不匹配" in message or "停用" in message:
        return "registration_changed"
    if "UTF-8" in message or "不可读" in message or "损坏" in message:
        return "unreadable_document"
    return "source_unreadable"


def order_specification_status(
    workspace: Path,
    sources: tuple[tuple[str, str, str], ...],
    hashes: tuple[tuple[str, str], ...],
    *,
    project_root: Path | None = None,
) -> tuple[str, list[dict[str, str]]]:
    evidence = order_specification_evidence(
        workspace, sources, hashes, project_root=project_root,
    )
    return evidence["specification_verification"], evidence["approved_specifications"]


def order_specification_evidence(
    workspace: Path,
    sources: tuple[tuple[str, str, str], ...],
    hashes: tuple[tuple[str, str], ...],
    *,
    project_root: Path | None = None,
) -> OrderSpecifications:
    """Preserve the original card even when its exact references are no longer readable."""
    items = [{"spec_id": spec_id, "version": version} for spec_id, _, version in sources]
    verification, reason = "unverified", "no_references"
    if items:
        effective_root = project_root if project_root is not None else workspace
        if has_adoption_ledger(effective_root):
            from auto_pm.application.core.spec_adoption_service import read_pinned_specification

            hash_map = dict(hashes)
            if hashes and len(hash_map) != len(hashes):
                reason = "content_mismatch"
            else:
                failed = False
                for spec_id, _, version in sources:
                    if hashes and spec_id not in hash_map:
                        reason = "content_mismatch"
                        failed = True
                        break
                    try:
                        read_pinned_specification(
                            effective_root,
                            spec_id,
                            version,
                            hash_map.get(spec_id),
                            workspace=workspace,
                        )
                    except SpecVaultError as error:
                        reason = _classify_adoption_error(error)
                        failed = True
                        break
                    except OSError:
                        reason = "source_unreadable"
                        failed = True
                        break
                if not failed:
                    verification = reason = "verified" if hashes else "version_verified"
        else:
            try:
                read_agent_spec_documents(workspace, sources, expected_sha256=hashes or None)
            except SpecDocumentError as error:
                reason = error.status
            except (SpecVaultError, OSError):
                reason = "source_unreadable"
            else:
                verification = reason = "verified" if hashes else "version_verified"
    return {
        "approved_specifications": items,
        "specification_verification": verification,
        "specification_evidence": {"source": "scope_card" if items else "none", "reason": reason},
    }


def _local_baseline_number(workspace: Path, project: Path) -> str:
    """Only an explicit business ID can select a personal checkout's historical reference."""
    try:
        folder = require_safe_workspace_path(workspace, project, label="工程目录")
        scanner = ProjectScanner(str(folder))
        for marker in (scanner.COPIER_ANSWERS_FILE, scanner.PLC_JSON_FILE):
            require_safe_workspace_path(folder, folder / marker, label="工程元数据")
        copier = scanner.read_copier_answers(str(folder), identity_only=True)
        plc = scanner.read_plc_json(str(folder), identity_only=True)
    except (ControlRootGuardError, OSError, ValueError, TypeError, AttributeError):
        return ""
    metadata = copier or plc
    if scanner.numbering_incomplete or metadata is None:
        return ""
    number = metadata.extra.get("project_id")
    if not isinstance(number, str) or number.startswith("LOCAL-") or not is_project_id(number):
        return ""
    if plc:
        if "project_id" in plc.extra and plc.extra["project_id"] != number:
            return ""
        if plc.extra.get("name", plc.extra.get("project_id")) != number:
            return ""
    return number


def project_baseline(workspace: Path, project: Path, project_id: str) -> ProjectBaseline:
    """Resolve the project's pinned adoption baseline first, or fall back read-only to historical records."""
    if has_adoption_ledger(project):
        try:
            ledger = load_adoption_ledger(project)
        except (SpecVaultError, OSError, ValueError):
            return {
                "source": "adoption_ledger",
                "status": "unreadable",
                "items": [],
                "historical_content_verification": "unverified",
            }
        if ledger is None:
            return {
                "source": "adoption_ledger",
                "status": "unreadable",
                "items": [],
                "historical_content_verification": "unverified",
            }
        items: list[dict[str, str]] = []
        for spec_id, binding in sorted(ledger.active_bindings.items()):
            pinned = ledger.pinned_snapshots.get(f"{spec_id}@{binding.version}")
            if pinned is None:
                status = "missing_snapshot"
            else:
                try:
                    read_verified_snapshot(project, pinned)
                    status = "verified"
                except (SpecVaultError, OSError):
                    status = "unreadable_document"
            items.append({"spec_id": spec_id, "version": binding.version, "status": status})
        all_verified = bool(items) and all(item["status"] == "verified" for item in items)
        any_unreadable = any(item["status"] == "unreadable_document" for item in items)
        overall_status = "passed" if all_verified else ("unreadable" if any_unreadable else "unverified")
        return {
            "source": "adoption_ledger",
            "status": overall_status,
            "items": items,
            "historical_content_verification": "verified" if all_verified else "unverified",
        }

    if project_id.startswith("LOCAL-"):
        project_id = _local_baseline_number(workspace, project)
    if not project_id:
        return {"source": "none", "status": "unverified", "items": []}
    try:
        session = select_pm_session(project, project_id)
        result = check_project_snapshot(workspace, session, apply=False)
    except FileNotFoundError:
        return {"source": "none", "status": "not_recorded", "items": []}
    except (ValueError, OSError):
        return {"source": "none", "status": "unreadable", "items": []}
    legacy_items = []
    for check in result.checks:
        if not re.fullmatch(r"[\w-][\w.-]{0,99}", check.spec_id):
            return {"source": "pm_session", "status": "unverified", "items": []}
        version = check.snapshot_version
        legacy_items.append({
            "spec_id": check.spec_id,
            "status": check.status,
            "version": version if re.fullmatch(r"[vV]?\d+(?:\.\d+)+", version) else "",
        })
    return {
        "source": "pm_session",
        "status": result.status,
        "items": legacy_items,
        "historical_content_verification": "unverified",
    }


_REASONS = {
    "registration_changed": "登记版本与原卡不符",
    "inactive": "登记项已停用或状态不明",
    "source_mismatch": "当前原文来源与原卡不符",
    "content_mismatch": "原文摘要与原卡不符",
    "source_unreadable": "原规范来源或登记表无法回读",
    "missing_document": "原文缺失或为空",
    "unreadable_document": "原文不可读",
    "missing_snapshot": "缺少本地固定快照",
    "unknown_version": "版本未知",
    "version_mismatch": "版本不符",
    "id_mismatch": "编号不符",
    "missing_spec": "登记缺少该规范",
    "unconfigured": "未配置规范库",
    "unreadable": "规范库不可读",
}


def baseline_notes(report: SpecificationReport) -> list[str]:
    baseline = report.get("baseline")
    if not baseline:
        return []
    lines = ["当前登记仅说明适用项，实际工单版本请核对原范围卡。"]
    if report["source"] == "external" and report["source_status"] == "unreadable":
        lines.append(f"外部只读规范库 {report['source_id']} 已绑定，登记表不可读。")
    if baseline["source"] == "adoption_ledger":
        if not baseline["items"]:
            reason = (
                "采用台账不可读" if baseline["status"] == "unreadable"
                else "采用台账暂无活跃绑定"
            )
            return [*lines, f"工程基线（采用台账已固定快照）未核验（{reason}）。"]
        for item in baseline["items"]:
            status = item["status"]
            note = (
                "已通过固定快照与内容摘要校验"
                if status == "verified"
                else "未核验 · " + _REASONS.get(status, "固定快照缺失或摘要不符")
            )
            lines.append(
                f"工程基线（采用台账已固定快照）{item['spec_id']} {item['version'] or '版本未知'} · {note}"
            )
        return lines
    if not baseline["items"]:
        reason = "未找到与当前编号对应的记录" if baseline["status"] == "not_recorded" else "记录无法核对"
        if baseline["source"] == "none" and baseline["status"] == "unverified":
            reason = "工程编号未明确或来源冲突，请核对工程元数据"
        return [*lines, f"工程基线未核验（{reason}），不推定采用登记版本。"]
    for item in baseline["items"]:
        status = item["status"]
        note = (
            "仅版本一致，历史正文未核验" if status == "passed"
            else "未核验 · " + _REASONS.get(status, "请复核原记录")
        )
        lines.append(f"工程基线（PM_SESSION 历史参考）{item['spec_id']} {item['version'] or '版本未知'} · {note}")
    return lines


def order_specification_note(row: dict[str, Any]) -> str:
    if not row["approved_specifications"]:
        return "未列出规范证据，采用版本未核验。"
    verification = row["specification_verification"]
    if verification == "verified":
        return "原范围卡所列来源、版本和原文摘要已核验。"
    if verification == "version_verified":
        return "原范围卡仅核对来源和版本，未留原文摘要，内容未核验。"
    reason = row.get("specification_evidence", {}).get("reason", "")
    return "原范围卡规范未核验（" + _REASONS.get(reason, "原规范来源无法回读") + "），原版本继续保留。"


def specification_summary(report: SpecificationReport) -> str:
    if report["source_status"] == "unbound":
        return "未绑定规范库 · 未核验"
    if report["source_status"] == "unreadable":
        return "规范库不可读 · 未核验"
    if report["source"] == "adoption_ledger":
        source = "工程采用台账"
    elif report["source"] == "external":
        source = "外部只读规范库"
    else:
        source = "工作空间规范库"
    verification = {"verified": "适用项已核验", "unverified": "有缺项 · 未核验",
                    "not_applicable": "不适用"}[report["verification"]]
    return f"{source} {report['source_id']} · {verification}"


def plc_creation_blocker(workspace: str | Path) -> str | None:
    """Recheck the same required PLC coverage as the project wizard at creation time."""
    report = inspect_project_specifications(Path(workspace), frozenset({"plc"}))
    if report["verification"] == "verified":
        return None
    return (
        f"PLC 新建要求已核验的适用规范。{specification_summary(report)}。\n"
        "请先用 spec vault show 查看规范来源，核对规范登记表和适用文件后重试。"
    )
