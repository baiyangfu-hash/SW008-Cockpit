"""auto_pm.infrastructure.git_hook_enforcer - Git 物理提交门禁护航器

用于在 Git 底层（.git/hooks/pre-commit 与 .git/hooks/commit-msg）执行刚性拦截，
彻底杜绝 AI 或开发者“未经提单直接改代码”与“台账未闭环直接 commit”的行为。
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from auto_pm.change.parser import ChgParser
from auto_pm.contracts.protected_files import PROTECTED_APPROVER_REGISTRY_PATHS
from auto_pm.domain.secret_patterns import SecretFinding, scan_unified_diff
from auto_pm.infrastructure import change_status_guard
from auto_pm.infrastructure.control_root_guard import (
    ControlRootGuardError,
    clean_git_environment,
    require_governed_worktree,
)
from auto_pm.infrastructure.git_timeout import (
    run_git_bounded,
    run_git_bounded_strict_text,
    run_git_bounded_text,
)
from auto_pm.infrastructure.git_worktree_path import (
    is_compact_run_station,
    verified_compact_run_slug,
)
from auto_pm.infrastructure.personal_workspace import runtime_data_root

log = logging.getLogger(__name__)

PRODUCTION_EXTENSIONS = (".py", ".scl", ".st", ".qml")
# 豁免只按路径段判定（TD-194）：子串匹配会把 latest_state.py、contest_logic.scl、mydocs/x.py 误当成测试或文档
EXCLUDED_DIR_NAMES = frozenset({"tests", "docs", "scratch", ".auto-pm"})
# 规范库目录名带中文后缀（00_Obsidian_Base全局规范文件仓库），所以按前缀
EXCLUDED_DIR_PREFIXES = ("00_Obsidian_Base",)
EXCLUDED_FILE_PREFIXES = ("test_", "PM_SESSION_")
_CHG_ID_PATTERN = re.compile(r"CHG-[A-Z0-9]+-\d{4}-\d+")
# 提交说明里的单号不分大小写（D-01：小写 chg- 曾被当成“没绑单号”）；取出后统一转大写再比对。
_CHG_ID_IN_MESSAGE = re.compile(r"CHG-[A-Z0-9]+-\d{4}-\d+", re.IGNORECASE)
_PROJECT_ID_ROW_PATTERN = re.compile(
    r"^\|\s*(?:\*\*)?项目编号(?:\*\*)?\s*\|\s*([^|]+?)\s*\|",
    re.MULTILINE,
)
_VALID_CHANGE_STATUSES = change_status_guard.APPROVED_OR_LATER
_CLOSED_CHANGE_STATUSES = frozenset({"completed", "closed"})
_STATION_ALIAS_RE = re.compile(r"^([a-z][a-z0-9]*)-([0-9a-f]{6})$")
_NON_AGENT_STATION_PREFIXES = ("deploy-", "run-plan-", "gate-")
_STATION_OPS_LOG = Path("logs") / "station-ops.jsonl"
_HYGIENE_TEXT_SUFFIXES = (".md", ".json", ".jsonl")
RELEASE_TREE_PREFIX = "00_Infrastructure/auto_pm/releases/"
# FLOW-001“要你点头”那一类的规则文件：不按后缀豁免。
# 规则文件清单与 reviews/tools/rules_approval_check.py 的 RULE_PATTERNS 同一份，
# 由 tests/infrastructure/test_git_hook_enforcer.py 的漂移测试钉住，避免两处各写一套。
RULE_FILE_PATTERNS = (
    "AGENTS.md",
    "CLAUDE.md",
    ".trae/*",
    ".cursor/rules/*",
    ".agent/rules/*",
    ".claude/*",
    ".agents/skills.json",
    *PROTECTED_APPROVER_REGISTRY_PATHS,
    "00_Obsidian_Base*",
    "roles/*",
    ".github/*",
    "reviews/tools/*",
)
PROTECTED_PROD_PATTERNS = (
    *RULE_FILE_PATTERNS,
    f"{RELEASE_TREE_PREFIX}*",
    "0100_PLC自动化/*",
    "*/templates/plc-*",
    "*/scripts/pm_merge.py",
    "*/auto_pm/infrastructure/git_hook_enforcer.py",
    "*/auto_pm/infrastructure/change_status_guard.py",
    "*/auto_pm/domain/change/change_service.py",
    "*/auto_pm/domain/change/status_journal.py",
    "*/auto_pm/domain/change/guard_checker.py",
    "*/auto_pm/ui/cli/change.py",
)
# FLOW-001“直接做”那一类：提交说明里单独一行卡号即可放行，与 pm_merge.py 认的是同一行。
CARD_LINE = re.compile(r"^领卡占位:\s*(\S+)\s*$", re.MULTILINE)
CONTROL_ROOT_FILE_BINDINGS = {"main.py": "SW-2026-008"}
# 控制根下不属于任何注册项目目录、但随 SW-2026-008 发版的目录树：发布树（发版同步指针时会暂存其中的 .py）。
# 归到 SW-2026-008 而不是豁免：这些文件仍要跟着 SW-2026-008 的变更单走，钩子的判定没有放松。
# reviews/ 是裁判与审计脚本（reviews/tools/*.py）和审计报告，同属 SW-2026-008 的治理面，改它们也要跟变更单走（反重力审计 BUG-003，用户授权协调者裁决）。
# launcher/ 是稳定入口及其环境自检，随 SW-2026-008 发布，不是可豁免的基础设施。
CONTROL_ROOT_PREFIX_BINDINGS = {
    RELEASE_TREE_PREFIX: "SW-2026-008",
    "00_Infrastructure/auto_pm/launcher/": "SW-2026-008",
    "reviews/": "SW-2026-008",
}


class StagedSnapshotError(RuntimeError):
    """暂存区快照不完整、漂移或无法安全解析。"""


@dataclass(frozen=True)
class StagedIndexEntry:
    """一个冻结的暂存文件路径及其 index blob 标识。"""

    path: str
    object_id: str
    # A 新增 / C 复制 / M 修改 / T 类型变更 / D 删除；删除时 object_id 是被删掉的旧 blob（TD-046）
    status: str = "M"
    # 暂存侧文件模式（100644/100755/120000…）；删除时是被删掉的旧模式。空串＝调用方没给（旧测试构造）
    mode: str = ""

    @property
    def deleted(self) -> bool:
        return self.status == "D"


@dataclass(frozen=True)
class StagedSnapshot:
    """一次 ``git diff --cached --raw`` 读取产生的不可变暂存快照（含删除；重命名拆成“旧路径删除 + 新路径新增”）。"""

    entries: tuple[StagedIndexEntry, ...]

    @property
    def paths(self) -> tuple[str, ...]:
        return tuple(entry.path for entry in self.entries)


@dataclass(frozen=True)
class ProjectBinding:
    """注册项目与其工作区相对根目录的受控映射。"""

    project_id: str
    relative_root: str
    excluded_roots: tuple[str, ...] = ()
    legacy_control: bool = False


def _normalise_git_path(path: str) -> str:
    """验证并规范化 Git 相对路径，拒绝路径遍历。"""
    normalised = path.replace("\\", "/")
    parts = tuple(part for part in normalised.split("/") if part)
    if not parts or normalised.startswith("/") or any(part in (".", "..") for part in parts):
        raise StagedSnapshotError(f"暂存区路径非法: {path!r}")
    return "/".join(parts)


def _parse_raw_index_entries(raw_output: str) -> tuple[StagedIndexEntry, ...]:
    """解析 ``git diff --cached --raw -z --no-renames`` 的清单：新增、复制、修改、类型变更和删除。

    ``--no-renames`` 把重命名拆成旧路径的删除和新路径的新增，所以两端都在快照里。
    """
    fields = raw_output.split("\0")
    if fields and fields[-1] == "":
        fields.pop()
    if len(fields) % 2 != 0:
        raise StagedSnapshotError("暂存区 raw 快照格式不完整")

    entries: list[StagedIndexEntry] = []
    for header, path in zip(fields[0::2], fields[1::2], strict=True):
        header_parts = header.split()
        if len(header_parts) != 5 or not header_parts[0].startswith(":"):
            raise StagedSnapshotError(f"暂存区 raw 快照头格式非法: {header!r}")
        status = header_parts[-1]
        # 删除时暂存侧的 blob 全是 0，记录被删掉的旧 blob，让“删了什么”也进入快照比较
        object_id = header_parts[2] if status == "D" else header_parts[3]
        if status not in {"A", "C", "M", "T", "D"} or not object_id.strip("0"):
            raise StagedSnapshotError(f"暂存区 raw 快照包含不支持的状态: {status!r}")
        # 删除时新模式是 000000，记旧模式；其余记暂存侧新模式（只改权限位也会被看见）
        mode = header_parts[0].lstrip(":") if status == "D" else header_parts[1]
        entries.append(StagedIndexEntry(_normalise_git_path(path), object_id, status, mode))
    return tuple(entries)


def _resolve_git_common_dir(repo_path: Path) -> Path:
    """解析 Git 仓库的 common-dir 绝对路径。"""
    try:
        res = run_git_bounded_strict_text(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            default_timeout=120.0,
            error_cls=StagedSnapshotError,
            where=repo_path,
            cwd=str(repo_path),
            capture_output=True,
        )
        if res.returncode == 0 and res.stdout.strip():
            return Path(res.stdout.strip()).resolve()
        res2 = run_git_bounded_strict_text(
            ["git", "rev-parse", "--git-common-dir"],
            default_timeout=120.0,
            error_cls=StagedSnapshotError,
            where=repo_path,
            cwd=str(repo_path),
            capture_output=True,
            check=True,
        )
        raw = res2.stdout.strip()
        p = Path(raw)
        if not p.is_absolute():
            p = (repo_path / p).resolve()
        return p.resolve()
    except Exception as exc:
        raise StagedSnapshotError(f"无法解析 Git common-dir ({repo_path}): {exc}") from exc


def validate_repository_roots(
    candidate_root: Path, control_root: Path | None
) -> tuple[Path, Path]:
    """验证 candidate_root 与 control_root 的有效性及同仓身份。

    合同（实施卡 §5.2）：
    1. 两个根都可解析为真实存在的绝对路径目录；
    2. candidate_root 是 Git 工作树；
    3. control_root 是该仓库的 primary control root (.git 必须是目录)；
    4. 二者解析出的 git common-dir 完全一致；
    5. 不接受外部路径、独立 .git 或伪造 control-root。
    """
    try:
        cand = candidate_root.resolve()
        if not cand.is_dir():
            raise StagedSnapshotError(f"候选根目录不存在或不是目录: {candidate_root}")

        if control_root is None:
            ctrl = cand
        else:
            ctrl = control_root.resolve()
            if not ctrl.is_dir():
                raise StagedSnapshotError(f"控制根目录不存在或不是目录: {control_root}")

        res_cand = run_git_bounded_strict_text(
            ["git", "rev-parse", "--show-toplevel"],
            default_timeout=120.0,
            error_cls=StagedSnapshotError,
            where=cand,
            cwd=str(cand),
            capture_output=True,
        )
        if res_cand.returncode != 0 or not res_cand.stdout.strip():
            raise StagedSnapshotError(f"候选根目录不是 Git 工作树: {cand}")
        if Path(res_cand.stdout.strip()).resolve() != cand:
            raise StagedSnapshotError(f"候选根目录不是该工作树的顶级根目录: {cand}")

        ctrl_git = ctrl / ".git"
        if not ctrl_git.is_dir():
            raise StagedSnapshotError(f"控制根不是有效主仓库根目录 (.git 不是目录): {ctrl}")

        res_ctrl = run_git_bounded_strict_text(
            ["git", "rev-parse", "--show-toplevel"],
            default_timeout=120.0,
            error_cls=StagedSnapshotError,
            where=ctrl,
            cwd=str(ctrl),
            capture_output=True,
        )
        if res_ctrl.returncode != 0 or Path(res_ctrl.stdout.strip()).resolve() != ctrl:
            raise StagedSnapshotError(f"控制根目录不是主仓库的顶级根目录: {ctrl}")

        cand_common = _resolve_git_common_dir(cand)
        ctrl_common = _resolve_git_common_dir(ctrl)
        if cand_common != ctrl_common:
            raise StagedSnapshotError(
                f"候选工作树与控制根不属于同一 Git 仓库: {cand_common} != {ctrl_common}"
            )
        if ctrl_common != ctrl_git.resolve():
            raise StagedSnapshotError(
                f"控制根 common-dir 与其 .git 目录不一致: {ctrl_common} != {ctrl_git.resolve()}"
            )

        return cand, ctrl
    except StagedSnapshotError:
        raise
    except Exception as exc:
        raise StagedSnapshotError(f"同仓身份校验异常: {exc}") from exc


def _resolve_governance_roots(
    workspace_root: Path, control_root: Path | None
) -> tuple[Path, Path]:
    """统一解析候选工作树与治理控制根，未提供时对 linked worktree fail-closed。"""
    if control_root is not None:
        return validate_repository_roots(workspace_root, control_root)
    # control_root 为 None 时的兼容逻辑：
    # 若 workspace_root 是 linked worktree（.git 为文件），禁止单根调用，必须 fail-closed
    cand = workspace_root.resolve()
    if (cand / ".git").is_file():
        raise StagedSnapshotError(
            f"linked worktree 提交必须显式提供控制根: {workspace_root}"
        )
    return cand, cand


def get_staged_snapshot(workspace_root: Path) -> StagedSnapshot:
    """冻结当前 index 相对 HEAD 的全部改动（含删除）及 blob 标识，不读取工作区文件内容。"""
    try:
        result = run_git_bounded_strict_text(
            [
                "git",
                "diff",
                "--cached",
                "--raw",
                "-z",
                "--no-abbrev",
                "--no-renames",
            ],
            default_timeout=120.0,
            error_cls=StagedSnapshotError,
            where=workspace_root,
            cwd=str(workspace_root),
            capture_output=True,
            check=True,
        )
        snapshot = StagedSnapshot(_parse_raw_index_entries(result.stdout))
        _require_snapshot_matches_index(workspace_root, snapshot)
        return snapshot
    except Exception as exc:
        log.error("获取暂存区快照失败: %s", exc)
        raise StagedSnapshotError(f"获取暂存区快照失败: {exc}") from exc


def _git_z_lines(workspace_root: Path, args: list[str]) -> list[str]:
    """运行只读 git 命令并按 NUL 切分输出；命令失败即抛错（fail-closed）。"""
    result = run_git_bounded_strict_text(
        ["git", *args],
        default_timeout=120.0,
        error_cls=StagedSnapshotError,
        where=workspace_root,
        cwd=str(workspace_root),
        capture_output=True,
        check=True,
    )
    return [item for item in result.stdout.split("\0") if item]


def _tree_map(lines: list[str], *, staged_index: bool) -> dict[str, tuple[str, str]]:
    """把 ``ls-files --stage`` 或 ``ls-tree -r`` 的行解析成 {路径: (模式, blob)}。"""
    mapping: dict[str, tuple[str, str]] = {}
    for line in lines:
        meta, sep, path = line.partition("\t")
        parts = meta.split()
        if not sep or len(parts) != 3:
            raise StagedSnapshotError(f"git 树清单行格式非法: {line!r}")
        if staged_index:
            mode, object_id, stage = parts
            if stage != "0":
                raise StagedSnapshotError(f"暂存区存在未合并条目（stage {stage}）: {path}")
        else:
            mode, _kind, object_id = parts
        mapping[_normalise_git_path(path)] = (mode, object_id)
    return mapping


def independent_staged_changes(workspace_root: Path) -> dict[str, tuple[str, str, bool]]:
    """不经过 ``diff --cached`` 的第二条路：index 清单对 HEAD 树，逐路径比较。

    返回 {路径: (模式, blob, 是否删除)}；删除取 HEAD 里的旧模式和旧 blob。
    首次提交（还没有 HEAD）时 HEAD 树视为空。
    """
    index_map = _tree_map(_git_z_lines(workspace_root, ["ls-files", "--stage", "-z"]), staged_index=True)
    # ``git add -N`` 登记的路径在 index 里是空 blob 占位，commit 不会带上它，``diff --cached`` 也不列；
    # 它在 ``diff-files`` 里恒为 A（工作区有、index 无内容）。真正暂存的空文件在 diff-files 里不是 A。
    for entry in _git_z_lines(workspace_root, ["diff-files", "--raw", "-z", "--no-abbrev", "--diff-filter=A"])[1::2]:
        index_map.pop(_normalise_git_path(entry), None)
    has_head = (
        run_git_bounded_text(
            ["git", "rev-parse", "--verify", "--quiet", "HEAD"],
            default_timeout=120.0,
            error_cls=StagedSnapshotError,
            where=workspace_root,
            cwd=str(workspace_root),
            capture_output=True,
        ).returncode
        == 0
    )
    head_map = (
        _tree_map(_git_z_lines(workspace_root, ["ls-tree", "-r", "-z", "HEAD"]), staged_index=False)
        if has_head
        else {}
    )
    changes: dict[str, tuple[str, str, bool]] = {}
    for path, (mode, object_id) in index_map.items():
        if head_map.get(path) != (mode, object_id):
            changes[path] = (mode, object_id, False)
    for path, (mode, object_id) in head_map.items():
        if path not in index_map:
            changes[path] = (mode, object_id, True)
    return changes


def _require_snapshot_matches_index(workspace_root: Path, snapshot: StagedSnapshot) -> None:
    """冻结快照必须与独立推导出的“index 对 HEAD”改动逐路径、逐模式、逐 blob 一致。"""
    expected = independent_staged_changes(workspace_root)
    actual = {
        entry.path: (entry.mode, entry.object_id, entry.deleted) for entry in snapshot.entries
    }
    if actual != expected:
        differing = sorted(
            path for path in actual.keys() | expected.keys() if actual.get(path) != expected.get(path)
        )
        raise StagedSnapshotError(
            "暂存快照与 index/HEAD 独立比较不一致: " + ", ".join(differing[:5])
        )


def _get_staged_snapshot_or_reject(
    workspace_root: Path, hook_name: str
) -> StagedSnapshot | None:
    """读取暂存快照；读取失败时拒绝提交，避免将故障误判为无变更。"""
    try:
        return get_staged_snapshot(workspace_root)
    except Exception as exc:
        print(
            f"❌ [auto-pm {hook_name}] 物理拦截：无法读取 Git 暂存区，"
            f"为防止绕过门禁已拒绝提交: {exc}"
        )
        return None


def get_staged_files(workspace_root: Path) -> list[str]:
    """获取 Git 当前暂存区的改动路径列表（含删除；重命名的旧路径也在内）"""
    try:
        result = run_git_bounded_strict_text(
            # -z: names come back as they are.  Without it Git prints a Chinese or space-bearing path as a quoted, octal-escaped
            # string ("\344\270\255…"), which no scope or protected-path comparison can match (CHG-SCPT-2026-472).
            ["git", "-c", "core.quotePath=false", "diff", "--cached", "--name-only", "--no-renames", "-z"],
            default_timeout=120.0,
            error_cls=StagedSnapshotError,
            where=workspace_root,
            cwd=str(workspace_root),
            capture_output=True,
            check=True,
        )
        return [name for name in result.stdout.split("\0") if name]
    except Exception as exc:
        log.error("获取暂存区文件失败: %s", exc)
        raise RuntimeError(f"获取暂存区文件失败: {exc}") from exc


def _get_staged_files_or_reject(workspace_root: Path, hook_name: str) -> list[str] | None:
    """读取暂存区；读取失败时拒绝提交，避免将故障误判为无变更。"""
    try:
        return get_staged_files(workspace_root)
    except Exception as exc:
        print(
            f"❌ [auto-pm {hook_name}] 物理拦截：无法读取 Git 暂存区，"
            f"为防止绕过门禁已拒绝提交: {exc}"
        )
        return None


def is_excluded_from_production(path: str) -> bool:
    """测试、文档、草稿、规范库、会话文件：按目录段和文件名前缀判定，不做子串匹配。"""
    parts = [part for part in path.replace("\\", "/").split("/") if part]
    if not parts:
        return False
    *directories, name = parts
    if any(d in EXCLUDED_DIR_NAMES or d.startswith(EXCLUDED_DIR_PREFIXES) for d in directories):
        return True
    return name.startswith(EXCLUDED_FILE_PREFIXES)


def filter_production_files(files: list[str]) -> list[str]:
    """筛选规则文件和生产代码。PLC 纯文档由专用文档钩子处理。"""
    return [
        f
        for f in files
        if _is_rule_file(f)
        or (f.lower().endswith(PRODUCTION_EXTENSIONS) and not is_excluded_from_production(f))
    ]


def _is_rule_file(path: str) -> bool:
    normalised = path.replace("\\", "/")
    return any(fnmatch.fnmatchcase(normalised, pattern) for pattern in RULE_FILE_PATTERNS)


def is_protected_production_file(path: str) -> bool:
    """FLOW-001“要你点头”那一类的生产代码：仍要绑定已批准的变更单，不能只凭卡号放行。"""
    normalised = path.replace("\\", "/")
    # PLC sources and the cockpit's own guards keep their protection when the
    # registered checkout is itself the project (no enclosing monorepo folder).
    return normalised.lower().endswith((".scl", ".st")) or any(
        fnmatch.fnmatchcase(normalised, pattern)
        or (pattern.startswith("*/") and fnmatch.fnmatchcase(normalised, pattern[2:]))
        for pattern in PROTECTED_PROD_PATTERNS
    )


def _project_bindings(workspace_root: Path, projects: list[object]) -> tuple[ProjectBinding, ...]:
    """将注册项目转成可与 index 相对路径比对的受控根目录。"""
    from auto_pm.application.core.workspace_context_service import WorkspaceContextService

    workspace = workspace_root.resolve()
    service = WorkspaceContextService(str(workspace))
    mappings = service.active_project_mappings()
    scanned = {
        (_project_id(project), root.resolve())
        for project in projects
        if (root := _project_root(project)) is not None
    }
    # A scanned but unregistered nested project is a boundary, never part of
    # the outer project's approval. Declared paths must agree with their anchors.
    boundaries = {root for _, root in scanned}
    boundaries.update((workspace / mapping.project_root).resolve() for mapping in mappings)
    bindings = []
    for mapping in mappings:
        root = (workspace / mapping.project_root).resolve()
        if (mapping.project_id, root) not in scanned:
            continue
        root = service.registered_project_path(mapping.project_id)
        relative = root.relative_to(workspace).as_posix()
        excluded = tuple(sorted(
            path.relative_to(workspace).as_posix() for path in boundaries
            if path.is_relative_to(workspace) and not root.is_relative_to(path)
        ))
        legacy = (
            mapping.project_id == "SW-2026-008"
            and Path(mapping.runtime_root).as_posix() == PurePosixPath(RELEASE_TREE_PREFIX).parent.as_posix()
            and (workspace / RELEASE_TREE_PREFIX).is_dir()
        )
        bindings.append(ProjectBinding(mapping.project_id, relative, excluded, legacy))
    return tuple(bindings)


def _binding_for_staged_file(
    path: str, bindings: tuple[ProjectBinding, ...]
) -> ProjectBinding:
    """Resolve one production path to exactly one registered project."""
    matches = [binding for binding in bindings if _path_is_in_project(path, binding)]
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise StagedSnapshotError(f"暂存生产文件归属未知或不唯一: {path}")

    control_root_project_id = CONTROL_ROOT_FILE_BINDINGS.get(path)
    if not control_root_project_id:
        control_root_project_id = next(
            (pid for prefix, pid in CONTROL_ROOT_PREFIX_BINDINGS.items() if path.startswith(prefix)), None
        )
    if not control_root_project_id and _is_rule_file(path):
        control_root_project_id = "SW-2026-008"
    if control_root_project_id:
        control_matches = [
            binding for binding in bindings
            if binding.legacy_control and binding.project_id == control_root_project_id
            and not any(PurePosixPath(path).is_relative_to(other) for other in binding.excluded_roots)
        ]
        if len(control_matches) == 1:
            return control_matches[0]

    raise StagedSnapshotError(f"暂存生产文件归属未知或不唯一: {path}")


def _production_project_ids(
    snapshot: StagedSnapshot, bindings: tuple[ProjectBinding, ...]
) -> tuple[str, ...]:
    """从冻结快照计算生产代码归属 PID，不接受跨项目提交。"""
    project_ids = {
        _binding_for_staged_file(path, bindings).project_id
        for path in filter_production_files(list(snapshot.paths))
    }
    return tuple(sorted(project_ids))


def _production_project_ids_from_paths(
    paths: list[str], bindings: tuple[ProjectBinding, ...]
) -> tuple[str, ...]:
    """从暂存路径计算生产代码归属 PID；未知归属必须拒绝。"""
    project_ids = {
        _binding_for_staged_file(_normalise_git_path(path), bindings).project_id
        for path in filter_production_files(paths)
    }
    return tuple(sorted(project_ids))


def _project_id(project: object) -> str:
    return str(getattr(project, "project_id", getattr(project, "id", ""))).strip()


def _project_root(project: object) -> Path | None:
    project_path = getattr(project, "path", None)
    if not project_path:
        return None
    return Path(project_path)


def _project_ledger_file(project_root: Path) -> Path | None:
    ledger_candidates = (
        project_root
        / "04_监控"
        / "01_变更管理"
        / "02_变更记录"
        / "01_版本变更台账.md",
        project_root
        / "11_监控"
        / "01_变更管理"
        / "02_变更记录"
        / "01_版本变更台账.md",
    )
    for ledger_file in ledger_candidates:
        if ledger_file.is_file():
            return ledger_file
    return None


def _run_ledger_gate(
    workspace_root: Path,
    related_project_ids: tuple[str, ...] | None,
    *,
    report_only_mismatch: bool = False,
) -> int:
    """执行台账门禁；related 为 None 时代表全局发布门。

    ``report_only_mismatch`` 只用于工位（双根）提交的 pre-commit（D-01 后半）：控制根台账里的历史对账差异只报告，
    不阻断这次提交——本次绑定的变更单有没有入账，由 commit-msg 硬卡；全局差异由发布门兜底。台账文件缺失、
    对账本身出错仍然阻断，因为那时根本判断不了。
    """
    from auto_pm.core.project_service import ProjectService
    from auto_pm.domain.change.ledger_reconciler import LedgerReconciler

    ps = ProjectService(str(workspace_root))
    projects = ps.list_projects()
    related = set(related_project_ids or ())
    global_gate = related_project_ids is None
    if global_gate:
        from auto_pm.application.core.workspace_registry_service import WorkspaceRegistryService

        registry = WorkspaceRegistryService(workspace_root).registry()
        registered = [entry for entry in registry.projects if entry.status != "deleted"]
        if not registered:
            print("❌ [auto-pm ledger gate] 未登记任何可核验工程，不能发布")
            return 1
        for entry in registered:
            roots = [p for p in projects if _project_id(p) == entry.project_id]
            scanned = _project_root(roots[0]) if len(roots) == 1 else None
            expected = (workspace_root / entry.project_root).resolve()
            if scanned is None or not expected.is_relative_to(workspace_root.resolve()) or scanned.resolve() != expected:
                print(f"❌ [auto-pm ledger gate] 无法唯一核对登记工程目录: {entry.project_id}")
                return 1
    reconciler = LedgerReconciler()
    has_blocking_error = False

    for project in projects:
        pid = _project_id(project)
        project_root = _project_root(project)
        if not pid or project_root is None:
            continue
        is_related = global_gate or pid in related
        ledger_file = _project_ledger_file(project_root)
        if ledger_file is None:
            if is_related:
                print(
                    "❌ [auto-pm ledger gate] 关联项目缺少版本变更台账，"
                    f"拒绝通过: {pid}"
                )
                has_blocking_error = True
            continue

        try:
            report = reconciler.reconcile(str(project_root))
        except Exception as exc:
            if is_related:
                print(
                    "❌ [auto-pm ledger gate] 关联项目台账检查异常，"
                    f"拒绝通过: {pid}: {exc}"
                )
                has_blocking_error = True
            else:
                print(
                    "⚠️ [auto-pm pre-commit] 无关项目台账检查异常，仅报告不阻断: "
                    f"{pid}: {exc}"
                )
            continue

        if report.is_clean:
            continue

        message = (
            f"项目 [{pid}] 台账对账不一致: "
            f"缺失 {len(report.missing_in_ledger)} 条, "
            f"孤儿 {len(report.orphan_in_ledger)} 条, "
            f"状态差异 {len(report.status_mismatches)} 条"
        )
        if is_related and report_only_mismatch:
            print(f"⚠️ [auto-pm pre-commit] {message}（工位提交只报告，不阻断；本次绑定的变更单由 commit-msg 校验，全局差异由发布门拦）")
        elif is_related:
            print(f"❌ [auto-pm ledger gate] {message}")
            has_blocking_error = True
        else:
            print(f"⚠️ [auto-pm pre-commit] 无关{message}，仅报告不阻断")

    return 1 if has_blocking_error else 0


def _path_is_in_project(path: str, binding: ProjectBinding) -> bool:
    file = PurePosixPath(path)
    return file.is_relative_to(binding.relative_root) and not any(
        file.is_relative_to(other) for other in binding.excluded_roots
    )


def _change_entry(
    snapshot: StagedSnapshot, binding: ProjectBinding, chg_id: str
) -> StagedIndexEntry:
    """要求关联 CHG 文件本身是当前 index 快照的一部分。"""
    expected_name = f"{chg_id}.md"
    matches = [
        entry
        for entry in snapshot.entries
        if Path(entry.path).name == expected_name
        and _path_is_in_project(entry.path, binding)
        and not entry.deleted  # 删掉变更单不能当作“有变更单”
    ]
    if len(matches) != 1:
        raise StagedSnapshotError(f"暂存快照缺少或重复关联变更单: {expected_name}")
    return matches[0]


def _ledger_entry(snapshot: StagedSnapshot, binding: ProjectBinding) -> StagedIndexEntry:
    """要求关联项目的台账文件也在同一个 index 快照中。"""
    ledger_suffixes = (
        "04_监控/01_变更管理/02_变更记录/01_版本变更台账.md",
        "11_监控/01_变更管理/02_变更记录/01_版本变更台账.md",
    )
    expected_paths = {(PurePosixPath(binding.relative_root) / suffix).as_posix() for suffix in ledger_suffixes}
    matches = [
        entry for entry in snapshot.entries
        if entry.path in expected_paths and _path_is_in_project(entry.path, binding) and not entry.deleted
    ]
    if len(matches) != 1:
        raise StagedSnapshotError("暂存快照缺少或重复关联项目台账")
    return matches[0]


def _read_staged_blob(workspace_root: Path, entry: StagedIndexEntry) -> bytes:
    """按已冻结的 blob 标识读取内容，不重新读取 index 或工作区。"""
    try:
        result = run_git_bounded(
            ["git", "cat-file", "blob", entry.object_id],
            default_timeout=120.0,
            error_cls=StagedSnapshotError,
            where=workspace_root,
            cwd=str(workspace_root),
            capture_output=True,
            check=True,
        )
    except Exception as exc:
        raise StagedSnapshotError(f"无法读取暂存 blob {entry.path}: {exc}") from exc
    if not isinstance(result.stdout, bytes):
        raise StagedSnapshotError(f"暂存 blob {entry.path} 返回了非字节内容")
    return result.stdout


def _working_tree_path(workspace_root: Path, entry: StagedIndexEntry) -> Path:
    """安全解析快照条目的工作区路径，仅用于检验字节一致性。"""
    try:
        workspace = workspace_root.resolve()
        candidate = (workspace / entry.path).resolve(strict=False)
    except OSError as exc:
        raise StagedSnapshotError(f"无法解析暂存快照路径 {entry.path}: {exc}") from exc
    if not candidate.is_relative_to(workspace):
        raise StagedSnapshotError(f"暂存快照路径越出工作区: {entry.path}")
    return candidate


def _normalise_line_endings(content: bytes) -> bytes:
    """对齐 Git text/eol 转换后的等价文本表示。"""
    return content.replace(b"\r\n", b"\n").replace(b"\r", b"\n")


def _require_working_tree_match(entry: StagedIndexEntry, expected: bytes, path: Path) -> None:
    """防止未暂存的本地修复掩盖 index 内被检治理证据。"""
    try:
        actual = path.read_bytes()
    except OSError as exc:
        raise StagedSnapshotError(f"无法读取工作区快照证据 {entry.path}: {exc}") from exc
    # Git 的 text/eol 转换可令工作区合法 CRLF 与 index blob 的 LF 不同；
    # 只消除该表示差异，其他内容变化仍必须拒绝。
    if _normalise_line_endings(actual) != _normalise_line_endings(expected):
        raise StagedSnapshotError(f"工作区证据与暂存快照不一致: {entry.path}")


def _staged_change_project_id(content: str, chg_id: str) -> str:
    """从 index 中的 CHG 内容读取其显式项目编号。"""
    if chg_id not in _CHG_ID_PATTERN.findall(content):
        raise StagedSnapshotError(f"暂存变更单内容未声明关联编号: {chg_id}")
    project_ids = {match.group(1).strip() for match in _PROJECT_ID_ROW_PATTERN.finditer(content)}
    if len(project_ids) != 1 or not next(iter(project_ids), ""):
        raise StagedSnapshotError(f"暂存变更单项目编号缺失或不唯一: {chg_id}")
    return next(iter(project_ids))


def _validate_staged_change_evidence(
    workspace_root: Path,
    snapshot: StagedSnapshot,
    binding: ProjectBinding,
    chg_id: str,
) -> Path:
    """绑定同一 index 内的 CHG、PID、台账和代码项目归属。"""
    change_entry = _change_entry(snapshot, binding, chg_id)
    ledger_entry = _ledger_entry(snapshot, binding)
    change_blob = _read_staged_blob(workspace_root, change_entry)
    ledger_blob = _read_staged_blob(workspace_root, ledger_entry)
    change_path = _working_tree_path(workspace_root, change_entry)
    ledger_path = _working_tree_path(workspace_root, ledger_entry)
    _require_working_tree_match(change_entry, change_blob, change_path)
    _require_working_tree_match(ledger_entry, ledger_blob, ledger_path)

    try:
        change_content = change_blob.decode("utf-8")
        ledger_content = ledger_blob.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StagedSnapshotError(f"暂存变更单或项目台账不是合法 UTF-8，拒绝提交: {chg_id}") from exc
    staged_project_id = _staged_change_project_id(change_content, chg_id)
    if staged_project_id != binding.project_id:
        raise StagedSnapshotError(
            f"暂存变更单 PID 与生产代码归属不一致: {staged_project_id} != {binding.project_id}"
        )
    if chg_id not in ledger_content:
        raise StagedSnapshotError(f"暂存项目台账未包含关联变更单: {chg_id}")
    return change_path


def _roots_or_reject(
    workspace_root: Path, control_root: Path | None, hook_name: str
) -> tuple[Path, Path] | None:
    """在读取任何治理证据之前证明双根同仓身份；失败即拒绝，不做 fallback。"""
    try:
        return _resolve_governance_roots(workspace_root, control_root)
    except Exception as exc:
        print(
            f"❌ [auto-pm {hook_name}] 物理拦截：候选工作树与控制根同仓身份校验失败，"
            f"为防止绕过门禁已拒绝提交: {exc}"
        )
        return None


def _find_change_in_control_root(
    control_root: Path, binding: ProjectBinding, chg_id: str
) -> Path | None:
    """从控制根目录中检索项目下的指定变更单文件。"""
    control_root = control_root.resolve()
    project_root = control_root / binding.relative_root
    target_name = f"{chg_id}.md"
    search_dirs = (
        project_root / "04_监控" / "01_变更管理" / "01_变更单",
        project_root / "11_监控" / "01_变更管理" / "01_变更单",
    )
    matches = [
        path for directory in search_dirs for path in directory.rglob(target_name)
        if path.is_file() and _path_is_in_project(path.resolve().relative_to(control_root).as_posix(), binding)
    ]
    if len(matches) > 1:
        raise StagedSnapshotError(f"控制根项目有重复变更单: {chg_id}")
    return next(iter(matches), None)


def _validate_control_root_change_evidence(
    control_root: Path,
    binding: ProjectBinding,
    chg_id: str,
) -> Path:
    """双根模式（linked worktree）：从 control_root 读取当前 CHG 与项目台账真源。

    合同（实施卡 §5.4）：
    - 变更单必须在 control_root 中存在；
    - 变更单声明的 PID 必须与生产代码归属项目一致；
    - control_root 下的项目台账必须包含该变更单；
    - 候选工作树中的历史 CHG/台账陈旧或缺失不得造成假失败。
    """
    control_root = control_root.resolve()
    change_path = _find_change_in_control_root(control_root, binding, chg_id)
    if change_path is None or not change_path.is_file():
        raise StagedSnapshotError(f"控制根缺少关联变更单文件: {chg_id}.md (项目 {binding.project_id})")

    try:
        change_content = change_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise StagedSnapshotError(f"无法读取控制根变更单 {change_path}: {exc}") from exc

    chg_pid = _staged_change_project_id(change_content, chg_id)
    if chg_pid != binding.project_id:
        raise StagedSnapshotError(
            f"控制根变更单 PID 与生产代码归属不一致: {chg_pid} != {binding.project_id}"
        )

    ledger_path = _project_ledger_file(control_root / binding.relative_root)
    if ledger_path is None or not _path_is_in_project(ledger_path.resolve().relative_to(control_root).as_posix(), binding):
        raise StagedSnapshotError(f"控制根缺少本项目版本变更台账: {binding.project_id}")

    try:
        ledger_content = ledger_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise StagedSnapshotError(f"无法读取控制根项目台账 {ledger_path}: {exc}") from exc

    if chg_id not in ledger_content:
        raise StagedSnapshotError(f"控制根项目台账未包含关联变更单: {chg_id}")

    return change_path


def find_staged_secrets(workspace_root: Path) -> list[SecretFinding]:
    """扫描暂存区新增行里的密钥；读取失败时抛 ``StagedSnapshotError``（调用方据此拒绝提交）。"""
    try:
        result = run_git_bounded_text(
            ["git", "diff", "--cached", "-U0", "--no-renames", "--full-index", "--no-color", "--diff-filter=ACM"],
            default_timeout=120.0,
            error_cls=StagedSnapshotError,
            where=workspace_root,
            cwd=str(workspace_root),
            capture_output=True,
            check=True,
        )
    except Exception as exc:
        log.error("读取暂存区差异失败: %s", exc)
        raise StagedSnapshotError(f"读取暂存区差异失败: {exc}") from exc
    return scan_unified_diff(result.stdout)


def _enforce_secret_scan(workspace_root: Path) -> int:
    """pre-commit 密钥门禁：暂存区新增行里出现令牌、密钥或私钥即拒绝，只报类别和路径。"""
    try:
        findings = find_staged_secrets(workspace_root)
    except StagedSnapshotError as exc:
        print(f"❌ [auto-pm pre-commit] 物理拦截：无法扫描暂存区密钥，为防止泄露已拒绝提交: {exc}")
        return 1
    if not findings:
        return 0
    print("❌ [auto-pm pre-commit] 物理拦截：暂存区新增内容里发现疑似密钥，已拒绝提交（不回显原文）：")
    for finding in findings:
        print(f"   - {finding.path or '（未知路径）'}：{finding.label}")
    print("   处理：把密钥从文件里移走（改用环境变量或本机钱包）；已吊销的历史 blob 才可列入 ALLOWED_SECRET_BLOBS。")
    return 1


def _detect_station_actor() -> tuple[str, str, str]:
    """Identify caller agent/session from environment markers; plain user terminals return ``no-agent-marker``."""
    found: set[str] = set()
    marker = os.environ.get("AUTO_PM_AGENT", "").strip()
    if marker:
        found.add(marker.split(":", 1)[0].strip().lower())
    if os.environ.get("CLAUDECODE") or os.environ.get("CLAUDE_CODE_ENTRYPOINT"):
        found.add("claude")
    if any(k.upper().startswith("CODEX_") and v for k, v in os.environ.items()):
        found.add("codex")
    generic = os.environ.get("AI_AGENT", "").strip().lower()
    if generic:
        found.add(re.split(r"[:_\-]", generic, maxsplit=1)[0])
    agent = next(iter(found)) if len(found) == 1 else ("?" if len(found) > 1 else "")
    sid = ""
    for key in ("AUTO_PM_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "TRAE_CHAT_SESSION_ID"):
        val = os.environ.get(key, "").strip()
        if val:
            sid = val
            break
    if not sid and agent and agent != "?":
        window = os.environ.get("VSCODE_PID", "").strip()
        if window.isdigit() and int(window) > 0:
            sid = f"vscode-{window}"
    if not agent and not sid:
        return "", "", "no-agent-marker"
    if sid:
        compact = sid.lower().replace("-", "")
        tag = (
            compact[:6]
            if re.fullmatch(r"[0-9a-f]{6,}", compact)
            else hashlib.sha256(sid.encode("utf-8")).hexdigest()[:6]
        )
        base = agent if agent and agent != "?" else "agent"
        return agent, sid, f"{base}-{tag}"
    return agent, "", agent or "?"


def _append_station_op(gov_root: Path, record: dict[str, object]) -> None:
    """Best-effort append of a station operation record to ``.auto-pm/logs/station-ops.jsonl``."""
    log_path = runtime_data_root(gov_root) / _STATION_OPS_LOG
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        return


def _read_json_dict(path: Path) -> dict[str, object]:
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8", errors="replace"))  # lenient-decode: 仅读取工位元数据
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _enforce_station_ownership(workspace_root: Path, control_root: Path | None) -> int:
    """跨工位写互锁（CHG-SCPT-2026-750 / #3）：禁止异会话 AI 在别人工位提交，并记录 station-ops.jsonl。

    用户本人无 agent 标记的终端始终放行并留痕；本会话、合法借用者、非 agent 临时工位（deploy-/gate-/run-plan-）放行。
    """
    if control_root is None:
        return 0
    try:
        cand = workspace_root.resolve()
        ctrl = control_root.resolve()
    except OSError:
        return 0
    if cand == ctrl:
        return 0
    runtime = runtime_data_root(ctrl)
    worktrees_dir = (runtime / "worktrees").resolve()
    if cand.parent != worktrees_dir:
        return 0
    station = cand.name
    if station.startswith(_NON_AGENT_STATION_PREFIXES):
        return 0
    if is_compact_run_station(station):
        try:
            require_governed_worktree(ctrl, cand)
            branch = run_git_bounded_strict_text(
                ["git", "symbolic-ref", "--quiet", "HEAD"], default_timeout=60, error_cls=StagedSnapshotError,
                where=cand, cwd=cand, env=clean_git_environment(), capture_output=True, check=False,
            )
        except (ControlRootGuardError, StagedSnapshotError, OSError) as error:
            print(f"无法验证短目录工位归属：{error}")
            return 1
        ref = branch.stdout.strip()
        slug = verified_compact_run_slug(station, ref.removeprefix("refs/heads/"))
        if branch.returncode or branch.stderr.strip() or not ref.startswith("refs/heads/") or not slug:
            print("[auto-pm pre-commit] 短目录工位与当前登记分支不一致，已拒绝提交 (station-branch-mismatch)。")
            return 1
        if slug.startswith(_NON_AGENT_STATION_PREFIXES):
            return 0

    holder = _read_json_dict(runtime / "station-holders" / f"{station}.json")
    borrow = _read_json_dict(worktrees_dir / f".borrowed-{station}.json")
    holder_sid = str(holder.get("session_id") or "").strip()
    owner = str(holder.get("agent") or station).strip()
    borrower = str(borrow.get("by") or "").strip()
    agent, sid, actor = _detect_station_actor()

    event: dict[str, object] = {
        "time": datetime.now(UTC).isoformat(timespec="seconds"),
        "op": "pre-commit",
        "station": station,
        "owner": owner,
        "actor": actor,
    }
    if actor == "no-agent-marker":
        event["outcome"] = "allowed"
        event["reason"] = "user-terminal"
        _append_station_op(ctrl, event)
        return 0

    alias_match = _STATION_ALIAS_RE.fullmatch(station)
    if holder_sid:
        owned = bool(sid) and sid == holder_sid
    elif alias_match is not None:
        owned = actor == station
    else:
        owned = bool(agent) and agent == station
    borrowed = bool(borrower) and borrower in {actor, agent}

    if owned or borrowed:
        event["outcome"] = "allowed"
        event["reason"] = "owner" if owned else "borrower"
        _append_station_op(ctrl, event)
        return 0

    event["outcome"] = "blocked"
    event["reason"] = "cross-station-mismatch"
    _append_station_op(ctrl, event)
    print("=" * 70)
    print(f"❌ [auto-pm pre-commit] 物理拦截：禁止跨工位提交（工位 {station} 归属 {owner}，当前会话 {actor}）")
    print(f"   工位路径: {cand}")
    print("   处理：切回自己会话的工位再提交，或由用户/原持有人完成借用交接。")
    print("=" * 70)
    return 1


def _is_encoding_hygiene_path(path: str) -> bool:
    """需要执行 UTF-8 无 BOM 与无裸 CR 校验的治理、记录与核心配置文件。"""
    normalised = path.replace("\\", "/")
    lower = normalised.lower()
    if change_status_guard.is_change_order_path(normalised):
        return True
    if not lower.endswith(_HYGIENE_TEXT_SUFFIXES):
        return False
    if "/01_变更管理/" in f"/{normalised}":
        return True
    if normalised in {"AGENTS.md", "CLAUDE.md"}:
        return True
    return normalised.startswith(("roles/", "00_Obsidian_Base", "00_Infrastructure/auto_pm/"))


def _enforce_encoding_hygiene(workspace_root: Path, snapshot: StagedSnapshot) -> int:
    """拒绝暂存含 UTF-8 BOM 或裸 CR（独立 \\r）的治理/记录文件（CHG-SCPT-2026-750 / #14）。"""
    findings: list[str] = []
    for entry in snapshot.entries:
        if entry.deleted or not _is_encoding_hygiene_path(entry.path):
            continue
        try:
            blob = _read_staged_blob(workspace_root, entry)
        except Exception as exc:
            print(f"❌ [auto-pm pre-commit] 物理拦截：读取暂存内容检查编码时失败: {entry.path}: {exc}")
            return 1
        if blob.startswith(b"\xef\xbb\xbf"):
            findings.append(f"{entry.path}（含 UTF-8 BOM）")
        if b"\r" in blob.replace(b"\r\n", b""):
            findings.append(f"{entry.path}（含裸 CR 换行符）")
    if not findings:
        return 0
    print("❌ [auto-pm pre-commit] 物理拦截：治理/记录文件禁止包含 UTF-8 BOM 或裸 CR 换行符：")
    for item in findings[:10]:
        print(f"   - {item}")
    if len(findings) > 10:
        print(f"   ... 共 {len(findings)} 处")
    print("   处理：以无 BOM UTF-8（LF 或 CRLF）重新保存后重新暂存。")
    return 1


