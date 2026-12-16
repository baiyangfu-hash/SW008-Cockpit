"""Path-free coverage reports from the selected read-only specification vault."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import TypedDict

from auto_pm.contracts.business_type import get_business_type
from auto_pm.domain.spec.core.vault import (
    SpecDocumentError,
    SpecVault,
    SpecVaultError,
    inspect_vault_document,
    read_agent_spec_documents,
    read_vault_registry,
    resolve_spec_vault,
)


class SpecificationItem(TypedDict):
    spec_id: str
    domain: str
    version: str
    status: str


class SpecificationReport(TypedDict):
    source: str
    source_id: str
    source_status: str
    verification: str
    applicable: list[SpecificationItem]
    missing: list[str]


def scope_spec_domains(stack: str, *, business_type: str = "") -> frozenset[str]:
    value = stack.lower()
    if value in {"python", "plc"}:
        return frozenset({value})
    controlled = get_business_type(business_type)
    if controlled is not None:
        return controlled.spec_domains
    return frozenset({"python", "plc"})


def inspect_project_specifications(
    workspace: Path, domains: frozenset[str], *, required: bool = True,
) -> SpecificationReport:
    items: list[SpecificationItem] = []
    if not domains:
        return {"source": "none", "source_id": "", "source_status": "unbound",
                "verification": "not_applicable", "applicable": items, "missing": []}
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


def order_specification_status(
    workspace: Path,
    sources: tuple[tuple[str, str, str], ...],
    hashes: tuple[tuple[str, str], ...],
) -> tuple[str, list[dict[str, str]]]:
    items = [{"spec_id": spec_id, "version": version} for spec_id, _, version in sources]
    if not items:
        return "unverified", items
    try:
        read_agent_spec_documents(workspace, sources, expected_sha256=hashes or None)
    except SpecVaultError:
        return "unverified", items
    # Old cards without document hashes can confirm their source and version.
    return ("verified" if hashes else "version_verified"), items


def specification_summary(report: SpecificationReport) -> str:
    if report["source_status"] == "unbound":
        return "未绑定规范库 · 未核验"
    if report["source_status"] == "unreadable":
        return "规范库不可读 · 未核验"
    source = "外部只读规范库" if report["source"] == "external" else "工作空间规范库"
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
