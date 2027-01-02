"""Application service for explicit spec adoption, pinned historical readback, and rollback."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auto_pm.application.core.spec_candidate import verify_candidate_for_adoption
from auto_pm.domain.spec.core.adoption_ledger import (
    SCHEMA_VERSION,
    AdoptionBinding,
    AdoptionHistoryEntry,
    PinnedSnapshot,
    SpecAdoptionLedger,
    has_adoption_ledger,
    load_adoption_ledger,
    read_verified_snapshot,
    save_adoption_ledger,
    write_immutable_snapshot,
)
from auto_pm.domain.spec.core.vault import (
    SpecVaultError,
    read_vault_registry,
    read_verified_vault_document,
    resolve_spec_vault,
)

_SHA256_RE = re.compile(r"[0-9a-f]{64}")


def _require_param(value: str, *, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SpecVaultError(f"缺少必填参数：{name}")
    if re.search(r"[\x00-\x1f\x7f]", value):
        raise SpecVaultError(f"参数 {name} 包含非法控制字符")
    return value.strip()


def _utc_now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def adopt_candidate(
    workspace: Path,
    project_id: str,
    candidate_dir: Path,
    expected_manifest_sha256: str,
    *,
    approval_ref: str,
    actor: str,
    reason: str = "explicit_candidate_adoption",
) -> dict[str, Any]:
    """Verify a candidate bundle and explicitly adopt it into the project's ledger."""
    clean_approval = _require_param(approval_ref, name="approval_ref")
    clean_actor = _require_param(actor, name="actor")
    clean_reason = _require_param(reason, name="reason")

    verified = verify_candidate_for_adoption(
        workspace, project_id, candidate_dir, expected_manifest_sha256
    )
    project_root: Path = verified["project_root"]
    declared_domain: str = verified["declared_domain"]
    spec_id: str = verified["spec_id"]
    version: str = verified["version"]
    domain: str = verified["domain"]
    manifest_sha256: str = verified["manifest_sha256"]
    document_sha256: str = verified["document_sha256"]
    document_bytes: bytes = verified["document_bytes"]

    existing = load_adoption_ledger(project_root) if has_adoption_ledger(project_root) else None
    pin_key = f"{spec_id}@{version}"
    if existing is not None:
        if existing.project_id != project_id or existing.declared_domain != declared_domain:
            raise SpecVaultError("工程采用台账与当前工程标识或声明域冲突")
        existing_pin = existing.pinned_snapshots.get(pin_key)
        if existing_pin is not None and (
            existing_pin.document_sha256 != document_sha256
            or existing_pin.manifest_sha256 != manifest_sha256
            or existing_pin.domain != domain
        ):
            raise SpecVaultError(f"版本 {pin_key} 已存在不同内容的固定快照，禁止覆盖")

    relpath = write_immutable_snapshot(project_root, document_sha256, document_bytes)
    now_utc = _utc_now_iso()

    active_bindings = dict(existing.active_bindings) if existing else {}
    pinned_snapshots = dict(existing.pinned_snapshots) if existing else {}
    history = list(existing.history) if existing else []

    previous_binding = active_bindings.get(spec_id)
    from_version = previous_binding.version if previous_binding else None
    from_sha256 = previous_binding.document_sha256 if previous_binding else None
    next_seq = (history[-1].seq + 1) if history else 1

    active_bindings[spec_id] = AdoptionBinding(
        spec_id=spec_id,
        version=version,
        domain=domain,
        manifest_sha256=manifest_sha256,
        document_sha256=document_sha256,
        snapshot_relpath=relpath,
        adopted_at_utc=now_utc,
        adopted_by=clean_actor,
        approval_ref=clean_approval,
    )
    if pin_key not in pinned_snapshots:
        pinned_snapshots[pin_key] = PinnedSnapshot(
            spec_id=spec_id,
            version=version,
            domain=domain,
            manifest_sha256=manifest_sha256,
            document_sha256=document_sha256,
            snapshot_relpath=relpath,
            pinned_at_utc=now_utc,
        )
    history.append(
        AdoptionHistoryEntry(
            seq=next_seq,
            action="adopt",
            spec_id=spec_id,
            from_version=from_version,
            to_version=version,
            from_sha256=from_sha256,
            to_sha256=document_sha256,
            reason=clean_reason,
            approval_ref=clean_approval,
            actor=clean_actor,
            timestamp_utc=now_utc,
        )
    )

    updated = SpecAdoptionLedger(
        schema_version=SCHEMA_VERSION,
        project_id=project_id,
        declared_domain=declared_domain,
        active_bindings=active_bindings,
        pinned_snapshots=pinned_snapshots,
        history=tuple(history),
    )
    save_adoption_ledger(project_root, updated)

    return {
        "ok": True,
        "action": "adopt",
        "project_id": project_id,
        "declared_domain": declared_domain,
        "spec_id": spec_id,
        "from_version": from_version,
        "version": version,
        "manifest_sha256": manifest_sha256,
        "document_sha256": document_sha256,
        "snapshot_relpath": relpath,
        "approval_ref": clean_approval,
        "actor": clean_actor,
        "seq": next_seq,
        "timestamp_utc": now_utc,
    }