def enforce_pre_commit(
    workspace_root: Path,
    staged_snapshot: StagedSnapshot | None = None,
    control_root: Path | None = None,
) -> int:
    """pre-commit 门禁：工位属主互锁、台账一致性、PLC 文档/代码一致性、暂存区密钥扫描、忽略规则、编码卫生。

    各项各自完整报告，任何一项不通过即拒绝提交。
    """
    from auto_pm.infrastructure.plc_doc_hook import enforce_plc_docs

    snapshot = (
        staged_snapshot
        if staged_snapshot is not None
        else _get_staged_snapshot_or_reject(workspace_root, "pre-commit")
    )
    if snapshot is None:
        return 1
    station_code = _enforce_station_ownership(workspace_root, control_root)
    run_code = _enforce_no_open_run(workspace_root, control_root)
    ledger_code = _enforce_ledger_pre_commit(workspace_root, snapshot, control_root)
    plc_code = enforce_plc_docs(workspace_root, snapshot.paths)
    secret_code = _enforce_secret_scan(workspace_root)
    ignored_code = _enforce_ignored_additions(workspace_root)
    hygiene_code = _enforce_encoding_hygiene(workspace_root, snapshot)
    return (
        1
        if any(
            code != 0
            for code in (station_code, run_code, ledger_code, plc_code, secret_code, ignored_code, hygiene_code)
        )
        else 0
    )


