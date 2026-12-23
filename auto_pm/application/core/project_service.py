"""PLC-HMI 概念映射：SFB 库函数（ProjectService）

像 PLC 的 SFB/SFC 系统函数，提供底层项目数据操作能力。
被 FB_Workbench（workbench_facade.py）调用，不直接暴露给 HMI 画面。

--- 原始注释 ---
项目 CRUD Service

扫描工作空间内的项目，读取项目元数据，提供列表/查询能力。
项目识别规则（满足任一）：
- 目录下存在 .copier-answers.yml（Copier 生成的项目）
- 目录下存在 .plc.json（PLC 项目配置）
- 目录下存在 PM_SESSION_*.md（项目管理会话文件）

M3-Iter1 重构：扫描/识别逻辑提取到 ProjectScanner，本类通过组合方式使用。
保留旧方法签名（_read_copier_answers 等）以向后兼容，内部委托给 scanner。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import sqlite3
import stat
import tempfile
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import yaml

from auto_pm.application.core.constants import get_template_name
from auto_pm.application.core.local_project_registration import local_children
from auto_pm.application.core.paths import PROJECT_INIT_PATH, resolve_project_destination
from auto_pm.application.core.personal_project import REGISTRY, personal_project_mapping
from auto_pm.application.core.project_scanner import ProjectIdentityError, ProjectScanner
from auto_pm.domain.models import ProjectInfo, ProjectListItem, ProjectRecord
from auto_pm.domain.models.project import VALID_BUSINESS_LINES, extract_business_line
from auto_pm.infrastructure.db.connection import DatabaseManager
from auto_pm.infrastructure.db.repository import ChangeRequestRepository, ProjectRepository
from auto_pm.infrastructure.git_hook_install import (
    HookInstallError,
    earlier_portable_hook,
    hook_contents,
    hook_launcher_argv,
    install_owned_hooks,
    project_hooks_directory,
)
from auto_pm.infrastructure.studio_guard import studio_action
from auto_pm.infrastructure.studio_journal import StudioStateError
from auto_pm.infrastructure.user_name import current_user_name
from auto_pm.infrastructure.utils.file_utils import StaleFileError, get_mtime, write_file

log = logging.getLogger(__name__)

# C Fix (CHG-SCPT-2026-148): import 阶段自动生成 SHC-014 兼容索引
# 按文件名后缀扫描 req/int/tec/dsn 文档，追加到 PM_SESSION §4
_SHC014_SCAN_PATTERNS: list[tuple[str, str]] = [
    ("req", "_REQ"),
    ("int", "_INT"),
    ("tec", "_TEC"),
    ("dsn", "_DSN"),
]
_SHC014_MARKER = "<!-- auto-pm SHC-014 兼容索引，由 import 自动生成 -->"
_SHC014_SEC4_RE = re.compile(r"^## 4[.\s]", re.MULTILINE)
_SHC014_ENTRY_RE = re.compile(r"^-\s*(req|int|dsn|tec)\s*:", re.MULTILINE | re.IGNORECASE)
_SHC014_NEXT_SEC_RE = re.compile(r"^## \d", re.MULTILINE)


def _project_service_root(service: ProjectService) -> str:
    return service.workspace_root


def _plain_entry_exists(path: Path, *, directory: bool) -> bool:
    """Only ENOENT proves absence. Never follow a roster link or junction."""
    try:
        meta = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as error:
        raise ProjectIdentityError("无法核实项目目录或团队名册，请检查访问权限。") from error
    plain = stat.S_ISDIR(meta.st_mode) if directory else stat.S_ISREG(meta.st_mode) and meta.st_nlink == 1
    if not plain or getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ProjectIdentityError("无法核实项目目录或团队名册，请检查文件类型与链接。")
    return True


def _require_complete_ids(scanner: ProjectScanner) -> None:
    if scanner.numbering_incomplete:
        raise ProjectIdentityError("项目身份扫描不完整，无法核实编号，请检查目录和项目元数据。")


class ProjectService:
    """项目 CRUD Service

    通过组合 ProjectScanner 实现扫描/识别职责分离。
    本类保留对外的旧方法签名（如 _read_copier_answers）以避免破坏调用方，
    内部全部委托给 self._scanner。
    """

    # 保留旧常量名以兼容外部引用
    COPIER_ANSWERS_FILE = ProjectScanner.COPIER_ANSWERS_FILE
    PLC_JSON_FILE = ProjectScanner.PLC_JSON_FILE
    PM_SESSION_PREFIX = ProjectScanner.PM_SESSION_PREFIX

    def __init__(self, workspace_root: str, db: DatabaseManager | None = None) -> None:
        self.workspace_root = os.path.abspath(workspace_root)
        self.db = db
        self._repo: ProjectRepository | None = ProjectRepository(db) if db else None
        self._repo_change: ChangeRequestRepository | None = (
            ChangeRequestRepository(db) if db else None
        )
        # M3-Iter1: 组合 ProjectScanner，委托扫描/识别逻辑
        self._scanner = ProjectScanner(self.workspace_root)

    def inject_db(self, db: DatabaseManager) -> None:
        """运行时注入 DatabaseManager 并重建 Repository

        用于无法在构造时传入 db 的场景（如 UI 层先创建 Service，后初始化 DB）。

        Args:
            db: DatabaseManager 实例
        """
        self.db = db
        self._repo = ProjectRepository(db)
        self._repo_change = ChangeRequestRepository(db)

    # ── 项目列表 ──────────────────────────────────────────

    def list_projects(self, scan_depth: int = 4) -> list[ProjectInfo]:
        """扫描工作空间，返回所有项目

        Args:
            scan_depth: 最大扫描深度（默认4层）

        Returns:
            项目列表，按 project_id 排序；性质、状态从工作区登记表带上（CHG-SCPT-2026-650）
        """
        return self._scan_projects(scan_depth, identity_only=False)

    def _scan_projects(
        self, scan_depth: int = 4, *, identity_only: bool, for_write: bool = False
    ) -> list[ProjectInfo]:
        scanner = ProjectScanner(self.workspace_root, identity_only=True) if identity_only else self._scanner
        projects = scanner.scan(scan_depth=scan_depth)
        if for_write:
            _require_complete_ids(scanner)
            if not identity_only:  # A roster was positively identified. Never fall back to browsing.
                return self.with_registry(projects, strict=True)
        root = Path(self.workspace_root)
        personal = personal_project_mapping(root)
        if personal is not None:
            # Keep any subprojects visible to the professional project browser. The
            # selected checkout itself has the same local task ID in the CLI and GUI.
            selected = next((p for p in projects if Path(p.path) == root), None)
            if selected is None:
                selected = ProjectInfo(project_id=personal.project_id, name=root.name, path=str(root))
                projects.insert(0, selected)
            else:
                selected.project_id = personal.project_id
            from auto_pm.infrastructure.personal_workspace import personal_state_root

            slot = personal_state_root(root)
            if slot is not None:
                for mapping in local_children(root, slot):
                    path = root / mapping.project_root
                    existing = next((p for p in projects if Path(p.path) == path), None)
                    if existing is None:
                        projects.append(ProjectInfo(project_id=mapping.project_id, name=path.name, path=str(path)))
                    elif existing.project_id != mapping.project_id:
                        raise ValueError("所选工程与本地登记不一致")
            return projects
        return projects if identity_only else self.with_registry(projects)

    def with_registry(self, projects: list[ProjectInfo], *, strict: bool = False) -> list[ProjectInfo]:
        """给扫描出的项目带上登记表里的性质、状态；登记表读不出时两栏留空、registered 为 False，并记一条警告。

        写前查重传入 strict=True，读不出时拒绝继续。
        只读：不改登记表。按项目编号对；同一编号以登记表为准（登记表是这两栏的唯一真源）。
        """
        from auto_pm.application.core.workspace_registry_service import (
            WorkspaceRegistryError,
            WorkspaceRegistryService,
        )

        try:
            entries = {item.project_id: item for item in WorkspaceRegistryService(self.workspace_root).registry().projects}
        except (WorkspaceRegistryError, OSError) as error:
            if strict:
                raise ProjectIdentityError("无法核实团队名册，请先检查登记表。") from error
            log.warning("读不出工作区登记表，项目性质、状态显示为未登记: %s", error)
            return projects
        for project in projects:
            entry = entries.get(project.project_id)
            if entry is not None:
                project.registered = True
                project.kind = entry.kind
                project.status = entry.status
        return projects

    def list_projects_cached(self) -> list[ProjectInfo]:
        """从 DB 缓存读取项目列表（不扫描文件系统）

        Returns:
            项目列表，按 project_id 排序

        Raises:
            RuntimeError: 未注入 DatabaseManager
        """
        if self._repo is None:
            raise RuntimeError("未注入 DatabaseManager，无法使用缓存模式")
        records = self._repo.list_all()
        return [self._record_to_info(r) for r in records]

    def get_project_cached(self, project_id: str) -> ProjectInfo | None:
        """从 DB 缓存按 project_id 查询项目

        Raises:
            RuntimeError: 未注入 DatabaseManager
        """
        if self._repo is None:
            raise RuntimeError("未注入 DatabaseManager，无法使用缓存模式")
        record = self._repo.get_by_id(project_id)
        return self._record_to_info(record) if record else None

    def list_projects_filtered(
        self,
        stack: str | None = None,
        phase: str | None = None,
        business_line: str | None = None,
    ) -> list[ProjectInfo]:
        """按条件筛选项目（从 DB 缓存查询）

        Args:
            stack: 技术栈筛选 (plc/python/unknown)
            phase: 阶段筛选 (developing/commissioning/production/archived)
            business_line: 业务线筛选 (SW/DJ/ZD/XT/WX)

        Returns:
            筛选后的项目列表

        Raises:
            RuntimeError: 未注入 DatabaseManager
        """
        if self._repo is None:
            raise RuntimeError("未注入 DatabaseManager，无法使用缓存模式")

        # stack+phase 联合筛选 → Repository 无此方法，用 list_projects_cached 后内存筛选
        if stack and phase:
            projects = self.list_projects_cached()
            return [
                p
                for p in projects
                if p.stack == stack
                and p.phase == phase
                and (business_line is None or p.business_line == business_line)
            ]
        elif stack:
            records = self._repo.list_by_stack(stack)
        elif phase:
            records = self._repo.list_by_phase(phase)
        elif business_line:
            records = self._repo.list_by_business_line(business_line)
        else:
            return self.list_projects_cached()

        projects = [self._record_to_info(r) for r in records]

        # 叠加 business_line 筛选（当已按 stack 或 phase 筛选时）
        if business_line and (stack or phase):
            projects = [p for p in projects if p.business_line == business_line]
        return projects

    def list_projects_with_change_count(self) -> list[ProjectListItem]:
        """返回带变更数统计的项目列表（用于卡片展示）

        Raises:
            RuntimeError: 未注入 DatabaseManager
        """
        if self._repo is None or self.db is None or not Path(self.db.db_path).is_file():
            raise RuntimeError("工程索引尚不可用，请从工程目录读取清单")

        # An ID-keyed database cannot represent independent roots with the same legacy ID.
        projects = self.list_projects()
        result: list[ProjectListItem] = []
        for p in projects:
            change_count = (
                self._repo_change.count_by_project(p.project_id)
                if self._repo_change is not None
                else 0
            )
            result.append(
                ProjectListItem(
                    project_id=p.project_id,
                    name=p.name,
                    path=p.path,
                    stack=p.stack,
                    version=p.version,
                    phase=p.phase,
                    business_line=str(p.business_line) if p.business_line else "",
                    change_count=change_count,
                )
            )
        return result

    def generate_project_code(self, business_line: str) -> str:
        """自动生成项目编号：{业务线}-{年份}-{序号:03d}

        扫描工作空间中同业务线同年份的已有项目，取最大序号 +1。
        若未找到任何项目，从 001 开始。

        Args:
            business_line: 业务线代码（如 "SW", "DJ"）

        Returns:
            项目编号字符串（如 "SW-2026-009"）
        """
        import datetime

        if business_line not in VALID_BUSINESS_LINES:
            raise ValueError(
                f"业务线 {business_line!r} 不合法（{'、'.join(VALID_BUSINESS_LINES)}），不生成项目编号"
            )
        year = datetime.datetime.now().year
        prefix = f"{business_line}-{year}-"
        max_seq = 0

        try:
            projects = self.list_projects()
        except Exception as exc:
            raise ValueError(f"无法核验工作空间已有工程列表，已停止自动发号：{exc}") from exc

        if self._scanner.numbering_incomplete:
            raise ValueError("工程目录或历史元数据未能完整核验，已停止自动发号。")
        candidate_ids = list(self._scanner.scanned_ids)
        candidate_ids.extend(p.project_id for p in projects)
        registry_path = Path(self.workspace_root) / REGISTRY
        try:
            registry_path.lstat()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise ValueError("无法核实工程登记表，已停止自动发号。") from exc
        else:
            if registry_path.is_symlink() or not registry_path.is_file():
                raise ValueError(f"工程登记表路径异常或为符号链接，已停止自动发号：{registry_path}")
            try:
                payload = json.loads(registry_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                raise ValueError(f"无法读取或解析工程登记表，已停止自动发号：{exc}") from exc
            if not isinstance(payload, dict) or not isinstance(payload.get("projects"), list):
                raise ValueError("工程登记表格式异常（缺少 projects 列表），已停止自动发号。")
            for entry in payload["projects"]:
                if (
                    not isinstance(entry, dict)
                    or not isinstance(entry.get("project_id"), str)
                    or not entry["project_id"].strip()
                ):
                    raise ValueError("工程登记表条目缺少有效的 project_id，已停止自动发号。")
                candidate_ids.append(entry["project_id"].strip())

        for candidate in candidate_ids:
            pid = candidate.strip()
            if not pid:
                raise ValueError("工程编号为空，已停止自动发号。")
            if not pid.upper().startswith(prefix.rstrip("-")):
                continue
            if not re.fullmatch(re.escape(prefix) + r"[0-9]{3}", pid) or pid.endswith("-000"):
                raise ValueError("同业务线当年的历史编号无法核实，已停止自动发号。")
            max_seq = max(max_seq, int(pid[-3:]))

        if max_seq >= 999:
            raise ValueError("同业务线当年的三位项目编号已用尽，已停止自动发号。")
        return f"{business_line}-{year}-{max_seq + 1:03d}"

    def get_project_count(self) -> int:
        """获取项目总数（优先查缓存）"""
        if self._repo is not None and hasattr(self._repo, "count"):
            try:
                return int(self._repo.count())
            except Exception as e:
                log.warning("DB count 查询失败，返回 0: %s", e, exc_info=True)
                return 0
        try:
            return len(self.list_projects_cached())
        except Exception as e:
            log.warning("list_projects_cached 失败，返回 0: %s", e, exc_info=True)
            return 0

    def get_db_path(self) -> str:
        """获取 DB 文件路径（若未初始化则返回空字符串）"""
        if self.db is not None and hasattr(self.db, "db_path"):
            return str(self.db.db_path)
        return ""

    # ── 内部辅助方法 ──────────────────────────────────────────

    def get_project(self, project_id: str) -> ProjectInfo | None:
        """按 project_id 核对磁盘上的工程根；同号不能用 DB 的唯一键消歧

        Args:
            project_id: 项目编号，如 DJ-2099-901

        Returns:
            ProjectInfo 或 None（未找到）
        """
        if not project_id or not str(project_id).strip():
            return None

        matches = [project for project in self.list_projects() if project.project_id == project_id]
        if len(matches) > 1:
            locations = "、".join(sorted(project.path for project in matches))
            raise ProjectIdentityError(f"项目编号 {project_id} 对应多个工程：{locations}。请打开所需工程目录。")
        if matches:
            return matches[0]
        log.debug("项目未找到: %s", project_id)
        return None

    def find_project_path(self, project_id: str) -> str | None:
        """按 project_id 查询项目路径

        Args:
            project_id: 项目编号

        Returns:
            项目绝对路径或 None
        """
        if not project_id or not str(project_id).strip():
            return None
        proj = self.get_project(project_id)
        return proj.path if proj else None

    # ── 项目导入/分类/搜索 ──────────────────────────────

    def check_project_destination(
        self, project_id: str, destination: str, *, replace: bool = False, moving_from: str | None = None
    ) -> None:
        """Reject independent same-ID roots, including projects at an explicit external destination."""
        from auto_pm.infrastructure import native_registry

        dest = Path(destination).resolve()
        # Check IDs without loading display metadata. This never decides eligibility for personal creation.
        strict = native_registry.ENABLED
        identity_only = False
        if strict:
            roster = Path(self.workspace_root) / REGISTRY
            _plain_entry_exists(roster.parent, directory=True)
            identity_only = not _plain_entry_exists(roster, directory=False)
            existing = self._scan_projects(identity_only=identity_only, for_write=True)
        else:
            existing = self.list_projects()
        if not dest.is_relative_to(Path(self.workspace_root).resolve()):
            present = _plain_entry_exists(Path(destination).parent, directory=True) if strict else dest.parent.is_dir()
            if present:
                scanner = ProjectScanner(str(dest.parent), identity_only=identity_only)
                existing.extend(scanner.scan())
                if strict:
                    _require_complete_ids(scanner)
        allowed = {dest} if replace else set()
        if moving_from:
            allowed.add(Path(moving_from).resolve())
        conflicts = sorted({item.path for item in existing
                            if item.project_id == project_id and Path(item.path).resolve() not in allowed})
        if conflicts:
            raise ProjectIdentityError(f"项目编号 {project_id} 已被使用：{'、'.join(conflicts)}。请使用其他编号。")

    @contextmanager
    def reserve_project_destination(
        self, project_id: str, destination: str, *, replace: bool = False, moving_from: str | None = None
    ) -> Iterator[None]:
        """Serialize local creates/imports. OS releases SQLite's reservation if the process exits."""
        root_key = os.path.normcase(str(Path(self.workspace_root).resolve()))
        digest = hashlib.sha256(os.fsencode(root_key)).hexdigest()
        lock_path = Path(tempfile.gettempdir()) / f"sw008-project-create-{digest}.db"
        with closing(sqlite3.connect(lock_path, timeout=15.0)) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                raise ProjectIdentityError("另一次项目操作占用编号或无法取得编号锁，请稍后重试。") from error
            self.check_project_destination(project_id, destination, replace=replace, moving_from=moving_from)
            yield

    def import_project_id(self, source: str) -> str:
        from auto_pm.infrastructure import native_registry

        # Do not let a subsequent destination scan reset an incomplete source result.
        scanner = ProjectScanner(self.workspace_root, identity_only=True) if native_registry.ENABLED else self._scanner
        project = scanner.try_identify_project(source)
        if native_registry.ENABLED:
            _require_complete_ids(scanner)
        return project.project_id if project else self._extract_id_from_dirname(source)

    def import_project(
        self,
        src_path: str,
        business_line: str | None = None,
        move: bool = False,
        force: bool = False,
    ) -> str:
        """导入外部项目目录到工作空间：落点按技术栈，和 project create 同一个 resolve_project_destination

        Args:
            src_path: 源项目目录路径
            business_line: 业务线（默认从项目编号前缀推断）
            move: True 移动，False 复制
            force: True 强制覆盖已存在的目标目录

        Returns:
            导入后的项目绝对路径

        Raises:
            FileExistsError: 目标路径已存在且未指定 force
            FileNotFoundError: 源目录不存在
            ValueError: 源目录名会被扫描或登记跳过（TD-SW008-619）
        """
        import shutil

        src = os.path.abspath(src_path)
        if not os.path.isdir(src):
            raise FileNotFoundError(f"源目录不存在: {src}")

        dirname = os.path.basename(src)
        from auto_pm.application.core.project_scanner import unfindable_project_folder

        unfindable = unfindable_project_folder(dirname)  # TD-SW008-619：和命令行 project import 同一条
        if unfindable:
            raise ValueError(unfindable)
        # D-344 同类：窗口导入和命令行 project import、project create 同一个落点函数（PLC 进 0100_PLC自动化，其余进 Python 在研目录）
        dest_path = os.path.join(resolve_project_destination(self.workspace_root, self.detect_stack(src)), dirname)

        project_id = self.import_project_id(src)
        with self.reserve_project_destination(project_id, dest_path, replace=force, moving_from=src if move else None):
            if os.path.exists(dest_path):
                if not force:
                    raise FileExistsError(f"目标路径已存在: {dest_path}（使用 force=True 覆盖）")
                shutil.rmtree(dest_path, ignore_errors=True)

            os.makedirs(os.path.dirname(dest_path), exist_ok=True)

            if move:
                shutil.move(src, dest_path)
            else:
                shutil.copytree(src, dest_path)

            # 补全 .copier-answers.yml
            try:
                self.retrofit_project_by_path(dest_path)
            except FileExistsError:
                pass  # 已有 .copier-answers.yml，正常

        # 同步到 DB 缓存（如果 DB 已注入）
        if self.db is not None:
            try:
                self.sync_to_cache(force_full=True)
            except Exception as e:
                log.warning("导入后 DB 缓存同步失败: %s", e)

        log.info("项目已导入: %s -> %s", src, dest_path)
        return dest_path

    def classify_project(self, project_id: str, business_line: str) -> ProjectInfo:
        """更新项目业务线分类（写入 .copier-answers.yml 覆盖值）

        Args:
            project_id: 项目编号
            business_line: 业务线 (SW/DJ/ZD/XT/WX)

        Returns:
            更新后的 ProjectInfo

        Raises:
            FileNotFoundError: 项目不存在
        """
        return self.update_project_meta(project_id, business_line=business_line)

    def search_projects(self, keyword: str) -> list[ProjectInfo]:
        """关键字搜索项目（匹配项目编号/名称/描述）

        Args:
            keyword: 搜索关键字（不区分大小写）

        Returns:
            匹配的项目列表
        """
        keyword_lower = keyword.lower()
        try:
            all_projects = self.list_projects_cached()
        except RuntimeError:
            all_projects = self.list_projects()
        return [
            p for p in all_projects
            if keyword_lower in p.project_id.lower()
            or keyword_lower in p.name.lower()
            or keyword_lower in p.description.lower()
        ]

    # ── 项目编辑 ──────────────────────────────────────────

    def update_project_meta(self, project_id: str, **kwargs: str) -> ProjectInfo:
        """更新项目元数据（按来源写入对应标志文件）

        - plc_json 来源 → 写 .plc.json
        - 其他来源 → 写 .copier-answers.yml

        Args:
            project_id: 项目编号
            **kwargs: 可更新字段（如 phase/description/version/project_type 等）

        Returns:
            更新后的 ProjectInfo

        Raises:
            FileNotFoundError: 项目不存在
        """
        proj = self.get_project(project_id)
        if proj is None:
            raise FileNotFoundError(f"项目不存在: {project_id}")

        if proj.source == "plc_json":
            self._update_plc_json(proj.path, kwargs)
        else:
            self._update_copier_answers(proj.path, kwargs, proj)

        log.info("项目元数据已更新: %s -> %s", project_id, kwargs)
        updated = self.get_project(project_id)
        if updated is None:
            raise RuntimeError(f"更新后重新查询项目失败: {project_id}")

        # 同步到 DB 缓存
        if self._repo is not None:
            self._upsert_to_cache(updated)

        return updated

    def _update_copier_answers(
        self, project_path: str, kwargs: dict[str, str], proj: ProjectInfo
    ) -> None:
        """写入 .copier-answers.yml

        确保关键字段（project_id/project_name）不丢失，
        避免 PM_SESSION/dirname 来源项目更新后重新扫描时 project_id 变为目录名。
        """
        answers_path = os.path.join(project_path, self.COPIER_ANSWERS_FILE)
        answers: dict[str, Any] = {}
        if os.path.isfile(answers_path):
            with open(answers_path, encoding="utf-8") as f:
                answers = yaml.safe_load(f) or {}

        # 保证关键字段存在（防止重新扫描时识别失败）
        answers.setdefault("project_id", proj.project_id)
        answers.setdefault("project_name", proj.name)
        answers.setdefault("project_type", proj.project_type)
        answers.setdefault("equipment_type", proj.equipment_type)
        answers.setdefault("plc_vendor", proj.plc_vendor)
        answers.setdefault("plc_model", proj.plc_model)

        for key, value in kwargs.items():
            if value is not None:
                answers[key] = value

        original_mtime = get_mtime(answers_path)
        try:
            write_file(
                answers_path,
                yaml.safe_dump(answers, allow_unicode=True, sort_keys=False),
                expected_mtime=original_mtime,
            )
        except StaleFileError as exc:
            raise RuntimeError(f".copier-answers.yml 已被外部修改: {answers_path}") from exc

    def _update_plc_json(self, project_path: str, kwargs: dict[str, str]) -> None:
        """写入 .plc.json（保留原有字段，更新指定字段）"""
        plc_json_path = os.path.join(project_path, self.PLC_JSON_FILE)
        cfg: dict[str, Any] = {}
        if os.path.isfile(plc_json_path):
            with open(plc_json_path, encoding="utf-8") as f:
                cfg = json.load(f)

        for key, value in kwargs.items():
            if value is not None:
                cfg[key] = value

        original_mtime = get_mtime(plc_json_path)
        try:
            write_file(
                plc_json_path,
                json.dumps(cfg, ensure_ascii=False, indent=2),
                expected_mtime=original_mtime,
            )
        except StaleFileError as exc:
            raise RuntimeError(f".plc.json 已被外部修改: {plc_json_path}") from exc

    # ── 项目补全 ──────────────────────────────────────────

    def detect_stack(self, project_path: str) -> str:
        """目录的技术栈（TD-SW008-563）：有 .plc.json（根或子目录）是 plc，像 Python 仓库是 python，否则 unknown"""
        if self._scanner._find_plc_json_recursive(project_path):
            return "plc"
        if self._scanner.looks_like_python_repo(project_path):
            return "python"
        return "unknown"

    def retrofit_project_by_path(self, project_path: str, stack_hint: str | None = None) -> str:
        """为指定路径的项目补全 .copier-answers.yml 元数据文件

        从目录名提取 project_id，从 .plc.json/PM_SESSION 读取已有元数据。
        用于导入外部项目后补全标志文件。

        Args:
            project_path: 项目目录路径
            stack_hint: 认不出技术栈时用的技术栈（plc/python），None 表示只按目录内容识别

        Returns:
            创建的 .copier-answers.yml 路径

        Raises:
            FileNotFoundError: 项目目录不存在
            FileExistsError: .copier-answers.yml 已存在
        """
        if not os.path.isdir(project_path):
            raise FileNotFoundError(f"项目目录不存在: {project_path}")

        answers_path = os.path.join(project_path, self.COPIER_ANSWERS_FILE)
        if os.path.isfile(answers_path):
            raise FileExistsError(f".copier-answers.yml 已存在: {answers_path}")

        project_id = self._extract_id_from_dirname(project_path)
        project_name = os.path.basename(project_path)
        description = ""
        version = ""
        stack = "unknown"
        plc_extra: dict[str, str] = {}

        plc_info = self._read_plc_json(project_path)
        if plc_info is not None:
            # 根目录存在 .plc.json
            project_id = plc_info.project_id
            project_name = plc_info.name
            description = plc_info.description
            version = plc_info.version
            stack = "plc"
            for key in ("project_type", "equipment_type", "plc_vendor", "plc_model"):
                value = getattr(plc_info, key, "")
                if value:
                    plc_extra[key] = value
        else:
            # B1 Fix: 根目录无 .plc.json 时递归查找子目录
            # 适配 02_PLC程序/PLC_ST/.plc.json 嵌套结构（V0.2.1-P2-11 已有该能力）
            plc_json_nested = self._scanner._find_plc_json_recursive(project_path)
            if plc_json_nested:
                try:
                    with open(plc_json_nested, encoding="utf-8") as _f:
                        _cfg = json.load(_f)
                    stack = "plc"
                    project_name = _cfg.get("name", "") or project_name
                    description = _cfg.get("description", "")
                    version = _cfg.get("version", "") or version
                    for key in ("project_type", "equipment_type", "plc_vendor", "plc_model"):
                        val = _cfg.get(key, "")
                        if val:
                            plc_extra[key] = val
                except (OSError, json.JSONDecodeError):
                    pass

            if stack == "unknown":
                # 仍未识别为 PLC，尝试从 PM_SESSION 读取 project_id
                session_info = self._read_pm_session(project_path)
                if session_info is not None:
                    project_id = session_info.project_id
                # TD-SW008-563：Python 仓库以前一律记成 unknown，python check 随即拒绝。
                # stack_hint 是调用方（project import --stack）指定的技术栈，只在认不出来时用。
                if stack_hint in ("plc", "python"):
                    stack = stack_hint
                elif self._scanner.looks_like_python_repo(project_path):
                    stack = "python"

        template_name = get_template_name(stack)
        content: dict[str, str] = {
            "_commit": "HEAD",
            "_src_path": f"templates/{template_name}",
            "project_id": project_id,
            "project_name": project_name,
            "description": description or project_name,
            "version": version or "V1.0.0",
        }
        if stack != "unknown":
            content["stack"] = stack  # 扫描器先读这一项（TD-SW008-563）
        content.update(plc_extra)

        write_file(answers_path, yaml.safe_dump(content, allow_unicode=True, sort_keys=False))

        # C Fix (CHG-SCPT-2026-148): PLC 项目接管后自动追加 SHC-014 兼容文档索引
        # 让存量项目无需手动补条目即可通过 CHG completed 门禁
        if stack == "plc":
            doc_index = self._scan_doc_index_candidates(project_path)
            self._append_shc014_index_to_pm_session(project_path, doc_index)

        log.info("已补全 .copier-answers.yml: %s", answers_path)
        return answers_path

    @staticmethod
    def _scan_doc_index_candidates(
        project_path: str,
        max_depth: int = 5,
    ) -> dict[str, str]:
        """递归扫描项目目录，按文件名后缀识别 req/int/tec/dsn 文档

        适配 LSP-907 命名规范（*_REQ.md / *_INT.md / *_TEC.md / *_DSN.md）。
        仅返回实际存在的文档（路径相对于 project_path），不生成占位符。
        每类文档取找到的第一个，跳过隐藏目录和缓存目录。

        Args:
            project_path: 项目根目录
            max_depth: 最大递归深度（默认 5 层）

        Returns:
            {doc_type: relative_path_from_project_root}，如 {"req": "00_doc\\xxx_REQ.md"}
        """
        found: dict[str, str] = {}
        total = len(_SHC014_SCAN_PATTERNS)

        def _walk(dir_path: str, depth: int) -> None:
            if depth > max_depth or len(found) >= total:
                return
            try:
                entries = sorted(os.listdir(dir_path))
            except OSError:
                return
            for entry in entries:
                if entry.startswith(".") or entry.startswith("__"):
                    continue
                entry_path = os.path.join(dir_path, entry)
                if os.path.isfile(entry_path) and entry.upper().endswith(".MD"):
                    name_upper = entry.upper()
                    for doc_type, suffix in _SHC014_SCAN_PATTERNS:
                        if doc_type not in found and suffix in name_upper:
                            rel = os.path.relpath(entry_path, project_path)
                            found[doc_type] = rel
                            break
                elif os.path.isdir(entry_path):
                    _walk(entry_path, depth + 1)

        _walk(project_path, 0)
        return found

    def _append_shc014_index_to_pm_session(
        self,
        project_path: str,
        doc_index: dict[str, str],
    ) -> bool:
        """在 PM_SESSION §4 末尾追加 SHC-014 兼容的标准索引条目

        幂等设计：已存在的条目不重复追加，标记已注入时跳过。
        仅在找到 §4 章节时才写入；无 PM_SESSION 或无 §4 时静默跳过。

        Args:
            project_path: 项目根目录
            doc_index: _scan_doc_index_candidates 的返回值

        Returns:
            True 表示文件被修改，False 表示跳过（无需修改或无可追加条目）
        """
        if not doc_index:
            return False

        # 找 PM_SESSION_*.md（取第一个）
        pm_files = [
            os.path.join(project_path, f)
            for f in os.listdir(project_path)
            if f.startswith("PM_SESSION_") and f.endswith(".md")
        ]
        if not pm_files:
            log.debug("未找到 PM_SESSION_*.md，跳过 SHC-014 索引追加: %s", project_path)
            return False
        pm_path = pm_files[0]

        try:
            raw = open(pm_path, encoding="utf-8").read()
        except OSError as exc:
            log.warning("读取 PM_SESSION 失败，跳过 SHC-014 索引追加: %s", exc)
            return False

        # §4 章节必须存在
        m4 = _SHC014_SEC4_RE.search(raw)
        if not m4:
            log.debug("PM_SESSION 无 §4 章节，跳过 SHC-014 索引追加: %s", pm_path)
            return False

        # 幂等：标记已存在则跳过（防止重复 import）
        if _SHC014_MARKER in raw:
            log.debug("SHC-014 兼容索引已存在，跳过: %s", pm_path)
            return False

        # 找已有的标准关键词条目，避免重复
        existing = {m.group(1).lower() for m in _SHC014_ENTRY_RE.finditer(raw)}
        missing = {k: v for k, v in doc_index.items() if k not in existing}
        if not missing:
            log.debug("所有 SHC-014 条目已存在，跳过追加: %s", pm_path)
            return False

        # 定位插入点：§4 结束处（下一个 ## N 章节之前，或文件末尾）
        sec4_start = m4.start()
        rest_after_sec4 = raw[sec4_start + len(m4.group(0)):]
        nm = _SHC014_NEXT_SEC_RE.search(rest_after_sec4)
        insert_pos = (
            sec4_start + len(m4.group(0)) + nm.start()
            if nm
            else len(raw)
        )

        # 构建追加块
        lines = [f"\n{_SHC014_MARKER}\n"]
        for doc_type in ("req", "int", "tec", "dsn"):
            if doc_type in missing:
                lines.append(f"- {doc_type}: {missing[doc_type]}\n")
        lines.append("\n")

        new_raw = raw[:insert_pos] + "".join(lines) + raw[insert_pos:]
        write_file(pm_path, new_raw)
        log.info(
            "已在 PM_SESSION §4 追加 SHC-014 兼容索引 %d 条: %s",
            len(missing),
            pm_path,
        )
        return True

    def init_project_pm_framework(
        self,
        project_path: str,
        project_id: str,
        project_name: str,
        stack_type: str,
        author: str | None = None,
    ) -> None:
        """为指定路径的项目执行非侵入式 PM 基础文档与目录的初始化补全

        Args:
            project_path: 项目目录绝对路径
            project_id: 项目编号（例如 DJ-2099-901）
            project_name: 项目名称
            stack_type: 技术栈，'plc' 或 'python'
            author: 主设计人/申请人名称（如果为 None 则动态获取）
        """
        if author is None:
            candidates = [os.getenv("AUTO_PM_AUTHOR")]
            candidates.append(current_user_name(""))
            author = next((value.strip() for value in candidates if value and value.strip()), "unknown")

        if not os.path.isdir(project_path):
            raise FileNotFoundError(f"项目目录不存在: {project_path}")

        # 1. 补全 .copier-answers.yml
        answers_path = os.path.join(project_path, self.COPIER_ANSWERS_FILE)
        if not os.path.isfile(answers_path):
            try:
                self.retrofit_project_by_path(project_path)
            except Exception as e:
                log.warning("补全 .copier-answers.yml 失败: %s", e)

        # 2. 根据 stack_type 补齐基础 PM 目录
        # CHG-SCPT-2026-146: 5大过程组统一路径，PLC/Python 均使用 01_启动/
        today_str = datetime.now().strftime("%Y-%m-%d")
        if stack_type == "plc":
            pm_dir = os.path.join(project_path, *PROJECT_INIT_PATH)
            proj_doc_name = f"{project_id}_PROJ.md"
            proj_doc_template = (
                f"# Westwell PLC 项目立项需求说明书（{project_id}）\n\n"
                f"## 1. 项目基础信息\n"
                f"- **项目名称**：{project_name}\n"
                f"- **项目编号**：{project_id}\n"
                f"- **主设计人**：{author}\n"
                f"- **创建日期**：{today_str}\n\n"
                f"## 2. 需求定义\n"
                f"- 初始化项目框架与基础文档。\n"
            )
        else:
            pm_dir = os.path.join(project_path, *PROJECT_INIT_PATH)
            proj_doc_name = f"{project_id}_PM.md"
            proj_doc_template = (
                f"# Westwell Python 项目立项表（{project_id}）\n\n"
                f"## 1. 项目基础信息\n"
                f"- **项目名称**：{project_name}\n"
                f"- **项目编号**：{project_id}\n"
                f"- **主设计人**：{author}\n"
                f"- **创建日期**：{today_str}\n\n"
                f"## 2. 项目背景与目标\n"
                f"- 初始化项目框架与基础文档。\n"
            )

        os.makedirs(pm_dir, exist_ok=True)

        # 3. 创建立项表草稿 (如果不存在)
        proj_doc_path = os.path.join(pm_dir, proj_doc_name)
        if not os.path.isfile(proj_doc_path):
            write_file(proj_doc_path, proj_doc_template)
            log.info("已初始化立项表: %s", proj_doc_path)

        # 4. 创建 PM_SESSION 骨架 (如果不存在)
        session_path = os.path.join(project_path, f"PM_SESSION_{project_id}.md")
        if not os.path.isfile(session_path):
            session_template = (
                f"# PM_SESSION_{project_id}\n\n"
                f"> 项目管理会话\n\n"
                f"## 0. Meta\n"
                f"| 字段 | 内容 |\n"
                f"| --- | --- |\n"
                f"| 项目编号 | {project_id} |\n"
                f"| 项目名称 | {project_name} |\n"
                f"| 技术栈 | {stack_type} |\n"
                f"| 版本 | V1.0.0 |\n\n"
                f"## 1. Positioning（项目定位）\n"
                f"- **一句话描述**：{project_name} 基础文档初始化。\n\n"
                f"## 2. Milestone/Version（里程碑/版本）\n"
                f"- [ ] V1.0.0 初始化版本归档\n\n"
                f"## 3. Backlog/UserStories（待办/用户故事）\n"
                f"- 无\n\n"
                f"## 4. Current Iteration（当前迭代）\n"
                f"- 无\n\n"
                f"## 5. Execution Records（执行记录）\n"
                f"- 无\n\n"
                f"## 6. Change Records（变更历史）\n"
                f"| 序号 | 变更单号 | 状态 | 描述 |\n"
                f"| --- | --- | --- | --- |\n\n"
                f"## 7. Risk & Decision Log（风险与决策日志）\n"
                f"| 日期 | 类型 | 描述 | 决策 |\n"
                f"| --- | --- | --- | --- |\n\n"
                f"## 8. Handoff Notes（交接记录）\n"
                f"- current_state: {project_name} 项目于 {today_str} 完成了项目管理框架与变更自愈系统的初始化。\n\n"
                f"## 9. Spec Snapshot（规范快照）\n"
                f"| 序号 | 规范项 | 版本 | 状态 |\n"
                f"| --- | --- | --- | --- |\n"
            )
            write_file(session_path, session_template)
            log.info("已初始化 PM_SESSION: %s", session_path)

    # ── DB 缓存同步 ──────────────────────────────────────

    @studio_action(_project_service_root, StudioStateError)
    def sync_to_cache(self, force_full: bool = False) -> dict[str, Any]:
        """同步文件系统项目到 DB 缓存

        Args:
            force_full: True 强制全量扫描

        Returns:
            扫描结果 dict

        Raises:
            RuntimeError: 未注入 DatabaseManager
        """
        if self.db is None:
            raise RuntimeError("未注入 DatabaseManager，无法同步缓存")

        # 延迟导入避免循环依赖
        from auto_pm.domain.change.change_service import ChangeService
        from auto_pm.infrastructure.db.sync import SyncService

        change_service = ChangeService(workspace_root=self.workspace_root, db=self.db)
        sync = SyncService(self.db, self, change_service=change_service)
        return sync.sync(force_full=force_full)

    def get_last_sync_time(self) -> str:
        """获取上次同步时间（M3-Iter5：UI 层不再直接访问 Repository）

        Returns:
            格式化的同步时间 YYYY-MM-DD HH:MM，无记录或未注入 DB 时返回 '—'
        """
        if self.db is None:
            return "—"
        try:
            from auto_pm.infrastructure.db.repository import ScanLogRepository

            repo = ScanLogRepository(self.db)
            latest = repo.get_latest()
            if latest is None:
                return "—"
            timestamp = cast(str, latest.get("timestamp", ""))
            if not timestamp:
                return "—"
            # 截取 YYYY-MM-DD HH:MM 部分
            return timestamp[:16].replace("T", " ")
        except Exception as e:
            log.warning("获取上次同步时间失败: %s", e)
            return "—"

    def is_cache_available(self) -> bool:
        """DB 缓存是否可用（M3-Iter5：UI 层通过此方法判断而非直接访问 db 属性）"""
        return self.db is not None

    def clear_cache(self) -> dict[str, Any]:
        """清除 DB 缓存文件并重新初始化 schema

        删除 db 主文件及 -wal/-shm 侧车文件，然后重新 init_schema()。
        调用后 self._repo / self._repo_change 会基于新 db 重建。

        Windows 上 WAL 模式可能短暂持有 -wal/-shm 文件锁，
        因此先释放 Repository 引用并强制 GC 回收 sqlite3 连接，
        再重试删除；若仍失败则降级为 drop_all + init_schema。

        Returns:
            {"success": bool, "message": str}

        Raises:
            RuntimeError: 未注入 DatabaseManager
        """
        if self.db is None:
            raise RuntimeError("未注入 DatabaseManager，无法清除缓存")

        import gc
        import os
        import time

        db_path = self.get_db_path()

        # 1. 释放 Repository 引用，强制 GC 回收 sqlite3 连接（释放文件锁）
        self._repo = None
        self._repo_change = None
        gc.collect()

        # 2. 尝试删除 db 主文件及 -wal/-shm 侧车文件（重试 3 次）
        file_deleted = False
        for attempt in range(3):
            try:
                for suffix in ("", "-wal", "-shm"):
                    file_path = db_path + suffix
                    if os.path.isfile(file_path):
                        os.remove(file_path)
                file_deleted = True
                break
            except PermissionError:
                # Windows 上文件被锁，等待后重试
                gc.collect()
                time.sleep(0.1 * (attempt + 1))

        # 3. 重新初始化 schema
        if hasattr(self.db, "init_schema"):
            self.db.init_schema()

        # 4. 重建 Repository
        self._repo = ProjectRepository(self.db)
        self._repo_change = ChangeRequestRepository(self.db)

        if file_deleted:
            msg = "缓存已清除并重新初始化"
        else:
            # 删除失败时已通过 init_schema() 重建（幂等，会保留旧数据）
            # 此处降级用 drop_all 清空数据
            if hasattr(self.db, "drop_all"):
                self.db.drop_all()
                if hasattr(self.db, "init_schema"):
                    self.db.init_schema()
            msg = "缓存已清空（DB 文件被锁，已通过 drop_all 清理数据）"

        log.info("DB 缓存已清除: %s (%s)", db_path, msg)
        return {"success": True, "message": msg}


    def _upsert_to_cache(self, proj: ProjectInfo) -> None:
        """将单个项目 UPSERT 到 DB 缓存"""
        if self._repo is None:
            return
        mtime = self._get_project_mtime(proj.path)
        # 优先使用 proj.business_line，为空时从 project_id 提取
        business_line = proj.business_line or extract_business_line(proj.project_id)
        extra = dict(proj.extra)
        for key, value in (
            ("project_type", proj.project_type),
            ("equipment_type", proj.equipment_type),
            ("plc_vendor", proj.plc_vendor),
            ("plc_model", proj.plc_model),
        ):
            if value:
                extra[key] = value
        record = ProjectRecord(
            project_id=proj.project_id,
            name=proj.name,
            path=proj.path,
            stack=proj.stack,
            version=proj.version,
            description=proj.description,
            source=proj.source,
            phase=proj.phase,
            business_line=business_line,
            project_type=proj.project_type,
            equipment_type=proj.equipment_type,
            plc_vendor=proj.plc_vendor,
            plc_model=proj.plc_model,
            extra=extra,
            file_mtime=mtime,
            last_scanned=datetime.now().isoformat(),
        )
        self._repo.upsert(record)

    @staticmethod
    def _record_to_info(record: ProjectRecord) -> ProjectInfo:
        """将 DB 记录转换为 ProjectInfo"""
        return ProjectInfo(
            project_id=record.project_id,
            name=record.name,
            path=record.path,
            stack=record.stack,
            version=record.version,
            description=record.description,
            source=record.source,
            phase=record.phase,
            business_line=record.business_line,
            project_type=record.project_type or str(record.extra.get("project_type", "")),
            equipment_type=record.equipment_type or str(record.extra.get("equipment_type", "")),
            plc_vendor=record.plc_vendor or str(record.extra.get("plc_vendor", "")),
            plc_model=record.plc_model or str(record.extra.get("plc_model", "")),
            extra=record.extra,
            file_mtime=record.file_mtime,
        )

    # ── 向后兼容的委托方法（M3-Iter1 保留签名，内部委托给 scanner） ──

    def _try_identify_project(self, project_path: str) -> ProjectInfo | None:
        """[已委托] 尝试识别目录是否为项目（向后兼容包装）"""
        return self._scanner.try_identify_project(project_path)

    def _read_copier_answers(self, project_path: str) -> ProjectInfo | None:
        """[已委托] 从 .copier-answers.yml 读取项目元数据（向后兼容包装）"""
        return self._scanner.read_copier_answers(project_path)

    def _read_plc_json(self, project_path: str) -> ProjectInfo | None:
        """[已委托] 从 .plc.json 读取项目元数据（向后兼容包装）"""
        return self._scanner.read_plc_json(project_path)

    def _read_pm_session(self, project_path: str) -> ProjectInfo | None:
        """[已委托] 从 PM_SESSION_*.md 文件名提取项目编号（向后兼容包装）"""
        return self._scanner.read_pm_session(project_path)

    @staticmethod
    def _extract_id_from_dirname(project_path: str) -> str:
        """[已委托] 从目录名提取项目编号（向后兼容包装）"""
        return ProjectScanner.extract_id_from_dirname(project_path)

    @staticmethod
    def _infer_stack(src_path: str) -> str:
        """[已委托] 根据模板源路径推断技术栈（向后兼容包装）"""
        return ProjectScanner.infer_stack(src_path)

    @staticmethod
    def _get_project_mtime(project_path: str) -> float:
        """[已委托] 获取项目标志文件的 mtime（向后兼容包装）"""
        return ProjectScanner.get_project_mtime(project_path)

    def is_git_hooks_installed(self, project_path: str, *, include_earlier_portable: bool = False) -> bool:
        """Check for the unmodified professional pre-commit hook."""
        try:
            path = project_hooks_directory(Path(project_path)) / "pre-commit"
            script = _scoped_project_hook_script(self.workspace_root)
            current = hook_contents(path)
            owned = current in (_project_hook_script(), script)
            if include_earlier_portable and not owned:
                launcher = shlex.join(hook_launcher_argv()).encode("utf-8")
                owned = earlier_portable_hook(current, script, launcher)
            return owned and os.access(path, os.X_OK)
        except (HookInstallError, OSError):
            return False

    def install_git_hooks(self, project_path: str) -> dict[str, Any]:
        """Install the existing offline quality checks while preserving a project's custom hooks."""
        from auto_pm.application.core.studio_state_service import hook_configuration_operation

        try:
            with hook_configuration_operation(self.workspace_root, project_path):
                return self._install_professional_hook(project_path)
        except StudioStateError as error:
            return {"success": False, "message": str(error)}

    def _install_professional_hook(self, project_path: str) -> dict[str, Any]:
        """Caller holds the normal studio lock or the scoped owner transition."""
        try:
            directory = project_hooks_directory(Path(project_path))
            install_owned_hooks(
                directory, {"pre-commit": _scoped_project_hook_script(self.workspace_root)},
                previous={"pre-commit": hashlib.sha256(_project_hook_script()).hexdigest()},
                launcher=shlex.join(hook_launcher_argv()).encode("utf-8"),
            )
        except (HookInstallError, OSError) as error:
            return {"success": False, "message": f"安装钩子失败：{error}"}
        return {"success": True, "message": "Git 提交门禁钩子安装成功"}

    def uninstall_git_hooks(self, project_path: str) -> dict[str, Any]:
        """Only remove the exact script installed by this professional project action."""
        from auto_pm.application.core.studio_state_service import hook_configuration_operation

        try:
            with hook_configuration_operation(self.workspace_root, project_path):
                return self._uninstall_professional_hook(project_path)
        except StudioStateError as error:
            return {"success": False, "message": str(error)}

    def _uninstall_professional_hook(self, project_path: str) -> dict[str, Any]:
        """Caller holds the normal studio lock or the scoped owner transition."""
        if not os.path.lexists(Path(project_path) / ".git"):
            return {"success": True, "message": "该项目无独立的 Git 钩子可卸载"}
        try:
            path = project_hooks_directory(Path(project_path)) / "pre-commit"
            current = hook_contents(path)
            if current is None:
                return {"success": True, "message": "钩子不存在，无需卸载"}
            script = _scoped_project_hook_script(self.workspace_root)
            if current not in (_project_hook_script(), script) and not earlier_portable_hook(
                current, script, shlex.join(hook_launcher_argv()).encode("utf-8")
            ):
                return {"success": False, "message": f"已保留现有的自定义 pre-commit 钩子：{path}"}
            path.unlink()
        except (HookInstallError, OSError) as error:
            return {"success": False, "message": f"卸载钩子失败：{error}"}
        return {"success": True, "message": "Git 提交门禁钩子已卸载"}