def read_pinned_specification(
    project_root: Path,
    spec_id: str,
    expected_version: str,
    expected_document_sha256: str | None = None,
    *,
    workspace: Path | None = None,
) -> dict[str, Any]:
    """Read an approved historical specification version from immutable snapshots or exact live vault."""
    clean_spec = _require_param(spec_id, name="spec_id")
    clean_version = _require_param(expected_version, name="expected_version")
    clean_sha: str | None = None
    if expected_document_sha256 is not None:
        if not isinstance(expected_document_sha256, str) or not _SHA256_RE.fullmatch(
            expected_document_sha256
        ):
            raise SpecVaultError("expected_document_sha256 必须是 64 位小写 SHA-256 十六进制串")
        clean_sha = expected_document_sha256

    root = Path(project_root).absolute()
    ledger = load_adoption_ledger(root) if has_adoption_ledger(root) else None
    pin_key = f"{clean_spec}@{clean_version}"

    if ledger is not None and pin_key in ledger.pinned_snapshots:
        pinned = ledger.pinned_snapshots[pin_key]
        if clean_sha is not None and pinned.document_sha256 != clean_sha:
            raise SpecVaultError(
                f"历史固定快照 {pin_key} 的登记摘要与请求摘要不一致，已拒绝回读"
            )
        raw, actual_sha = read_verified_snapshot(root, pinned)
        if clean_sha is not None and actual_sha != clean_sha:
            raise SpecVaultError(f"历史固定快照 {pin_key} 内容摘要与请求不一致")
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise SpecVaultError(f"历史固定快照 {pin_key} 不是有效 UTF-8：{exc}") from exc
        return {
            "spec_id": pinned.spec_id,
            "version": pinned.version,
            "domain": pinned.domain,
            "manifest_sha256": pinned.manifest_sha256,
            "document_sha256": actual_sha,
            "snapshot_relpath": pinned.snapshot_relpath,
            "text": text,
            "source": "pinned_snapshot",
            "verified": True,
        }

    vault = resolve_spec_vault((workspace or root).resolve())
    if vault.status() != "ready":
        raise SpecVaultError(
            f"工程缺少 {pin_key} 本地固定快照，且外部只读规范库不可用，无法核验回读"
        )
    entries = read_vault_registry(vault)["specs"]
    entry = entries.get(clean_spec)
    if (
        not entry
        or entry.get("version") != clean_version
        or entry.get("lifecycle") not in ("active", "stable")
    ):
        raise SpecVaultError(
            f"规范 {pin_key} 未在本地固定，且外部库当前版本不匹配或已停用（禁止串读新版本）"
        )
    _, _, raw, actual_sha = read_verified_vault_document(vault, clean_spec, entry)
    if clean_sha is not None and actual_sha != clean_sha:
        raise SpecVaultError(f"外部规范库 {pin_key} 原文 SHA-256 与预期不一致")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise SpecVaultError(f"外部规范文档 {pin_key} 不是有效 UTF-8：{exc}") from exc
    return {
        "spec_id": clean_spec,
        "version": clean_version,
        "domain": str(entry.get("domain") or ""),
        "manifest_sha256": "",
        "document_sha256": actual_sha,
        "snapshot_relpath": "",
        "text": text,
        "source": "external_vault",
        "verified": True,
    }