def _enforce_no_open_run(workspace_root: Path, control_root: Path | None) -> int:
    """工位里有没收口的 Run 就拒绝提交（G 工位止血第 3 条，卡 280；试车九条第 5 条）。

    Run 开工时记下工位的提交号，``pm verify`` 按它取证；Run 开着时在工位里提交，HEAD 一挪，这个 Run 的证据就作废了。
    以前钩子只看提交说明里有没有单号，写上单号就提交成了。控制根本身不是哪个 Run 的工位；本机没有账本（云端克隆、
    没登记过 Run）就没有 Run 可查，照旧放行。账本在却读不出来时拒绝：分不清有没有开着的 Run，不当作没有。
    解析不出工位或控制根的真实路径时同样拒绝：分不清是不是控制根，不当作是。
    """
    if control_root is None:
        return 0
    try:
        if workspace_root.resolve() == control_root.resolve():
            return 0
    except OSError as exc:
        print(f"❌ [auto-pm pre-commit] 物理拦截：解析不出工位或控制根的真实路径，分不清这是不是控制根，为防止证据作废已拒绝提交：{exc}")
        return 1
    from auto_pm.contracts.run_open_commit import run_open_commit_hint
    from auto_pm.infrastructure.continuity_store import ContinuityStore

    try:
        store = ContinuityStore(control_root)
        if not store.ledger_exists():
            return 0
        try:
            runs = store.list_open_runs_in_worktree(workspace_root)
        finally:
            store.close_read_snapshot()
    except Exception as exc:  # noqa: BLE001 - any read failure means "cannot tell", which refuses
        print(f"❌ [auto-pm pre-commit] 物理拦截：读不出账本里这个工位有没有开着的 Run，为防止证据作废已拒绝提交：{exc}")
        return 1
    if not runs:
        return 0
    run = runs[0]
    print("=" * 70)
    print(f"❌ [auto-pm pre-commit] 物理拦截：{run_open_commit_hint(run.git_head)}")
    print(f"   Run {run.run_id}（{getattr(run.state, 'value', run.state)}）在这个工位：{workspace_root}")
    print("   改动留在工作树里不用提交，pm verify 按 Run 记的提交号取证；收口后由驾驶舱按字节并回控制根。")
    print("=" * 70)
    return 1


