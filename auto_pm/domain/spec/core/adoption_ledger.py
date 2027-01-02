"""Project-level specification adoption ledger and content-addressed immutable snapshots."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any

from auto_pm.domain.spec.core.vault import SpecVaultError
from auto_pm.infrastructure.control_root_guard import is_link_like

SCHEMA_VERSION = 1
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_VERSION_RE = re.compile(r"[Vv]?\d+(?:\.\d+)+")
_TOP_KEYS = frozenset(
    {
        "schema_version",
        "project_id",
        "declared_domain",
        "active_bindings",
        "pinned_snapshots",
        "history",
    }
)
_BINDING_KEYS = frozenset(
    {
        "spec_id",
        "version",
        "domain",
        "manifest_sha256",
        "document_sha256",
        "snapshot_relpath",
        "adopted_at_utc",
        "adopted_by",
        "approval_ref",
    }
)
_PINNED_KEYS = frozenset(
    {
        "spec_id",
        "version",
        "domain",
        "manifest_sha256",
        "document_sha256",
        "snapshot_relpath",
        "pinned_at_utc",
    }
)
_HISTORY_KEYS = frozenset(
    {
        "seq",
        "action",
        "spec_id",
        "from_version",
        "to_version",
        "from_sha256",
        "to_sha256",
        "reason",
        "approval_ref",
        "actor",
        "timestamp_utc",
    }
)
_VALID_ACTIONS = frozenset({"adopt", "rollback"})


@dataclass(frozen=True)
class AdoptionBinding:
    spec_id: str
    version: str
    domain: str
    manifest_sha256: str
    document_sha256: str
    snapshot_relpath: str
    adopted_at_utc: str
    adopted_by: str
    approval_ref: str

    def to_dict(self) -> dict[str, str]:
        return {
            "spec_id": self.spec_id,
            "version": self.version,
            "domain": self.domain,
            "manifest_sha256": self.manifest_sha256,
            "document_sha256": self.document_sha256,
            "snapshot_relpath": self.snapshot_relpath,
            "adopted_at_utc": self.adopted_at_utc,
            "adopted_by": self.adopted_by,
            "approval_ref": self.approval_ref,
        }


@dataclass(frozen=True)
class PinnedSnapshot:
    spec_id: str
    version: str
    domain: str
    manifest_sha256: str
    document_sha256: str
    snapshot_relpath: str
    pinned_at_utc: str

    def to_dict(self) -> dict[str, str]:
        return {
            "spec_id": self.spec_id,
            "version": self.version,
            "domain": self.domain,
            "manifest_sha256": self.manifest_sha256,
            "document_sha256": self.document_sha256,
            "snapshot_relpath": self.snapshot_relpath,
            "pinned_at_utc": self.pinned_at_utc,
        }


@dataclass(frozen=True)
class AdoptionHistoryEntry:
    seq: int
    action: str
    spec_id: str
    from_version: str | None
    to_version: str
    from_sha256: str | None
    to_sha256: str
    reason: str
    approval_ref: str
    actor: str
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "action": self.action,
            "spec_id": self.spec_id,
            "from_version": self.from_version,
            "to_version": self.to_version,
            "from_sha256": self.from_sha256,
            "to_sha256": self.to_sha256,
            "reason": self.reason,
            "approval_ref": self.approval_ref,
            "actor": self.actor,
            "timestamp_utc": self.timestamp_utc,
        }


@dataclass(frozen=True)
class SpecAdoptionLedger:
    schema_version: int
    project_id: str
    declared_domain: str
    active_bindings: dict[str, AdoptionBinding]
    pinned_snapshots: dict[str, PinnedSnapshot]
    history: tuple[AdoptionHistoryEntry, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "project_id": self.project_id,
            "declared_domain": self.declared_domain,
            "active_bindings": {
                k: v.to_dict() for k, v in sorted(self.active_bindings.items())
            },
            "pinned_snapshots": {
                k: v.to_dict() for k, v in sorted(self.pinned_snapshots.items())
            },
            "history": [entry.to_dict() for entry in self.history],
        }


def ledger_file_path(project_root: Path) -> Path:
    return project_root / ".auto-pm" / "spec_adoption.json"


def snapshots_dir_path(project_root: Path) -> Path:
    return project_root / ".auto-pm" / "spec_snapshots"


def _require_non_empty_str(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SpecVaultError(f"采用台账字段 {field} 必须是非空字符串")
    if re.search(r"[\x00-\x1f\x7f]", value):
        raise SpecVaultError(f"采用台账字段 {field} 包含非法控制字符")
    return value.strip()


def _require_sha256(value: Any, *, field: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise SpecVaultError(f"采用台账字段 {field} 必须是 64 位小写 SHA-256 十六进制串")
    return value


def _require_utc_timestamp(value: Any, *, field: str) -> str:
    text = _require_non_empty_str(value, field=field)
    if "T" not in text and " " not in text:
        raise SpecVaultError(f"采用台账字段 {field} 必须是完整 UTC ISO-8601 时间戳")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise SpecVaultError(f"采用台账字段 {field} 时间戳格式无效：{text}") from exc
    if parsed.tzinfo is None:
        raise SpecVaultError(f"采用台账字段 {field} 必须显式携带时区偏移")
    return text


def _validate_snapshot_relpath(relpath: Any, expected_sha256: str, *, field: str) -> str:
    if not isinstance(relpath, str) or not relpath or relpath != relpath.strip():
        raise SpecVaultError(f"采用台账字段 {field} 路径无效")
    if (
        "\x00" in relpath
        or "\\" in relpath
        or ":" in relpath
        or relpath.startswith("/")
        or ".." in PurePosixPath(relpath).parts
        or "." in PurePosixPath(relpath).parts
    ):
        raise SpecVaultError(f"采用台账字段 {field} 存在非法或越界路径：{relpath}")
    expected_name = f"{expected_sha256}.md"
    if relpath != expected_name:
        raise SpecVaultError(f"采用台账字段 {field} 与内容寻址文件名不匹配：{relpath}")
    return relpath


def _check_real_dir(path: Path, *, label: str, must_exist: bool) -> bool:
    try:
        if is_link_like(path):
            raise SpecVaultError(f"{label} 不得是符号链接或重解析点：{path}")
        if not os.path.lexists(path):
            if must_exist:
                raise SpecVaultError(f"{label} 不存在：{path}")
            return False
        info = path.lstat()
    except OSError as exc:
        raise SpecVaultError(f"无法核实 {label} 状态：{exc}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise SpecVaultError(f"{label} 不是普通目录：{path}")
    return True


def _check_real_file(path: Path, *, label: str, must_exist: bool) -> bool:
    try:
        if is_link_like(path):
            raise SpecVaultError(f"{label} 不得是符号链接或重解析点：{path}")
        if not os.path.lexists(path):
            if must_exist:
                raise SpecVaultError(f"{label} 不存在：{path}")
            return False
        info = path.lstat()
    except OSError as exc:
        raise SpecVaultError(f"无法核实 {label} 状态：{exc}") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise SpecVaultError(f"{label} 必须是无硬链接的独立普通文件：{path}")
    return True


def _ensure_safe_dir_chain(project_root: Path, *subdirs: str) -> Path:
    root = project_root.absolute()
    _check_real_dir(root, label="工程根目录", must_exist=True)
    cursor = root
    for part in subdirs:
        cursor = cursor / part
        if _check_real_dir(cursor, label=f"受控目录 {part}", must_exist=False):
            continue
        cursor.mkdir(exist_ok=False)
        _check_real_dir(cursor, label=f"受控目录 {part}", must_exist=True)
    return cursor


def _verify_existing_dir_chain(project_root: Path) -> None:
    root = project_root.absolute()
    _check_real_dir(root, label="工程根目录", must_exist=True)
    auto_pm_dir = root / ".auto-pm"
    if _check_real_dir(auto_pm_dir, label=".auto-pm 目录", must_exist=False):
        snap_dir = auto_pm_dir / "spec_snapshots"
        _check_real_dir(snap_dir, label="spec_snapshots 目录", must_exist=False)


def _unique_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise SpecVaultError(f"采用台账包含重复 JSON 字段：{key}")
        result[key] = value
    return result


def parse_adoption_ledger_bytes(raw: bytes) -> SpecAdoptionLedger:
    try:
        text = raw.decode("utf-8")
        data = json.loads(text, object_pairs_hook=_unique_json_pairs)
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise SpecVaultError(f"采用台账 JSON 损坏或不可解析：{exc}") from exc
    if not isinstance(data, dict):
        raise SpecVaultError("采用台账顶层必须是 JSON 对象")
    return validate_ledger_dict(data)


def validate_ledger_dict(data: dict[str, Any]) -> SpecAdoptionLedger:
    if set(data) != _TOP_KEYS:
        raise SpecVaultError("采用台账顶层字段缺失或包含未知字段")
    schema_version = data.get("schema_version")
    if type(schema_version) is not int or schema_version != SCHEMA_VERSION:
        raise SpecVaultError(f"不支持的采用台账 schema_version：{schema_version!r}")
    project_id = _require_non_empty_str(data.get("project_id"), field="project_id")
    declared_domain = _require_non_empty_str(
        data.get("declared_domain"), field="declared_domain"
    )

    raw_pinned = data.get("pinned_snapshots")
    if not isinstance(raw_pinned, dict):
        raise SpecVaultError("采用台账 pinned_snapshots 必须是映射")
    pinned_snapshots: dict[str, PinnedSnapshot] = {}
    for pin_key, item in raw_pinned.items():
        key_str = _require_non_empty_str(pin_key, field="pinned_snapshots.key")
        if not isinstance(item, dict) or set(item) != _PINNED_KEYS:
            raise SpecVaultError(f"固定快照条目结构非法：{key_str}")
        spec_id = _require_non_empty_str(item["spec_id"], field="pinned.spec_id")
        version = _require_non_empty_str(item["version"], field="pinned.version")
        if not _VERSION_RE.fullmatch(version):
            raise SpecVaultError(f"固定快照版本号格式无效：{version}")
        if key_str != f"{spec_id}@{version}":
            raise SpecVaultError(f"固定快照索引键与内容不匹配：{key_str}")
        domain = _require_non_empty_str(item["domain"], field="pinned.domain")
        manifest_sha = _require_sha256(
            item["manifest_sha256"], field="pinned.manifest_sha256"
        )
        doc_sha = _require_sha256(item["document_sha256"], field="pinned.document_sha256")
        relpath = _validate_snapshot_relpath(
            item["snapshot_relpath"], doc_sha, field="pinned.snapshot_relpath"
        )
        pinned_at = _require_utc_timestamp(
            item["pinned_at_utc"], field="pinned.pinned_at_utc"
        )
        pinned_snapshots[key_str] = PinnedSnapshot(
            spec_id=spec_id,
            version=version,
            domain=domain,
            manifest_sha256=manifest_sha,
            document_sha256=doc_sha,
            snapshot_relpath=relpath,
            pinned_at_utc=pinned_at,
        )

    raw_active = data.get("active_bindings")
    if not isinstance(raw_active, dict):
        raise SpecVaultError("采用台账 active_bindings 必须是映射")
    active_bindings: dict[str, AdoptionBinding] = {}
    for spec_key, item in raw_active.items():
        key_str = _require_non_empty_str(spec_key, field="active_bindings.key")
        if not isinstance(item, dict) or set(item) != _BINDING_KEYS:
            raise SpecVaultError(f"激活绑定条目结构非法：{key_str}")
        spec_id = _require_non_empty_str(item["spec_id"], field="active.spec_id")
        if spec_id != key_str:
            raise SpecVaultError(f"激活绑定 spec_id 与键不一致：{key_str}")
        version = _require_non_empty_str(item["version"], field="active.version")
        if not _VERSION_RE.fullmatch(version):
            raise SpecVaultError(f"激活绑定版本号格式无效：{version}")
        domain = _require_non_empty_str(item["domain"], field="active.domain")
        manifest_sha = _require_sha256(
            item["manifest_sha256"], field="active.manifest_sha256"
        )
        doc_sha = _require_sha256(item["document_sha256"], field="active.document_sha256")
        relpath = _validate_snapshot_relpath(
            item["snapshot_relpath"], doc_sha, field="active.snapshot_relpath"
        )
        adopted_at = _require_utc_timestamp(
            item["adopted_at_utc"], field="active.adopted_at_utc"
        )
        adopted_by = _require_non_empty_str(
            item["adopted_by"], field="active.adopted_by"
        )
        approval_ref = _require_non_empty_str(
            item["approval_ref"], field="active.approval_ref"
        )
        pin_entry = pinned_snapshots.get(f"{spec_id}@{version}")
        if (
            pin_entry is None
            or pin_entry.document_sha256 != doc_sha
            or pin_entry.manifest_sha256 != manifest_sha
            or pin_entry.domain != domain
            or pin_entry.snapshot_relpath != relpath
        ):
            raise SpecVaultError(f"激活绑定缺少一致的固定快照索引：{spec_id}@{version}")
        active_bindings[key_str] = AdoptionBinding(
            spec_id=spec_id,
            version=version,
            domain=domain,
            manifest_sha256=manifest_sha,
            document_sha256=doc_sha,
            snapshot_relpath=relpath,
            adopted_at_utc=adopted_at,
            adopted_by=adopted_by,
            approval_ref=approval_ref,
        )

    raw_history = data.get("history")
    if not isinstance(raw_history, list):
        raise SpecVaultError("采用台账 history 必须是数组")
    history: list[AdoptionHistoryEntry] = []
    prev_seq = 0
    for item in raw_history:
        if not isinstance(item, dict) or set(item) != _HISTORY_KEYS:
            raise SpecVaultError("采用台账 history 条目结构非法")
        seq = item["seq"]
        if type(seq) is not int or seq <= prev_seq:
            raise SpecVaultError(f"采用台账 history.seq 必须单调递增：{seq!r}")
        prev_seq = seq
        action = item["action"]
        if not isinstance(action, str) or action not in _VALID_ACTIONS:
            raise SpecVaultError(f"采用台账 history.action 非法：{action!r}")
        spec_id = _require_non_empty_str(item["spec_id"], field="history.spec_id")
        from_ver_raw = item["from_version"]
        from_sha_raw = item["from_sha256"]
        from_ver = (
            None
            if from_ver_raw is None
            else _require_non_empty_str(from_ver_raw, field="history.from_version")
        )
        from_sha = (
            None
            if from_sha_raw is None
            else _require_sha256(from_sha_raw, field="history.from_sha256")
        )
        if (from_ver is None) != (from_sha is None):
            raise SpecVaultError("采用台账 history from_version 与 from_sha256 必须同为 null 或非空")
        if action == "rollback" and (from_ver is None or from_sha is None):
            raise SpecVaultError("回退审计记录必须包含前置版本与前置摘要")
        to_ver = _require_non_empty_str(item["to_version"], field="history.to_version")
        to_sha = _require_sha256(item["to_sha256"], field="history.to_sha256")
        reason = _require_non_empty_str(item["reason"], field="history.reason")
        approval_ref = _require_non_empty_str(
            item["approval_ref"], field="history.approval_ref"
        )
        actor = _require_non_empty_str(item["actor"], field="history.actor")
        timestamp_utc = _require_utc_timestamp(
            item["timestamp_utc"], field="history.timestamp_utc"
        )
        history.append(
            AdoptionHistoryEntry(
                seq=seq,
                action=action,
                spec_id=spec_id,
                from_version=from_ver,
                to_version=to_ver,
                from_sha256=from_sha,
                to_sha256=to_sha,
                reason=reason,
                approval_ref=approval_ref,
                actor=actor,
                timestamp_utc=timestamp_utc,
            )
        )

    return SpecAdoptionLedger(
        schema_version=schema_version,
        project_id=project_id,
        declared_domain=declared_domain,
        active_bindings=active_bindings,
        pinned_snapshots=pinned_snapshots,
        history=tuple(history),
    )


def has_adoption_ledger(project_root: Path) -> bool:
    root = project_root.absolute()
    auto_pm_dir = root / ".auto-pm"
    if is_link_like(root) or is_link_like(auto_pm_dir):
        return True
    return os.path.lexists(ledger_file_path(root))


def load_adoption_ledger(project_root: Path) -> SpecAdoptionLedger | None:
    root = project_root.absolute()
    _verify_existing_dir_chain(root)
    path = ledger_file_path(root)
    if not _check_real_file(path, label="工程采用台账", must_exist=False):
        return None
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise SpecVaultError(f"无法读取工程采用台账 {path}：{exc}") from exc
    return parse_adoption_ledger_bytes(raw)


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    except OSError as exc:
        raise SpecVaultError(f"原子写入失败 {target}：{exc}") from exc
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def write_immutable_snapshot(
    project_root: Path, document_sha256: str, raw_bytes: bytes
) -> str:
    expected_sha = _require_sha256(document_sha256, field="document_sha256")
    computed = hashlib.sha256(raw_bytes).hexdigest()
    if computed != expected_sha:
        raise SpecVaultError("待固定快照字节与 SHA-256 不一致，已拒绝写入")
    snapshots_dir = _ensure_safe_dir_chain(project_root, ".auto-pm", "spec_snapshots")
    relpath = f"{expected_sha}.md"
    target = snapshots_dir / relpath
    if _check_real_file(target, label="不可变快照文件", must_exist=False):
        try:
            existing = target.read_bytes()
        except OSError as exc:
            raise SpecVaultError(f"无法核验已存在快照文件 {target}：{exc}") from exc
        if hashlib.sha256(existing).hexdigest() != expected_sha:
            raise SpecVaultError(f"已存在快照文件被篡改且禁止覆盖：{relpath}")
        return relpath
    _atomic_write_bytes(target, raw_bytes)
    _check_real_file(target, label="不可变快照文件", must_exist=True)
    try:
        written = target.read_bytes()
    except OSError as exc:
        raise SpecVaultError(f"无法复核新写入快照文件 {target}：{exc}") from exc
    if hashlib.sha256(written).hexdigest() != expected_sha:
        raise SpecVaultError(f"写入后复核快照 SHA-256 失败：{relpath}")
    return relpath


def read_verified_snapshot(
    project_root: Path, pinned: PinnedSnapshot
) -> tuple[bytes, str]:
    root = project_root.absolute()
    _verify_existing_dir_chain(root)
    relpath = _validate_snapshot_relpath(
        pinned.snapshot_relpath,
        pinned.document_sha256,
        field="pinned.snapshot_relpath",
    )
    snapshots_dir = snapshots_dir_path(root)
    _check_real_dir(snapshots_dir, label="spec_snapshots 目录", must_exist=True)
    target = snapshots_dir / relpath
    resolved_dir = snapshots_dir.resolve()
    resolved_target = target.resolve()
    if not resolved_target.is_relative_to(resolved_dir):
        raise SpecVaultError(f"快照路径越界：{relpath}")
    _check_real_file(target, label="固定快照文件", must_exist=True)
    try:
        raw = target.read_bytes()
    except OSError as exc:
        raise SpecVaultError(f"无法读取固定快照文件 {relpath}：{exc}") from exc
    actual_sha = hashlib.sha256(raw).hexdigest()
    if actual_sha != pinned.document_sha256:
        raise SpecVaultError(
            f"固定快照 {pinned.spec_id}@{pinned.version} 哈希校验失败，可能已被篡改"
        )
    return raw, actual_sha


def save_adoption_ledger(project_root: Path, ledger: SpecAdoptionLedger) -> None:
    payload = ledger.to_dict()
    validate_ledger_dict(payload)
    auto_pm_dir = _ensure_safe_dir_chain(project_root, ".auto-pm")
    target = auto_pm_dir / "spec_adoption.json"
    _check_real_file(target, label="工程采用台账", must_exist=False)
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_bytes(target, encoded)
    _check_real_file(target, label="工程采用台账", must_exist=True)
    parse_adoption_ledger_bytes(target.read_bytes())
