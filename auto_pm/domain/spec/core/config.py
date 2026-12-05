"""PLC-HMI 概念映射：SFB 库函数（规范配置（规范检查规则/参数配置））

像 PLC 的 SFB/SFC 系统函数，被 FB 功能块（application/*_facade.py）调用，
不直接暴露给 HMI 画面。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any

import yaml

from auto_pm.infrastructure.utils.file_utils import write_file

from .vault import LEGACY_VAULT_DIR, SpecVault, resolve_spec_vault

DEFAULT_SPEC_DIRS = [
    "00_Obsidian_Base全局规范文件仓库/01_项目管理域",
    "00_Obsidian_Base全局规范文件仓库/02_Python开发域",
    "00_Obsidian_Base全局规范文件仓库/03_PLC自动化域",
    "00_Obsidian_Base全局规范文件仓库/04_驾驶舱与全栈域",
    "0100_PLC自动化/00_通用规范",
    "01_Project自动化项目管理/00_通用规范",
]

DEFAULT_ARCHIVE_DIR = "00_Obsidian_Base全局规范文件仓库/_archive"

DEFAULT_REGISTRY_PATH = "00_Obsidian_Base全局规范文件仓库/spec_registry.json"

CHECK_SCOPES = ("workspace", "project")

DEFAULT_OUTPUT_PATHS = {
    "pm_index": "00_Obsidian_Base全局规范文件仓库/00_INDEX_全局规范索引.md",
    "plc_readme": "0100_PLC自动化/00_通用规范/README.md",
    "python_readme": "01_Project自动化项目管理/00_通用规范/README.md",
    "report": "00_Obsidian_Base全局规范文件仓库/health_report.md",
}

DOMAIN_CONFIG: dict[str, dict[str, Any]] = {
    "pm": {
        "title": "全局规范索引",
        "output_path": "00_Obsidian_Base全局规范文件仓库/00_INDEX_全局规范索引.md",
        "sub_domains": {
            "00_元规则与治理": "元规则与治理",
            "01_启动阶段": "启动阶段",
            "02_规划阶段": "规划阶段",
            "03_执行管控": "执行管控",
            "04_变更管理": "变更管理",
            "05_收尾验收": "收尾验收",
        },
    },
    "plc": {
        "title": "PLC自动化项目通用规范库",
        "output_path": "0100_PLC自动化/00_通用规范/README.md",
        "sub_domains": {
            "03_PLC自动化域": "PLC自动化规范",
            "PLC编程": "PLC编程规范",
            "项目管理": "项目管理规范",
        },
    },
    "python": {
        "title": "Python自动化项目通用规范库",
        "output_path": "01_Project自动化项目管理/00_通用规范/README.md",
        "sub_domains": {
            "02_Python开发域": "Python开发规范",
            "Python开发": "Python开发规范",
        },
    },
    "cockpit": {
        "title": "驾驶舱与全栈开发规范库",
        "output_path": "00_Obsidian_Base全局规范文件仓库/04_驾驶舱与全栈域/README.md",
        "sub_domains": {
            "04_驾驶舱与全栈域": "驾驶舱与全栈规范",
        },
    },
}

CORE_IDS: dict[str, list[str]] = {
    "plc": ["LSP-905", "LSP-907"],
    "python": ["CODE-210"],
}

AUTO_GENERATED_HEADER = "⚠️ 本文件由spec_registry.json自动生成，请勿手动编辑"

DOMAIN_ORDER = ["pm", "plc", "python", "cross-domain"]

DOMAIN_LABELS = {
    "pm": "项目管理域 (PM)",
    "plc": "PLC自动化域 (PLC)",
    "python": "Python开发域 (Python)",
    "cross-domain": "跨域通用 (Cross-Domain)",
}

SUB_DOMAIN_ORDER = {
    "00_元规则与治理": 0,
    "01_启动阶段": 1,
    "02_规划阶段": 2,
    "03_执行管控": 3,
    "04_变更管理": 4,
    "05_收尾验收": 5,
    "PLC编程": 10,
    "项目管理": 11,
    "Python开发": 20,
    "_archive/deprecated": 90,
    "_archive/history": 91,
}

LIFECYCLE_ICONS = {
    "stable": "🟢",
    "deprecated": "🟡",
    "archived": "⚪",
    "draft": "🔵",
}


@dataclass
class WorkspaceConfig:
    workspace: Path
    spec_dirs: list[str] = field(default_factory=lambda: list(DEFAULT_SPEC_DIRS))
    archive_dir: str = DEFAULT_ARCHIVE_DIR
    registry_path: str = DEFAULT_REGISTRY_PATH
    output_paths: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_OUTPUT_PATHS))
    use_spec_vault: bool = True
    workspace_writes_only: bool = False

    @cached_property
    def vault(self) -> SpecVault | None:
        if self.use_spec_vault and self.registry_path == DEFAULT_REGISTRY_PATH:
            return resolve_spec_vault(self.workspace)
        return None

    def resolve_document(self, canonical_path: str) -> Path:
        if self.vault is None:
            return (self.workspace / canonical_path).resolve()
        return self.vault.resolve_document(canonical_path)

    def guard_write(self, target: Path | None = None) -> None:
        if self.workspace_writes_only and target is not None:
            from auto_pm.infrastructure.control_root_guard import ControlRootGuardError, require_safe_workspace_path
            from .vault import SpecVaultError

            try:
                local = require_safe_workspace_path(self.workspace, target, label="规范写入文件")
            except ControlRootGuardError as error:
                raise SpecVaultError(str(error)) from error
            parts = tuple(p.casefold() for p in local.relative_to(self.workspace).parts)
            if any(p in {".git", "sys-2026-001_workspacegovernance"} for p in parts):
                raise SpecVaultError("规范文件不得写入工作室治理目录。")
            if ".auto-pm" in parts:
                pid = self.workspace.name.partition("_")[0] if "_" in self.workspace.name else "UNKNOWN"
                if local != self.workspace / ".auto-pm" / f"retry_tracker_{pid}.json":
                    raise SpecVaultError("规范文件不得写入工作室内部状态目录。")
            if local.exists() and (not local.is_file() or local.stat().st_nlink != 1):
                raise SpecVaultError("规范写入需要工作空间内独立的普通文件。")
        # 缓存的服务可能早于用户改选规范库。写入时也核对当前选择。
        if self.vault is not None:
            self.vault.guard_write(target)
        current = resolve_spec_vault(self.workspace)
        if target is not None or self.vault is not None:
            current.guard_write(target)

    def write_text(self, target: Path, content: str) -> None:
        self.guard_write(target)
        if resolve_spec_vault(self.workspace).bound and target.is_file() and target.stat().st_nlink > 1:
            # 显式配置的外部文件可能与共享规范硬链接，替换目录项以保留原规范。
            write_file(str(target), content)
        else:
            target.write_text(content, encoding="utf-8")

    @property
    def full_registry_path(self) -> Path:
        if self.vault is not None:
            return self.vault.registry_path
        return self.workspace / self.registry_path

    @property
    def full_archive_dir(self) -> Path:
        if self.vault is not None and self.vault.bound:
            return self.vault.resolve_document("_archive")
        return self.workspace / self.archive_dir

    @property
    def full_spec_dirs(self) -> list[Path]:
        if self.vault is not None and self.vault.bound:
            return [self.vault.root]
        return [self.workspace / d for d in self.spec_dirs]

    @property
    def full_output_paths(self) -> dict[str, Path]:
        if self.vault is not None and self.vault.bound:
            return {
                key: self.vault.resolve_document(value) for key, value in self.output_paths.items()
                if Path(value).parts[0] == LEGACY_VAULT_DIR
            }
        return {k: self.workspace / v for k, v in self.output_paths.items()}


def load_config(config_path: str | Path | None = None) -> WorkspaceConfig:
    if config_path is not None:
        config_path = Path(config_path)
        if config_path.exists():
            with open(config_path, encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            workspace = Path(data.get("workspace", ".")).resolve()
            spec_dirs = data.get("spec_dirs", list(DEFAULT_SPEC_DIRS))
            archive_dir = data.get("archive_dir", DEFAULT_ARCHIVE_DIR)
            registry_path = data.get("registry_path", DEFAULT_REGISTRY_PATH)
            output_paths = data.get("output_paths", dict(DEFAULT_OUTPUT_PATHS))
            return WorkspaceConfig(
                workspace=workspace,
                spec_dirs=spec_dirs,
                archive_dir=archive_dir,
                registry_path=registry_path,
                output_paths=output_paths,
                use_spec_vault=False,
            )

    workspace = Path(".").resolve()
    return WorkspaceConfig(workspace=workspace)