def _enforce_ignored_additions(workspace_root: Path) -> int:
    """新增的暂存文件命中仓库忽略规则（多半是 ``git add -f``）即拒绝（TD-SW008-115）。

    只看状态为 A 的条目：已经入库的文件不在此列，存量不受影响。
    """
    from auto_pm.infrastructure.ignored_file_scan import IgnoreScanError, ignored_among

    try:
        result = run_git_bounded_strict_text(
            ["git", "diff", "--cached", "--name-only", "--diff-filter=A", "--no-renames", "-z"],
            default_timeout=120.0,
            error_cls=IgnoreScanError,
            where=workspace_root,
            cwd=str(workspace_root),
            capture_output=True,
            check=True,
        )
        hits = ignored_among(workspace_root, [item for item in result.stdout.split("\0") if item])
    except (IgnoreScanError, OSError, subprocess.CalledProcessError) as exc:
        print(f"❌ [auto-pm pre-commit] 物理拦截：忽略规则扫描失败，为防止绕过门禁已拒绝提交: {exc}")
        return 1
    if not hits:
        return 0
    print("🚨 [auto-pm pre-commit] 物理阻断：新增文件命中仓库忽略规则，不应入库：")
    for hit in hits:
        print(f"   {hit.path}（{hit.source} 规则 {hit.pattern}）")
    print("   处理：`git rm --cached <路径>` 把它移出暂存区；确需入库请先向用户申请改忽略规则。")
    return 1


