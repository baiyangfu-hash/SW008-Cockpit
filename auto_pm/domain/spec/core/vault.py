"""选择用户共用的只读规范库，兼容工作空间内的旧库。"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

import yaml

from auto_pm.application.core.paths import get_config_file_path, write_user_preference

_VERSION = re.compile(r"[vV]?\d+(?:\.\d+)+")

LEGACY_VAULT_DIR = "00_Obsidian_Base全局规范文件仓库"


class SpecVaultError(ValueError):
    """规范库或其用户偏好无法使用。"""


class SpecDocumentError(SpecVaultError):
    def __init__(self, status: str, message: str, document_version: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.document_version = document_version


def _preference_path() -> Path:
    return Path(get_config_file_path()).with_name("spec-vault.txt")


def _resolved(path: Path) -> Path:
    try:
        return path.resolve()
    except (RuntimeError, OSError, ValueError) as exc:
        raise SpecVaultError(f"无法解析规范路径 {path}：{exc}") from exc


@dataclass(frozen=True)
class SpecVault:
    root: Path
    bound: bool

    @property
    def registry_path(self) -> Path:
        return self.root / "spec_registry.json"

    @cached_property
    def _recorded_workspace(self) -> str | None:
        value = read_vault_registry(self).get("workspace_root")
        return value if isinstance(value, str) and value else None

    def _inside(self, path: Path) -> Path:
        resolved = _resolved(path)
        if not resolved.is_relative_to(self.root):
            raise SpecVaultError(f"路径超出共享规范库 {self.root}：{path}")
        return resolved

    def _document_exists(self, parts: tuple[str, ...]) -> bool:
        """只有明确缺失才可换用另一种相对路径，不能把访问故障或链接当作缺失。"""
        path = self.root
        for index, part in enumerate(parts):
            path = path / part
            try:
                info = path.lstat()
            except FileNotFoundError:
                return False
            except OSError as exc:
                raise SpecVaultError(f"无法核实规范路径：{path}") from exc
            attributes = getattr(info, "st_file_attributes", 0)
            if stat.S_ISLNK(info.st_mode) or attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                raise SpecVaultError(f"规范路径含链接或重解析点：{path}")
            expected = stat.S_ISREG if index == len(parts) - 1 else stat.S_ISDIR
            if not expected(info.st_mode):
                raise SpecVaultError(f"规范路径类型不符：{path}")
        return True

    def resolve_document(self, canonical_path: str) -> Path:
        if not isinstance(canonical_path, str) or not canonical_path.strip() or "\x00" in canonical_path:
            raise SpecVaultError("登记表缺少有效的 canonical_path")
        raw = canonical_path.replace("\\", "/")
        parts = PureWindowsPath(raw)
        if not self.bound:
            # 未选库时兼容旧登记表引用工作空间内其他规范目录的情况。
            old_path = self.root.parent / raw
            if not parts.anchor and not old_path.exists() and (self.root / raw).is_file():
                return _resolved(self.root / raw)
            return _resolved(old_path)
        if ".." in parts.parts:
            raise SpecVaultError(f"规范路径含上级目录：{canonical_path}")

        root_prefixed = False
        if Path(raw).is_absolute() and Path(raw).is_relative_to(self.root):
            parts = PureWindowsPath(Path(raw).relative_to(self.root))
        elif parts.anchor:
            # 搬迁后的绝对路径须有登记表记载的原工作空间及完整旧库前缀。
            recorded = self._recorded_workspace
            if recorded is None:
                raise SpecVaultError(f"无法核实旧规范库绝对路径：{canonical_path}")
            path_type = PureWindowsPath if PureWindowsPath(recorded).drive or "\\" in recorded else PurePosixPath
            old_root = path_type(recorded)
            recorded_path = path_type(raw)
            prefix = old_root / LEGACY_VAULT_DIR
            if not old_root.is_absolute() or not recorded_path.is_relative_to(prefix):
                raise SpecVaultError(f"绝对路径不在登记表记录的旧规范库内：{canonical_path}")
            parts = PureWindowsPath(*recorded_path.relative_to(prefix).parts)
        elif len(parts.parts) > 1 and parts.parts[0] == self.root.name:
            root_prefixed = True
        elif parts.parts and parts.parts[0] == LEGACY_VAULT_DIR:
            parts = PureWindowsPath(*parts.parts[1:])
        if not parts.parts or any(
            ":" in part or part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()
            for part in parts.parts
        ):
            raise SpecVaultError(f"无效的规范文件路径：{canonical_path}")
        if root_prefixed:
            # 登记路径可能已包含所选库名。只在库内比较两个精确位置，不搜索父目录。
            suffix = parts.parts[1:]
            if suffix[0] == self.root.name:
                raise SpecVaultError(f"规范路径重复包含库名：{canonical_path}")
            direct = self._document_exists(parts.parts)
            if self._document_exists(suffix):
                if direct:
                    raise SpecVaultError(f"规范路径存在两份候选正文：{canonical_path}")
                return self._inside(self.root.joinpath(*suffix))
        return self._inside(self.root.joinpath(*parts.parts))

    def status(self) -> str:
        try:
            self.registry_path.stat()
        except FileNotFoundError:
            return "unreadable" if self.bound else "unconfigured"
        except OSError:
            return "unreadable"
        try:
            read_vault_registry(self)
        except SpecVaultError:
            return "unreadable"
        return "ready"

    def guard_write(self, target: Path | None = None) -> None:
        if self.bound and (target is None or is_vault_target(self.root, target)):
            raise SpecVaultError(f"共享规范库为只读：{self.root}。请将报告输出到库外。")


def is_vault_target(root: Path, target: Path) -> bool:
    # 原子替换会改动文件所在目录，即使这个目录项本身是指向库外的符号链接。
    return any(candidate.is_relative_to(root) for candidate in (
        Path(os.path.abspath(target)), _resolved(target.parent) / target.name, _resolved(target),
    ))


def resolve_spec_vault(workspace: Path) -> SpecVault:
    preference = _preference_path()
    try:
        selected = preference.read_text(encoding="utf-8")
    except FileNotFoundError:
        return SpecVault(_resolved(workspace) / LEGACY_VAULT_DIR, bound=False)
    except (OSError, UnicodeError) as exc:
        raise SpecVaultError(f"无法读取规范库选择 {preference}：{exc}") from exc
    root = Path(selected)
    if not root.is_absolute():
        raise SpecVaultError(f"规范库选择不是绝对路径，请重新选择或清除：{preference}")
    return SpecVault(_resolved(root), bound=True)


def read_registry_file(path: Path) -> dict[str, Any]:
    """保留登记表元数据，将新旧 specs 形式统一为按编号索引的映射。"""
    try:
        def unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            obj = dict(pairs)
            if len(obj) != len(pairs):
                raise ValueError("JSON 对象包含重复字段")
            return obj

        if not path.is_file():
            raise SpecVaultError(f"规范登记表不存在或不是普通文件：{path}")
        data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=unique_keys)
    except (OSError, ValueError) as exc:
        raise SpecVaultError(f"无法读取规范登记表 {path}：{exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("specs"), (dict, list)):
        raise SpecVaultError(f"规范登记表缺少 specs 映射或列表：{path}")
    specs = data["specs"]
    entries = specs.items() if isinstance(specs, dict) else (
        (entry.get("spec_id") if isinstance(entry, dict) else None, entry) for entry in specs
    )
    normalized: dict[str, dict[str, Any]] = {}
    for spec_id, entry in entries:
        if not isinstance(spec_id, str) or not spec_id.strip() or not isinstance(entry, dict):
            raise SpecVaultError(f"规范登记表含无效编号或条目：{path}")
        if spec_id in normalized or entry.get("spec_id", spec_id) != spec_id:
            raise SpecVaultError(f"规范登记表编号重复或不一致：{spec_id}")
        normalized[spec_id] = entry
    return {**data, "specs": normalized}


def read_vault_registry(vault: SpecVault) -> dict[str, Any]:
    path = vault._inside(vault.registry_path) if vault.bound else vault.registry_path
    return read_registry_file(path)


def _read_verified_document(vault: SpecVault, spec_id: str, entry: dict[str, Any]) -> tuple[Path, str | None, bytes]:
    """核验登记版本及文件，兼容仅在登记表中记录版本的旧规范。"""
    version = entry.get("version")
    label = f"{spec_id}（登记版本 {version or '未知'}）"
    if not isinstance(version, str) or not _VERSION.fullmatch(version.strip()):
        raise SpecDocumentError("unknown_version", f"{label}：无法核实登记版本")
    try:
        path = vault.resolve_document(entry.get("canonical_path", ""))
        if not path.is_file():
            raise FileNotFoundError(2, "规范文件不存在或不是普通文件", str(path))
        raw = path.read_bytes()
        content = raw.decode("utf-8-sig")
    except FileNotFoundError as exc:
        raise SpecDocumentError("missing_document", f"{label}：规范文件不存在 {exc.filename}") from exc
    except (OSError, ValueError) as exc:
        raise SpecDocumentError("unreadable_document", f"{label}：无法读取规范文件，{exc}") from exc

    if not content.strip():
        raise SpecDocumentError("missing_document", f"{label}：规范文件没有正文 {path}")
    lines = content.splitlines()
    if lines[0].strip() != "---":
        return path, None, raw
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() in ("---", "..."))
        metadata = yaml.safe_load("\n".join(lines[1:end])) or {}
    except (StopIteration, yaml.YAMLError) as exc:
        raise SpecDocumentError("unreadable_document", f"{label}：规范 frontmatter 不完整或格式错误") from exc
    if not any(line.strip() for line in lines[end + 1:]):
        raise SpecDocumentError("missing_document", f"{label}：规范文件没有正文 {path}")
    if not isinstance(metadata, dict):
        raise SpecDocumentError("unreadable_document", f"{label}：规范 frontmatter 应为映射")
    file_version = str(metadata["version"]) if "version" in metadata else None
    file_id = metadata.get("spec_id", metadata.get("id", spec_id))
    if file_id != spec_id:
        raise SpecDocumentError("id_mismatch", f"{label}：文件编号为 {file_id}", file_version)
    if file_version is not None and not _VERSION.fullmatch(file_version.strip()):
        raise SpecDocumentError("unknown_version", f"{label}：无法核实文件版本 {file_version}", file_version)
    if file_version is not None and file_version.strip().lstrip("Vv") != version.strip().lstrip("Vv"):
        raise SpecDocumentError("version_mismatch", f"{label}：文件版本为 {file_version}", file_version)
    return path, file_version, raw


def inspect_vault_document(vault: SpecVault, spec_id: str, entry: dict[str, Any]) -> tuple[Path, str | None]:
    path, version, _ = _read_verified_document(vault, spec_id, entry)
    return path, version


def read_agent_spec_documents(
    workspace: Path, spec_sources: tuple[tuple[str, str, str], ...],
    *, expected_sha256: tuple[tuple[str, str], ...] | None = None,
) -> list[dict[str, str]]:
    """Return the applicable texts for a work order, checking its approved bindings."""
    if not spec_sources:
        raise SpecVaultError("当前工单尚未绑定规范。")
    workspace = Path(workspace).resolve()
    vault = resolve_spec_vault(workspace)
    entries = read_vault_registry(vault)["specs"]
    documents = []
    for spec_id, approved_path, version in spec_sources:
        entry = entries.get(spec_id)
        if not entry or entry.get("version") != version or entry.get("lifecycle") not in ("active", "stable"):
            raise SpecVaultError(f"规范 {spec_id} 已变更或停用，请复核这张工单的规范版本。")
        path = vault.resolve_document(entry.get("canonical_path", ""))
        approved = (workspace / approved_path).resolve()
        if path != approved or (not vault.bound and not path.is_relative_to(workspace)):
            raise SpecVaultError(f"规范 {spec_id} 的来源与工单绑定不一致。")
        _, _, raw = _read_verified_document(vault, spec_id, entry)
        documents.append({"spec_id": spec_id, "version": version,
                          "text": raw.decode("utf-8-sig"), "sha256": hashlib.sha256(raw).hexdigest()})
    if expected_sha256 is not None and spec_document_hashes(documents) != expected_sha256:
        raise SpecVaultError("规范原文与范围卡绑定的 SHA256 不一致，请复核规范并重新送审。")
    return documents


def spec_document_hashes(documents: list[dict[str, str]]) -> tuple[tuple[str, str], ...]:
    return tuple((doc["spec_id"], doc["sha256"]) for doc in documents)


def validate_vault_document(vault: SpecVault, spec_id: str, entry: dict[str, Any]) -> Path:
    path, _ = inspect_vault_document(vault, spec_id, entry)
    return path


def bind_spec_vault(root: Path) -> SpecVault:
    vault = SpecVault(_resolved(root.expanduser()), bound=True)
    read_vault_registry(vault)
    preference = _preference_path()
    vault.guard_write(preference)
    try:
        write_user_preference(preference, str(vault.root))
    except OSError as exc:
        raise SpecVaultError(f"无法保存所选规范库 {preference}：{exc}") from exc
    return vault


def clear_spec_vault() -> None:
    preference = _preference_path()
    try:
        preference.unlink(missing_ok=True)
    except OSError as exc:
        raise SpecVaultError(f"无法清除规范库选择 {preference}：{exc}") from exc
