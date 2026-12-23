"""PLC-HMI 概念映射：SFB 库函数（路径工具（工作空间路径解析/标准化））

像 PLC 的 SFB/SFC 系统函数，被 FB 功能块（application/*_facade.py）调用，
不直接暴露给 HMI 画面。

--- 原始注释 ---

统一路径约定常量（CHG-SCPT-2026-146 5大过程组重组）

集中定义工作空间和项目内的目录结构约定，消除散落在各模块的硬编码路径。

目录约定来源：
- PROJ-016 V1.2.0：5大过程组项目结构模板（启动/规划/执行/监控/收尾）
- 043 V2.0.0：变更管理目录结构（04_监控/01_变更管理/）
- 210/211/220：Python 项目目录结构

破坏性切换说明（CHG-SCPT-2026-146）：
- 删除 PM_DIR_PLC/PM_DIR_PYTHON/PROJECT_INFO_DIR 等旧常量
- 新增5大过程组目录常量（PG_INITIATING_DIR 等）
- 变更管理路径统一为 04_监控/01_变更管理/（不再区分 PLC/Python）
- PLC 项目旧路径（00_项目管理/）暂由 plc/checker.py 硬编码保留，阶段3.2更新模板时统一迁移
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from uuid import uuid4

# ── 工作空间级目录 ─────────────────────────────────────────

#: 工作空间下存放"在研项目"的子目录
WORKSPACE_PROJECTS_SUBDIR: Final[str] = "02_在研项目"


# ── 5大过程组目录（CHG-SCPT-2026-146） ─────────────────────

#: 启动过程组目录（项目基础信息、立项表）
PG_INITIATING_DIR: Final[str] = "01_启动"

#: 规划过程组目录（PRD/INT/DSN/TEC/里程碑）
PG_PLANNING_DIR: Final[str] = "02_规划"

#: 执行过程组目录（迭代计划、迭代记录）
PG_EXECUTING_DIR: Final[str] = "03_执行"

#: 监控过程组目录（变更管理、整改项、台账对账）
PG_MONITORING_DIR: Final[str] = "04_监控"

#: 模板 PLC 项目的历史监控目录名（与标准的 04_监控 并认，TD-SW008-035/191）
LEGACY_MONITORING_DIR: Final[str] = "11_监控"

#: 收尾过程组目录（发布说明、交付清单、PM_SESSION归档）
PG_CLOSING_DIR: Final[str] = "05_收尾"

#: 5大过程组目录列表（用于项目识别和结构检查）
PROCESS_GROUP_DIRS: Final[list[str]] = [
    PG_INITIATING_DIR,
    PG_PLANNING_DIR,
    PG_EXECUTING_DIR,
    PG_MONITORING_DIR,
    PG_CLOSING_DIR,
]


# ── 项目级目录（PLC 项目，LSP-907 §3.1） ────────────────────
# 注：PLC_STD_DIRS 暂保留旧结构，阶段3.2更新 PLC 模板时统一迁移到5大过程组

#: PLC 项目根目录下的标准子目录（LSP-907 §3.1，暂保留旧结构）
PLC_STD_DIRS: Final[list[str]] = [
    "02_PLC程序/通用ST程序及变量表",
    "03_HMI设计",
    "04_现场调试",
    "04_变更管理",
    "PRD",
]

#: PRD 文档目录名（默认/首选）
PRD_DIR: Final[str] = "PRD"

#: PRD 文档目录名候选列表（按优先级排序，用于兼容不同命名习惯）
#: 支持: PRD（标准）、00_程序方案（定制项目）
PRD_DIR_CANDIDATES: Final[list[str]] = ["PRD", "00_程序方案"]


# ── 变更管理目录（CHG-SCPT-2026-146 5大过程组统一） ────────

#: 变更单存放目录（5大过程组统一路径，不再区分 PLC/Python）
CHANGE_REQUESTS_PATH: Final[list[str]] = [
    PG_MONITORING_DIR, "01_变更管理", "01_变更单"
]

#: 变更记录存放目录（5大过程组统一路径）
CHANGE_RECORDS_PATH: Final[list[str]] = [
    PG_MONITORING_DIR, "01_变更管理", "02_变更记录"
]

#: 变更单扫描路径（不含最后的 01_变更单，用于递归扫描）
CHANGE_SCAN_PATH: Final[list[str]] = [
    PG_MONITORING_DIR, "01_变更管理"
]

#: 立项表搜索路径（5大过程组统一路径）
PROJECT_INIT_PATH: Final[list[str]] = [PG_INITIATING_DIR]

#: Python 项目规范必需目录
PYTHON_REQUIRED_DIRS: Final[list[str]] = ["tests", PG_INITIATING_DIR]


# ── PRD 文档命名（LSP-907 + SysLib FB 标准） ───────────────

#: 标准 PRD 文档列表
STD_PRD_DOCS: Final[list[str]] = [
    "需求分析文档_REQ.md",
    "接口文档_INT.md",
    "详细设计说明书_DSN.md",
    "技术方案文档_TEC.md",
]


# ── 默认项目存放目录（V1.0.1 新增） ─────────────────────────

#: 默认项目存放目录名（相对于工作区）
DEFAULT_PROJECTS_DIRNAME: Final[str] = "0100_项目"


# ── 便捷函数 ───────────────────────────────────────────────

def join_path(*parts: str) -> str:
    """跨平台拼接路径（os.path.join 的语义化包装）"""
    return os.path.join(*parts)


_WORKSPACE_CONFIG_NAME = ".auto-pm-workspace"


def get_config_file_path() -> str:
    """获取当前用户的工作空间偏好文件路径。"""
    if sys.platform == "win32":
        config_home = Path(os.environ.get("APPDATA", ""))
        if not config_home.is_absolute():
            config_home = Path.home() / "AppData" / "Roaming"
    elif sys.platform == "darwin":
        config_home = Path.home() / "Library" / "Application Support"
    else:
        config_home = Path(os.environ.get("XDG_CONFIG_HOME", ""))
        if not config_home.is_absolute():
            config_home = Path.home() / ".config"
    return str(config_home / "auto-pm" / _WORKSPACE_CONFIG_NAME)


def _legacy_workspace_config_path() -> Path:
    return Path(__file__).parents[2] / _WORKSPACE_CONFIG_NAME


def read_workspace_preference() -> Path | None:
    """读取有效的工作空间偏好，兼容安装目录中的旧记录。"""
    return _workspace_preference()[0]


def _workspace_preference() -> tuple[Path | None, bool]:
    """Return the preferred root and distinguish an unusable install record from no record."""
    user_config = Path(get_config_file_path())
    for config_file in (user_config, _legacy_workspace_config_path()):
        try:
            configured = config_file.read_bytes().decode("utf-8")
            # 新记录写入完整绝对路径，保留路径自身的空白字符；旧记录可包含首尾空白。
            if config_file != user_config:
                configured = configured.strip()
            if configured:
                workspace = _absolute_from(config_file.parent, configured)
                if workspace.is_dir():
                    return workspace, False
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            pass
        if config_file != user_config:
            return None, True
    return None, False


def write_workspace_preference(workspace: str) -> None:
    """用同一目录中的临时文件原子替换用户偏好。"""
    write_user_preference(Path(get_config_file_path()), workspace)


def write_user_preference(config_file: Path, value: str) -> None:
    """原子写入当前用户目录中的单项偏好。"""
    config_file.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = config_file.with_name(f"{uuid4().hex}.tmp")
    staged = False
    try:
        # Windows 的 tempfile 会在 ACL 拒绝时重复尝试。独占创建让权限错误立即返回。
        with open(
            temporary_path, "x", encoding="utf-8", newline="",
            opener=lambda path, flags: os.open(path, flags, 0o600),
        ) as temporary:
            staged = True
            temporary.write(value)
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_path, config_file)
        staged = False
    finally:
        if staged:
            temporary_path.unlink(missing_ok=True)


_WORKSPACE_ANCHORS = (
    ".auto-pm",
    ".git",
    "00_Obsidian_Base全局规范文件仓库",
    "0100_PLC自动化",
    "01_Project自动化项目管理",
    "Workspace_Handoff_Document.md",
    "AGENTS.md",
)


def _absolute_from(base: Path, value: str | Path) -> Path:
    return Path(os.path.abspath(base / value))


def _discover_workspace(caller: Path) -> Path:
    home = Path.home()
    for parent in (caller, *caller.parents):
        if parent != caller and (parent == home or parent == parent.parent):
            break
        if any((parent / anchor).exists() for anchor in _WORKSPACE_ANCHORS):
            return parent
    return caller


@dataclass(frozen=True)
class WorkspacePaths:
    """Resolve product, project and legacy state locations at the application boundary."""

    workspace_root: Path
    control_root: Path
    runtime_root: Path
    stale_install_preference: bool = False

    @classmethod
    def resolve(cls, workspace: str = "", control_root: str = "") -> WorkspacePaths:
        caller = Path(os.path.abspath(os.environ.get("AUTO_PM_CALLER_CWD") or os.getcwd()))
        selected = workspace or os.environ.get("AUTO_PM_WORKSPACE", "")
        if selected:
            workspace_path, stale = _absolute_from(caller, selected), False
        else:
            configured, stale = _workspace_preference()
            workspace_path = configured or _discover_workspace(caller)
        control_path = _absolute_from(caller, control_root) if control_root else workspace_path
        return cls(workspace_path, control_path, Path(__file__).resolve().parents[3], stale)

    @property
    def state_root(self) -> Path:
        """Keep the legacy state location during the compatibility phase."""
        return self.control_root / ".auto-pm"


#: 工具自己的发布目录（相对工作区）。项目绝不能创建在它下面：回退到旧版本时会连项目一起被换掉（N1）。
RELEASES_RELATIVE_PARTS: Final[tuple[str, ...]] = ("00_Infrastructure", "auto_pm", "releases")

_PYTHON_RESEARCH_RELATIVE_PATH: Final[tuple[str, ...]] = (
    "01_Project自动化项目管理",
    "Python自动化项目总库",
    "02_在研项目",
)


def project_workspace_for_parent(directory: Path) -> Path | None:
    """Identify the numbering root of a standard category, including its subfolders."""
    for parent in (directory, *directory.parents):
        if parent.name in (DEFAULT_PROJECTS_DIRNAME, "0100_PLC自动化"):
            return parent.parent
        if parent.match(str(Path(*_PYTHON_RESEARCH_RELATIVE_PATH))):
            return parent.parents[len(_PYTHON_RESEARCH_RELATIVE_PATH) - 1]
    return None


class ProjectDestinationError(ValueError):
    """The place a new project was asked to go is not acceptable; nothing was created."""


def installed_templates_dir() -> Path:
    """Use the full product's existing templates, or the standalone wheel's resources."""
    package = Path(__file__).resolve().parents[2]
    full = package.parent / "templates"
    if full.is_dir() and (package.parent / "main.py").is_file() and (package.parent / "pyproject.toml").is_file():
        return full
    return package / "templates"


def project_folder_name(project_id: str, project_name: str) -> str:
    """A project must be a single portable directory name, visible to the scanner."""
    from auto_pm.application.core.project_scanner import unfindable_project_folder

    for value in (project_id, project_name):
        if (not value.strip() or value.endswith((" ", ".")) or
                any(ord(c) < 32 or c in '<>:"/\\|?*' for c in value)):
            raise ProjectDestinationError("请输入可作为文件夹名的项目编号和名称。")
    folder = f"{project_id}_{project_name}"
    if reason := unfindable_project_folder(folder):
        raise ProjectDestinationError(reason)
    return folder


def _inside_releases(path: str) -> bool:
    parts = [part.lower() for part in os.path.normpath(os.path.realpath(path)).replace("\\", "/").split("/") if part]
    wanted = [part.lower() for part in RELEASES_RELATIVE_PARTS]
    return any(parts[i : i + len(wanted)] == wanted for i in range(len(parts) - len(wanted) + 1))


def resolve_project_destination(workspace_root: str, stack: str, dest_dir: str | None = None) -> str:
    """The folder a new project is created in - the one rule for the command line and the workbench window.

    ``dest_dir`` (already anchored to where the user typed the command) wins; otherwise PLC projects go to
    ``0100_PLC自动化`` and the others to the Python research folder, or ``0100_项目`` when the workspace has none -
    always below ``workspace_root``, never below the folder of the release that happens to be running.  A folder
    inside the tool's own ``releases`` tree is refused whoever asked for it.
    """

    if dest_dir:
        root = os.path.abspath(dest_dir)
    elif stack == "plc":
        root = os.path.join(workspace_root, "0100_PLC自动化")
    else:
        research_root = os.path.join(workspace_root, *_PYTHON_RESEARCH_RELATIVE_PATH)
        root = research_root if os.path.isdir(research_root) else os.path.join(workspace_root, DEFAULT_PROJECTS_DIRNAME)
    if _inside_releases(root):
        raise ProjectDestinationError(
            f"项目不能创建在工具的发布目录里（{root}）：回退版本时会连项目一起被换掉。"
            "请用 -w 指定工作区，或用 --dest-dir 指向工作区里的目录"
        )
    return root


def get_projects_subdir(workspace_root: str) -> str:
    """获取工作空间下的"在研项目"目录路径"""
    return os.path.join(workspace_root, WORKSPACE_PROJECTS_SUBDIR)


def get_change_requests_paths(project_path: str) -> list[str]:
    """获取变更单存放目录路径候选（标准 04_监控 在前，模板 PLC 项目的旧布局 11_监控 在后）

    调用方取第一个存在的目录。只列 04_监控 会让只有 11_监控 的项目的变更单
    进不了索引库（TD-SW008-191）。

    Args:
        project_path: 项目根目录

    Returns:
        变更单目录绝对路径列表（标准布局在前）
    """
    return [
        os.path.join(project_path, *CHANGE_REQUESTS_PATH),
        os.path.join(project_path, LEGACY_MONITORING_DIR, *CHANGE_REQUESTS_PATH[1:]),
    ]


def get_change_records_paths(project_path: str) -> list[str]:
    """获取变更记录存放目录路径（5大过程组统一路径，CHG-SCPT-2026-146）

    Args:
        project_path: 项目根目录

    Returns:
        包含变更记录目录绝对路径的列表（单元素）
    """
    return [os.path.join(project_path, *CHANGE_RECORDS_PATH)]


def get_prd_dir(project_path: str) -> str:
    """获取 PRD 文档目录路径（使用默认目录名 PRD）"""
    return os.path.join(project_path, PRD_DIR)


#: PRD 目录搜索路径（相对于项目根目录，按优先级排序）
#: 空字符串 "" 表示项目根目录本身
_PRD_SEARCH_PATHS: Final[list[str]] = [
    "",                         # 项目根目录（Python/非PLC项目）
    "02_PLC程序/PLC_ST",        # 标准PLC项目嵌套路径
]


def find_prd_dir(project_path: str) -> tuple[str, str] | None:
    """查找实际存在的 PRD 文档目录（按候选列表优先级，多层搜索）

    搜索策略：
    1. 先搜项目根目录下的候选目录名
    2. 再搜常见嵌套路径（如 02_PLC程序/PLC_ST/）下的候选目录名

    Args:
        project_path: 项目根目录

    Returns:
        (绝对路径, 目录名) 或 None（未找到任何候选目录）
    """
    for search_path in _PRD_SEARCH_PATHS:
        base = os.path.join(project_path, search_path) if search_path else project_path
        for candidate in PRD_DIR_CANDIDATES:
            candidate_path = os.path.join(base, candidate)
            if os.path.isdir(candidate_path):
                return (candidate_path, candidate)
    return None