def _enforce_ledger_pre_commit(
    workspace_root: Path,
    staged_snapshot: StagedSnapshot | None = None,
    control_root: Path | None = None,
) -> int:
    """pre-commit 阶段拦截检查：
    1. 只阻断暂存生产代码所归属项目的版本变更台账一致性；
    2. 无关项目既存差异仅报告，完整全局检查留给发布门。

    ``staged_snapshot`` 由提交前预检调用方一次捕获后直接注入，确保
    pre-commit 与 commit-msg 对同一份不可变 index 证据作出判断。
    """
    snapshot = (
        staged_snapshot
        if staged_snapshot is not None
        else _get_staged_snapshot_or_reject(workspace_root, "pre-commit")
    )
    if snapshot is None:
        return 1
    roots = _roots_or_reject(workspace_root, control_root, "pre-commit")
    if roots is None:
        return 1
    cand_root, gov_root = roots
    staged = list(snapshot.paths)
    if not staged:
        return 0

    prod_files = filter_production_files(staged)
    if not prod_files:
        return 0

    print("🔍 [auto-pm pre-commit] 正在执行相关项目台账一致性物理门禁预检...")
    try:
        from auto_pm.core.project_service import ProjectService

        projects = ProjectService(str(gov_root)).list_projects()
        bindings = _project_bindings(gov_root, projects)
        related_project_ids = _production_project_ids_from_paths(prod_files, bindings)
        if not related_project_ids:
            return 0
        if _run_ledger_gate(
            gov_root, related_project_ids, report_only_mismatch=cand_root.resolve() != gov_root.resolve()
        ) != 0:
            print(
                "🚨 [auto-pm pre-commit] 物理阻断：关联项目台账未闭环，"
                "严禁直接 Commit！请先运行 auto-pm ledger reconcile <PID> --fix"
            )
            return 1

    except Exception as exc:
        print(
            "❌ [auto-pm pre-commit] 物理拦截：台账检查异常，"
            f"为防止绕过门禁已拒绝提交: {exc}"
        )
        return 1

    print("✅ [auto-pm pre-commit] 相关项目台账门禁校验通过。")
    return 0