def rollback_adoption(
    project_root: Path,
    spec_id: str,
    to_version: str,
    *,
    reason: str,
    approval_ref: str,
    actor: str,
) -> dict[str, Any]:
    """Roll back an active specification binding to a verified pinned historical snapshot."""
    clean_spec = _require_param(spec_id, name="spec_id")
    clean_target = _require_param(to_version, name="to_version")
    clean_reason = _require_param(reason, name="reason")
    clean_approval = _require_param(approval_ref, name="approval_ref")
    clean_actor = _require_param(actor, name="actor")

    root = Path(project_root).absolute()
    if not has_adoption_ledger(root):
        raise SpecVaultError("工程尚未建立采用台账，无法执行回退")
    ledger = load_adoption_ledger(root)
    if ledger is None:
        raise SpecVaultError("工程采用台账不存在，无法执行回退")

    current = ledger.active_bindings.get(clean_spec)
    if current is None:
        raise SpecVaultError(f"工程当前未采用规范 {clean_spec}，无法执行回退")

    pin_key = f"{clean_spec}@{clean_target}"
    target_pinned = ledger.pinned_snapshots.get(pin_key)
    if target_pinned is None:
        raise SpecVaultError(f"目标历史版本 {pin_key} 不存在，拒绝回退")
    if current.version == target_pinned.version:
        raise SpecVaultError(f"规范 {clean_spec} 当前已处于版本 {clean_target}，无需回退")
    if target_pinned.domain != ledger.declared_domain:
        raise SpecVaultError(
            f"目标历史快照域 {target_pinned.domain} 与工程声明域 {ledger.declared_domain} 不匹配"
        )

    _, actual_sha = read_verified_snapshot(root, target_pinned)
    now_utc = _utc_now_iso()
    next_seq = (ledger.history[-1].seq + 1) if ledger.history else 1

    active_bindings = dict(ledger.active_bindings)
    active_bindings[clean_spec] = AdoptionBinding(
        spec_id=clean_spec,
        version=target_pinned.version,
        domain=target_pinned.domain,
        manifest_sha256=target_pinned.manifest_sha256,
        document_sha256=actual_sha,
        snapshot_relpath=target_pinned.snapshot_relpath,
        adopted_at_utc=now_utc,
        adopted_by=clean_actor,
        approval_ref=clean_approval,
    )
    history = list(ledger.history)
    history.append(
        AdoptionHistoryEntry(
            seq=next_seq,
            action="rollback",
            spec_id=clean_spec,
            from_version=current.version,
            to_version=target_pinned.version,
            from_sha256=current.document_sha256,
            to_sha256=actual_sha,
            reason=clean_reason,
            approval_ref=clean_approval,
            actor=clean_actor,
            timestamp_utc=now_utc,
        )
    )

    updated = SpecAdoptionLedger(
        schema_version=ledger.schema_version,
        project_id=ledger.project_id,
        declared_domain=ledger.declared_domain,
        active_bindings=active_bindings,
        pinned_snapshots=dict(ledger.pinned_snapshots),
        history=tuple(history),
    )
    save_adoption_ledger(root, updated)

    return {
        "ok": True,
        "action": "rollback",
        "project_id": ledger.project_id,
        "spec_id": clean_spec,
        "from_version": current.version,
        "to_version": target_pinned.version,
        "from_sha256": current.document_sha256,
        "to_sha256": actual_sha,
        "reason": clean_reason,
        "approval_ref": clean_approval,
        "actor": clean_actor,
        "seq": next_seq,
        "timestamp_utc": now_utc,
    }


def get_adoption_status(project_root: Path) -> dict[str, Any]:
    """Read-only inspection of a project's adoption ledger and local snapshot integrity."""
    root = Path(project_root).absolute()
    if not has_adoption_ledger(root):
        return {
            "exists": False,
            "verified": False,
            "active_bindings": {},
            "pinned_snapshots": {},
            "history_count": 0,
        }
    ledger = load_adoption_ledger(root)
    if ledger is None:
        raise SpecVaultError("工程采用台账不可读")
    bindings_report: dict[str, dict[str, Any]] = {}
    all_ok = True
    for spec_id, binding in sorted(ledger.active_bindings.items()):
        pinned = ledger.pinned_snapshots.get(f"{spec_id}@{binding.version}")
        if pinned is None:
            all_ok = False
            bindings_report[spec_id] = {**binding.to_dict(), "snapshot_status": "missing_pin"}
            continue
        try:
            read_verified_snapshot(root, pinned)
            status = "verified"
        except SpecVaultError as exc:
            all_ok = False
            status = f"unverified: {exc}"
        bindings_report[spec_id] = {**binding.to_dict(), "snapshot_status": status}
    return {
        "exists": True,
        "verified": all_ok,
        "schema_version": ledger.schema_version,
        "project_id": ledger.project_id,
        "declared_domain": ledger.declared_domain,
        "active_bindings": bindings_report,
        "pinned_snapshots": {
            k: v.to_dict() for k, v in sorted(ledger.pinned_snapshots.items())
        },
        "history_count": len(ledger.history),
        "history": [entry.to_dict() for entry in ledger.history],
    }