def _scoped_project_hook_script(workspace_root: str) -> bytes:
    # This optional project hook owns the formatter/restaging process.
    # The separately installed workspace and team governance hooks keep their rules.
    root = Path(workspace_root).resolve().as_posix()
    command = shlex.join([*hook_launcher_argv(), "-w", root, "--control-root", root,
                          "git-hook", "professional-mode"])
    prefix = f'''MODE=$({command} "$PROJECT_ROOT") || exit 1
case "$MODE" in
    PAUSED) echo "[auto-pm] 工作室暂停，个人工程自动检查与暂存已停止。" >&2; exit 0 ;;
    RUN) ;;
    *) echo "[auto-pm] 无法核实工作室状态。" >&2; exit 1 ;;
esac
'''
    return _project_hook_script().replace(b'VENV_DIR=""', prefix.encode() + b'VENV_DIR=""', 1)


def _project_hook_script() -> bytes:
    return """#!/bin/sh
# auto-pm pre-commit hook (automatically installed)
PROJECT_ROOT=$(git rev-parse --show-toplevel)
VENV_DIR=""
CUR_DIR="$PROJECT_ROOT"
while [ "$CUR_DIR" != "/" ] && [ -n "$CUR_DIR" ]; do
    if [ -d "$CUR_DIR/.venv" ]; then
        VENV_DIR="$CUR_DIR/.venv"
        break
    fi
    if [ "$CUR_DIR" = "C:" ] || [ "$CUR_DIR" = "c:" ] || [ "$CUR_DIR" = "D:" ] || [ "$CUR_DIR" = "d:" ]; then
        break
    fi
    PARENT_DIR=$(dirname "$CUR_DIR")
    if [ "$PARENT_DIR" = "$CUR_DIR" ]; then
        break
    fi
    CUR_DIR="$PARENT_DIR"
done

if [ -z "$VENV_DIR" ]; then
    echo "⚠️ [auto-pm pre-commit] 警告: 未找到虚拟环境 .venv，跳过门禁检查！"
    exit 0
fi

if [ -f "$VENV_DIR/Scripts/python" ]; then
    PYTHON_EXE="$VENV_DIR/Scripts/python"
    RUFF_EXE="$VENV_DIR/Scripts/ruff"
    MYPY_EXE="$VENV_DIR/Scripts/mypy"
    PYTEST_EXE="$VENV_DIR/Scripts/pytest"
elif [ -f "$VENV_DIR/Scripts/python.exe" ]; then
    PYTHON_EXE="$VENV_DIR/Scripts/python.exe"
    RUFF_EXE="$VENV_DIR/Scripts/ruff.exe"
    MYPY_EXE="$VENV_DIR/Scripts/mypy.exe"
    PYTEST_EXE="$VENV_DIR/Scripts/pytest.exe"
else
    PYTHON_EXE="$VENV_DIR/bin/python"
    RUFF_EXE="$VENV_DIR/bin/ruff"
    MYPY_EXE="$VENV_DIR/bin/mypy"
    PYTEST_EXE="$VENV_DIR/bin/pytest"
fi

echo "🔍 [auto-pm pre-commit] 正在执行本地增量门禁与自愈检查..."
# Names travel NUL-separated through a file: a Chinese or spaced path is neither quoted/escaped by Git nor split by the shell.
# (The earlier version escaped the dot twice, so the pattern asked for a literal backslash and matched no file at all.)
STAGED_LIST=$(mktemp)
trap 'rm -f "$STAGED_LIST"' EXIT
git -c core.quotePath=false diff --cached --name-only --diff-filter=ACM -z | grep -z '\\.py$' > "$STAGED_LIST"

if [ ! -s "$STAGED_LIST" ]; then
    echo "✅ [auto-pm pre-commit] 没有检测到 staged Python 文件，跳过检查。"
    exit 0
fi

if [ -f "$RUFF_EXE" ]; then
    echo "⚡ [auto-pm pre-commit] 运行 ruff check --fix 自愈..."
    xargs -0 "$RUFF_EXE" check --fix < "$STAGED_LIST"
    RUFF_EXIT=$?
    xargs -0 git add -- < "$STAGED_LIST"

    echo "⚡ [auto-pm pre-commit] 运行 ruff format..."
    xargs -0 "$RUFF_EXE" format < "$STAGED_LIST"
    xargs -0 git add -- < "$STAGED_LIST"

    if [ $RUFF_EXIT -ne 0 ]; then
        echo "❌ [auto-pm pre-commit] 错误: Ruff 静态检查未通过，请手动修复上述报错！"
        exit 1
    fi
else
    echo "⚠️ [auto-pm pre-commit] 警告: 未在虚拟环境中找到 ruff，跳过代码质量检查！"
fi

if [ -f "$MYPY_EXE" ]; then
    echo "⚡ [auto-pm pre-commit] 运行 mypy 类型检查..."
    xargs -0 "$MYPY_EXE" --ignore-missing-imports < "$STAGED_LIST"
    if [ $? -ne 0 ]; then
        echo "❌ [auto-pm pre-commit] 错误: Mypy 类型校验失败，拒绝提交！"
        exit 1
    fi
else
    echo "⚠️ [auto-pm pre-commit] 警告: 未在虚拟环境中找到 mypy，跳过类型校验！"
fi

if [ -f "$PYTEST_EXE" ]; then
    echo "⚡ [auto-pm pre-commit] 运行 pytest 全量测试..."
    "$PYTEST_EXE" --no-cov -q
    if [ $? -ne 0 ]; then
        echo "❌ [auto-pm pre-commit] 错误: pytest 单元测试失败，拒绝提交！"
        exit 1
    fi
else
    echo "⚠️ [auto-pm pre-commit] 警告: 未在虚拟环境中找到 pytest，跳过单元测试回归！"
fi

echo "✅ [auto-pm pre-commit] 门禁与自愈检查全部通过，允许提交！"
exit 0
""".encode()