def enforce_release_ledger_gate(workspace_root: Path) -> int:
    """发布门：对全部注册项目执行版本变更台账一致性检查。"""
    print("🔍 [auto-pm release-gate] 正在执行全局台账一致性物理门禁预检...")
    try:
        code = _run_ledger_gate(workspace_root, None)
    except Exception as exc:
        print(
            "❌ [auto-pm release-gate] 物理拦截：全局台账检查异常，"
            f"为防止绕过门禁已拒绝发布: {exc}"
        )
        return 1
    if code != 0:
        print("🚨 [auto-pm release-gate] 物理阻断：全局台账未闭环，严禁发布！")
        return 1
    print("✅ [auto-pm release-gate] 全局台账门禁校验通过。")
    return 0


def _enforce_staged_change_status(cand_root: Path, gov_root: Path, snapshot: StagedSnapshot) -> int:
    """A staged change order may reach an approved-or-later status only through ``change transition`` (audit 524, point 3).

    For every change order this commit adds or modifies, whose status becomes a state production code may rely on and differs
    from the status in ``HEAD``: the control root's transition journal must end with exactly that status.  No journal, or no
    row for the order, is a refusal -- a cloud single-root clone that edits §3.4 by hand has no record to show.  A moved file
    (deleted in one folder, added in another) and a renumbered one (deleted ``CHG-X-n``, added ``CHG-X-m`` with the same text
    but for the number) are not new statuses.  Merges, cherry-picks, reverts and rebase steps replay committed history and are
    not judged here.
    """

    if change_status_guard.replays_history(cand_root):
        return 0
    changed = [entry for entry in snapshot.entries if change_status_guard.is_change_order_path(entry.path)]
    if not changed:
        return 0
    removed: dict[str, tuple[str, bytes]] = {}
    for entry in changed:
        if entry.deleted:
            removed[entry.path] = (change_status_guard.change_number_of(entry.path), _read_staged_blob(cand_root, entry))
    for entry in changed:
        if entry.deleted:
            continue
        try:
            blob = _read_staged_blob(cand_root, entry)
            new_status = change_status_guard.status_of_bytes(blob, entry.path)
            if new_status not in _VALID_CHANGE_STATUSES:
                continue
            number = change_status_guard.change_number_of(entry.path)
            old_status = change_status_guard.status_before(
                removed, entry.path, blob, change_status_guard.git_blob(cand_root, "HEAD", entry.path)
            )
            if new_status == old_status:
                continue
            project_id = change_status_guard.project_id_of(change_status_guard.text_of(blob))
            recorded = change_status_guard.last_recorded_status(gov_root, number, project_id)
        except Exception as exc:
            print(
                "❌ [auto-pm commit-msg] 物理拦截：核对暂存变更单的状态与流转记录时出错，"
                f"为防止绕过门禁已拒绝提交: {entry.path}: {exc}"
            )
            return 1
        if recorded != new_status:
            seen = "没有任何记录（没有流转记录库，或这张单没有流转记录）" if recorded is None else f"最后一条是 {recorded}"
            print(
                f"❌ [auto-pm commit-msg] 物理拦截：暂存的变更单 {entry.path} 把状态改成了 {new_status}"
                f"（已提交版本是 {old_status or '无'}），但本机流转记录{seen}：状态行被手改过。"
                "请用 `main.py change transition` 走流转，由流转命令同时写文件和流转记录。"
            )
            return 1
    return 0


def _is_content_neutral_merge(cand_root: Path, snapshot: StagedSnapshot, prod_files: list[str]) -> bool:
    """正在合并（有 MERGE_HEAD）且暂存的生产代码与对方父提交逐字节相同时为真。

    这类合并没有带进任何新内容：每个文件在对方分支上已有自己的提交与门禁，不必再给合并提交
    补一个变更单号（D-01：默认的 MERGE_MSG 不含单号，曾被整条拒绝）。冲突手工解决后产生的
    新内容、被合并删掉但对方还有的文件，都不算中性，仍要求绑定变更单。任何一步读取失败都按
    “不中性”处理，保持拒绝。
    """

    def _rev(spec: str) -> str:
        result = run_git_bounded_text(
            ["git", "rev-parse", "-q", "--verify", spec],
            default_timeout=30.0,
            error_cls=StagedSnapshotError,
            where=cand_root,
            cwd=str(cand_root),
            capture_output=True,
            check=False,
        )
        return result.stdout.strip() if result.returncode == 0 else ""

    try:
        if not _rev("MERGE_HEAD"):
            return False
        wanted = set(prod_files)
        for entry in snapshot.entries:
            if entry.path not in wanted:
                continue
            their_oid = _rev(f"MERGE_HEAD:{entry.path}")
            if entry.deleted:
                if their_oid:
                    return False
            elif not their_oid or their_oid != entry.object_id:
                return False
        return True
    except Exception:
        return False


def _modified_closed_change_orders(cand_root: Path, snapshot: StagedSnapshot) -> list[str]:
    """返回本次提交修改或删除的、在 HEAD 中已为 completed/closed 状态的变更单路径（CHG-SCPT-2026-750 / #6）。"""
    if change_status_guard.replays_history(cand_root):
        return []
    hits: list[str] = []
    for entry in snapshot.entries:
        if not change_status_guard.is_change_order_path(entry.path):
            continue
        head_blob = change_status_guard.git_blob(cand_root, "HEAD", entry.path)
        if head_blob is None:
            continue
        old_status = change_status_guard.status_of_bytes(head_blob, entry.path)
        if old_status not in _CLOSED_CHANGE_STATUSES:
            old_status = change_status_guard.explicit_status(change_status_guard.text_of(head_blob))
        if old_status not in _CLOSED_CHANGE_STATUSES:
            continue
        if entry.deleted:
            hits.append(entry.path)
            continue
        staged_blob = _read_staged_blob(cand_root, entry)
        if _normalise_line_endings(staged_blob) != _normalise_line_endings(head_blob):
            hits.append(entry.path)
    return sorted(hits)


def enforce_commit_msg(
    workspace_root: Path,
    commit_msg_file: Path,
    staged_snapshot: StagedSnapshot | None = None,
    control_root: Path | None = None,
) -> int:
    """commit-msg 阶段拦截检查：
    1. 暂存区包含“要你点头”那一类的生产代码（PLC、规则、钩子等）或修改已关闭变更单，强制 Commit Message 绑定一个已批准变更单；
    2. 其余生产代码（驾驶舱代码等“直接做”那一类）认 ``领卡占位: <卡号>`` 一行，不再要变更单；
    3. 在同一 index 快照内校验 CHG、PID、项目台账及其合法执行态。

    ``staged_snapshot`` 由提交前预检调用方一次捕获后直接注入，确保
    pre-commit 与 commit-msg 对同一份不可变 index 证据作出判断。
    """
    snapshot = (
        staged_snapshot
        if staged_snapshot is not None
        else _get_staged_snapshot_or_reject(workspace_root, "commit-msg")
    )
    if snapshot is None:
        return 1
    roots = _roots_or_reject(workspace_root, control_root, "commit-msg")
    if roots is None:
        return 1
    cand_root, gov_root = roots
    staged = list(snapshot.paths)
    prod_files = filter_production_files(staged)
    try:
        closed_chg_edits = _modified_closed_change_orders(cand_root, snapshot)
    except Exception as exc:
        print(
            "❌ [auto-pm commit-msg] 物理拦截：核对已关闭变更单保护时出错，"
            f"为防止绕过门禁已拒绝提交: {exc}"
        )
        return 1

    protected_targets = list(dict.fromkeys([*prod_files, *closed_chg_edits]))
    if not protected_targets or _is_content_neutral_merge(cand_root, snapshot, protected_targets):
        # 纯文档/治理/会话提交，或没带进新内容的合并提交，豁免变更单号要求；但暂存的变更单状态仍要有流转依据
        return _enforce_staged_change_status(cand_root, gov_root, snapshot)

    try:
        if not commit_msg_file.is_file():
            print(f"❌ [auto-pm commit-msg] 未找到提交信息文件: {commit_msg_file}")
            return 1

        # 保留对旧提交说明中 ASCII 变更单号的识别；新卡号行使用 UTF-8。
        msg_content = commit_msg_file.read_text(encoding="utf-8", errors="replace").strip()  # lenient-decode: preserve ASCII change IDs in legacy non-UTF-8 messages

        # 匹配变更单号，如 CHG-SCPT-2026-170, CHG-PLC-2026-012
        chg_matches = tuple(
            dict.fromkeys(item.upper() for item in _CHG_ID_IN_MESSAGE.findall(msg_content))
        )
    except Exception as exc:
        print(
            "❌ [auto-pm commit-msg] 物理拦截：无法读取或解析提交信息，"
            f"为防止绕过门禁已拒绝提交: {exc}"
        )
        return 1

    requires_change = bool(closed_chg_edits) or any(is_protected_production_file(path) for path in prod_files)
    card_match = CARD_LINE.search(msg_content)

    if requires_change and not chg_matches:
        print("=" * 70)
        if closed_chg_edits and not any(is_protected_production_file(p) for p in prod_files):
            print("❌ [auto-pm commit-msg] 物理拦截：禁止在未绑定新批准变更单的情况下修改已关闭/已完成变更单！")
            print("📄 涉及已关闭变更单:")
            for cf in closed_chg_edits[:5]:
                print(f"   - {cf}")
        else:
            print("❌ [auto-pm commit-msg] 物理拦截：检测到暂存区包含生产代码变更，但 Commit Message 未绑定变更单！")
            print("📄 涉及生产文件:")
            for pf in prod_files[:5]:
                print(f"   - {pf}")
            if len(prod_files) > 5:
                print(f"   ... (共 {len(prod_files)} 个文件)")
        print("\n👉 规程要求：受保护代码或已关闭变更单修订必须显式注明已批准变更单号，例如:")
        print("   feat(core): [CHG-SCPT-2026-170] 落地决策包与门禁护航机制")
        print("=" * 70)
        return 1

    if len(chg_matches) > 1:
        print(
            "❌ [auto-pm commit-msg] 物理拦截：生产代码提交必须且只能绑定一个变更单，"
            "为防止快照关联歧义已拒绝提交！"
        )
        return 1

    if not requires_change and card_match is None:
        print("❌ [auto-pm commit-msg] 直接做类生产代码的提交说明必须单独写一行“领卡占位: <卡号>”。")
        return 1

    try:
        from auto_pm.core.project_service import ProjectService

        bindings = _project_bindings(
            gov_root,
            list(ProjectService(str(gov_root)).list_projects()),
        )
        prod_project_ids = _production_project_ids(snapshot, bindings) if prod_files else ()
        closed_project_ids = tuple(
            sorted(
                {
                    _binding_for_staged_file(_normalise_git_path(path), bindings).project_id
                    for path in closed_chg_edits
                }
            )
        )
        project_ids = tuple(sorted(set(prod_project_ids) | set(closed_project_ids)))
        if len(project_ids) != 1:
            project_id_text = ", ".join(project_ids) or "无"
            raise StagedSnapshotError(f"暂存生产代码归属项目不唯一: {project_id_text}")
        matched_bindings = [
            binding for binding in bindings if binding.project_id == project_ids[0]
        ]
        if len(matched_bindings) != 1:
            raise StagedSnapshotError(f"项目 PID 映射不唯一: {project_ids[0]}")
        binding = matched_bindings[0]
    except Exception as exc:
        print(f"❌ [auto-pm commit-msg] 暂存生产代码的项目归属无法确认，已拒绝提交: {exc}")
        return 1

    if not chg_matches:
        return _enforce_staged_change_status(cand_root, gov_root, snapshot)

    chg_id = chg_matches[0]
    try:
        if cand_root.resolve() == gov_root.resolve():
            # 单根场景：校验暂存快照内的证据
            change_path = _validate_staged_change_evidence(
                cand_root, snapshot, binding, chg_id
            )
        else:
            # 双根场景（linked worktree）：以 control_root 的当前真源判卷（实施卡 §5.4）
            change_path = _validate_control_root_change_evidence(
                gov_root, binding, chg_id
            )
    except Exception as exc:
        print(
            "❌ [auto-pm commit-msg] 物理拦截：暂存快照的 CHG/PID/台账证据"
            f"不完整或不一致，为防止绕过门禁已拒绝提交: {exc}"
        )
        return 1

    # 检查变更单状态是否为合法执行态
    try:
        parser = ChgParser()
        cr = parser.parse(str(change_path))
        if cr.change_number != chg_id or cr.project_id != binding.project_id:
            print(
                "❌ [auto-pm commit-msg] 物理拦截：变更单解析结果与暂存快照的"
                " CHG/PID 关联不一致！"
            )
            return 1
        if closed_chg_edits and cr.status in _CLOSED_CHANGE_STATUSES:
            print(
                f"❌ [auto-pm commit-msg] 物理拦截：修改已关闭/已完成变更单须绑定处于执行态的新批准变更单，"
                f"不能沿用已关闭变更单 {chg_id}（当前状态 '{cr.status}'）！"
            )
            return 1
        if cr.status not in _VALID_CHANGE_STATUSES:
            print(
                f"❌ [auto-pm commit-msg] 物理拦截：关联变更单 {chg_id} 当前状态为 '{cr.status}'，"
                "尚未获得审批批准，严禁提交代码！"
            )
            return 1
        try:
            relative = change_path.resolve().relative_to(gov_root.resolve()).as_posix()
        except ValueError:
            relative = ""
        committed_blob = change_status_guard.git_blob(gov_root, "HEAD", relative) if relative else None
        verdict = change_status_guard.judge(
            recorded=change_status_guard.last_recorded_status(gov_root, chg_id, binding.project_id),
            file_status=str(cr.status),
            committed_status=(
                change_status_guard.status_of_bytes(committed_blob, relative) if committed_blob is not None else None
            ),
        )
        if not verdict.ok:
            print(f"❌ [auto-pm commit-msg] 物理拦截：关联变更单 {chg_id} 的状态没有流转依据，严禁提交代码！{verdict.note}")
            return 1
        if verdict.note:
            print(f"⚠️ [auto-pm commit-msg] {chg_id}：{verdict.note}")
    except Exception as exc:
        print(
            "❌ [auto-pm commit-msg] 物理拦截：解析关联变更单状态失败，"
            f"为防止绕过门禁已拒绝提交: {exc}"
        )
        return 1

    if _enforce_staged_change_status(cand_root, gov_root, snapshot) != 0:
        return 1

    print(f"✅ [auto-pm commit-msg] 生产代码与变更单 {chg_id} 强校验绑定通过！")
    return 0
