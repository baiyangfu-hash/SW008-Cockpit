"""读取工程 PM_SESSION 的规范基线并逐项核验共享库。"""

from __future__ import annotations

import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from auto_pm.domain.spec.core.vault import (
    SpecDocumentError,
    SpecVault,
    SpecVaultError,
    inspect_vault_document,
    read_vault_registry,
    resolve_spec_vault,
)
from auto_pm.utils.file_utils import StaleFileError, read_file_snapshot, write_file

log = logging.getLogger(__name__)
_SNAPSHOT_HEADING = re.compile(r"^##\s+(?:\d+\.\s*)?Spec\s+Snapshot\b", re.IGNORECASE)
_SPEC_ID_HEADERS = {"规范编号", "规范id", "spec_id", "规范项"}
_VERSION_HEADERS = {"版本号", "版本", "version"}


@dataclass(frozen=True)
class _SnapshotTable:
    rows: dict[str, int]
    versions: dict[str, str]
    version_column: int
    end: int


def _snapshot_table(lines: list[str]) -> _SnapshotTable:
    headings = [
        i for i, line in enumerate(lines) if _SNAPSHOT_HEADING.match(line.lstrip("\ufeff").strip())
    ]
    if len(headings) != 1:
        raise ValueError("PM_SESSION 缺少唯一的 Spec Snapshot 章节")
    start = headings[0] + 1
    end = next(
        (i for i in range(start, len(lines)) if re.match(r"^#{1,2}\s", lines[i].strip())),
        len(lines),
    )
    header = next((i for i in range(start, end) if lines[i].strip().startswith("|")), end)
    if header == end:
        raise ValueError("Spec Snapshot 缺少规范基线表")
    # split('|') 保留开头空单元格，写回时只替换版本所在的一格。
    columns = [c.strip().lower().replace(" ", "_") for c in lines[header].strip().split("|")]
    id_cols = [i for i, c in enumerate(columns) if any(key in c for key in _SPEC_ID_HEADERS)]
    ver_cols = [i for i, c in enumerate(columns) if any(key in c for key in _VERSION_HEADERS)]
    if len(id_cols) != 1 or len(ver_cols) != 1:
        raise ValueError("Spec Snapshot 缺少唯一的规范编号列或版本列")
    id_col, ver_col = id_cols[0], ver_cols[0]
    rows: dict[str, int] = {}
    versions: dict[str, str] = {}
    for i in range(header + 1, end):
        line = lines[i].strip()
        if not line.startswith("|"):
            break
        if re.fullmatch(r"[|:\s-]+", line):
            continue
        cells = line.split("|")
        if len(cells) <= max(id_col, ver_col) or not cells[id_col].strip():
            raise ValueError(f"Spec Snapshot 第 {i + 1} 行缺少规范编号或版本列")
        spec_id = cells[id_col].strip()
        if spec_id in rows:
            raise ValueError(f"Spec Snapshot 含重复规范编号 {spec_id}")
        rows[spec_id] = i
        versions[spec_id] = cells[ver_col].strip()
    if not rows:
        raise ValueError("Spec Snapshot 缺少工程记录的规范编号与版本")
    return _SnapshotTable(rows, versions, ver_col, end)


def parse_spec_snapshot(pm_session_path: str) -> dict[str, str]:
    """读取旧接口使用的规范编号、版本映射，无法解析时返回空映射。"""
    try:
        lines = Path(pm_session_path).read_text(encoding="utf-8-sig").splitlines()
        return _snapshot_table(lines).versions
    except (ValueError, OSError) as exc:
        log.debug("读取工程规范基线失败: %s", exc)
        return {}


def load_spec_registry(workspace_root: str) -> dict[str, str] | None:
    """兼容只需登记版本的调用方；内容核验须使用 check_project_snapshot。"""
    try:
        entries = read_vault_registry(resolve_spec_vault(Path(workspace_root)))["specs"]
    except SpecVaultError:
        return None
    return {
        spec_id: entry["version"]
        for spec_id, entry in entries.items()
        if isinstance(entry.get("version"), str)
    }


@dataclass(frozen=True)
class DriftItem:
    spec_id: str
    snapshot_version: str
    registry_version: str
    drift_level: str


def _version_parts(version: str) -> tuple[int, ...] | None:
    stripped = version.strip()
    if not re.fullmatch(r"[vV]?\d+(?:\.\d+)+", stripped):
        return None
    return tuple(int(number) for number in stripped.lstrip("Vv").split("."))


def _drift_level(current: tuple[int, ...], target: tuple[int, ...]) -> str:
    if current[0] != target[0]:
        return "major"
    if current[1] != target[1]:
        return "minor"
    return "patch"


def compare_versions(snapshot: dict[str, str], registry: dict[str, str]) -> list[DriftItem]:
    """返回可数值比较的漂移项。空结果本身不表示工程的规范检查通过。"""
    drifts = []
    for spec_id, version in snapshot.items():
        registered = registry.get(spec_id, "")
        current, target = _version_parts(version), _version_parts(registered)
        if current and target and current != target:
            drifts.append(DriftItem(spec_id, version, registered, _drift_level(current, target)))
    return drifts


@dataclass
class SnapshotCheck:
    spec_id: str
    snapshot_version: str
    status: str
    detail: str
    registry_version: str = ""
    document_version: str | None = None
    document_path: str = ""
    drift_level: str = ""


def _check_entry(
    vault: SpecVault, spec_id: str, version: str, entry: dict[str, Any] | None
) -> SnapshotCheck:
    if entry is None:
        return SnapshotCheck(spec_id, version, "missing_spec", "登记表中缺少该规范")
    registered = str(entry.get("version") or "")
    try:
        path, document_version = inspect_vault_document(vault, spec_id, entry)
    except SpecDocumentError as exc:
        return SnapshotCheck(
            spec_id, version, exc.status, str(exc), registered, exc.document_version
        )
    check = SnapshotCheck(
        spec_id,
        version,
        "passed",
        "规范基线与登记版本一致",
        registered,
        document_version,
        str(path),
    )
    current, target = _version_parts(version), _version_parts(registered)
    if current is None or target is None:
        check.status, check.detail = "unknown_version", "无法比较工程基线与登记版本"
    elif current != target:
        check.status, check.detail = "version_mismatch", "工程基线与规范库版本不符"
        check.drift_level = _drift_level(current, target)
    if document_version is None:
        check.detail += "（旧正文未单独声明版本，使用登记版本）"
    return check


@dataclass
class SnapshotResult:
    status: str
    detail: str = ""
    checks: list[SnapshotCheck] = field(default_factory=list)
    registry_path: str = ""
    updated: bool = False

    @property
    def drifts(self) -> list[DriftItem]:
        return [
            DriftItem(c.spec_id, c.snapshot_version, c.registry_version, c.drift_level)
            for c in self.checks
            if c.drift_level
        ]

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "drifts": [asdict(d) for d in self.drifts]}


def check_project_snapshot(
    workspace: Path, session: Path, *, apply: bool = False
) -> SnapshotResult:
    """核验所有工程引用；仅在明确采用、全部可核实且存在漂移时原子写入工程。"""
    try:
        mtime = session.stat().st_mtime
        content = session.read_text(encoding="utf-8")
        if session.stat().st_mtime != mtime:
            raise StaleFileError("读取时工程文件已改变，请重新核验")
    except (OSError, UnicodeError, StaleFileError) as exc:
        return SnapshotResult("unverified", f"无法读取工程文件 {session}：{exc}")
    try:
        lines = content.splitlines(keepends=True)
        table = _snapshot_table(lines)
    except ValueError as exc:
        return SnapshotResult("unverified", str(exc))

    vault: SpecVault | None = None
    registry = ""
    try:
        vault = resolve_spec_vault(workspace)
        registry = str(vault.registry_path)
        entries = read_vault_registry(vault)["specs"]
    except SpecVaultError as exc:
        status = "unreadable"
        if vault is not None and vault.status() == "unconfigured":
            status = "unconfigured"
        detail = "未配置规范库" if status == "unconfigured" else str(exc)
        checks = [SnapshotCheck(s, v, status, detail) for s, v in table.versions.items()]
        return SnapshotResult(status, detail, checks, registry)

    checks = [
        _check_entry(vault, spec_id, v, entries.get(spec_id))
        for spec_id, v in table.versions.items()
    ]
    statuses = {check.status for check in checks}
    if statuses == {"passed"}:
        status = "passed"
    elif statuses <= {"passed", "version_mismatch"}:
        status = "version_mismatch"
    else:
        status = "unverified"
    result = SnapshotResult(status, checks=checks, registry_path=registry)
    if apply and result.drifts and all(c.status == "passed" or c.drift_level for c in checks):
        try:
            vault.guard_write(session)
            _write_snapshot(session, lines, table, result.drifts, mtime, registry)
        except (OSError, StaleFileError, ValueError) as exc:
            result.status, result.detail = "unverified", f"未写入工程规范基线：{exc}"
        else:
            result.status, result.updated = "updated", True
    return result


def _write_snapshot(
    session: Path,
    lines: list[str],
    table: _SnapshotTable,
    drifts: list[DriftItem],
    mtime: float,
    source: str,
) -> None:
    history = ["\n", f"规范基线采用记录（{datetime.now():%Y-%m-%d}）\n"]
    for drift in drifts:
        if table.versions.get(drift.spec_id) != drift.snapshot_version:
            raise ValueError(f"{drift.spec_id} 的工程版本已改变")
        row = table.rows[drift.spec_id]
        cells = lines[row].split("|")
        cells[table.version_column] = cells[table.version_column].replace(
            drift.snapshot_version, drift.registry_version, 1
        )
        lines[row] = "|".join(cells)
        history.append(
            f"- {drift.spec_id}：{drift.snapshot_version} → {drift.registry_version}；依据 {source}\n"
        )
    history.append("\n")
    lines[table.end : table.end] = history
    write_file(str(session), "".join(lines), expected_mtime=mtime)


def update_spec_snapshot(pm_session_path: str, drifts: list[DriftItem]) -> bool:
    """按调用方给出的明确版本变更更新指定的基线表，保留其他章节。"""
    if not drifts:
        return False
    try:
        content, mtime = read_file_snapshot(pm_session_path)
        lines = content.splitlines(keepends=True)
        _write_snapshot(
            Path(pm_session_path),
            lines,
            _snapshot_table(lines),
            drifts,
            mtime,
            "调用方提供的规范版本",
        )
    except (OSError, StaleFileError, ValueError) as exc:
        log.warning("未能更新工程规范基线: %s", exc)
        return False
    return True


def ensure_spec_snapshot_section(
    pm_session_path: str,
    registry: dict[str, str],
    spec_ids: list[str] | None = None,
    snapshot_date: str | None = None,
) -> bool:
    """确保 PM_SESSION 中存在可解析的 Spec Snapshot 章节。

    仅在缺少章节时初始化。已记录的工程基线及历史通过显式版本采用操作维护。
    """
    if not registry:
        return False

    if not Path(pm_session_path).is_file():
        log.warning("PM_SESSION 文件不存在，无法补齐 Spec Snapshot: %s", pm_session_path)
        return False

    content, original_mtime = read_file_snapshot(pm_session_path)
    if not content:
        log.warning("读取 PM_SESSION 失败，无法补齐 Spec Snapshot: %s", pm_session_path)
        return False

    section = render_spec_snapshot_section(
        registry=registry,
        spec_ids=spec_ids,
        snapshot_date=snapshot_date,
    )
    if any(_SNAPSHOT_HEADING.match(line.strip()) for line in content.splitlines()):
        return False
    new_content = content.rstrip() + "\n\n" + section + "\n"

    try:
        write_file(pm_session_path, new_content, expected_mtime=original_mtime)
    except (OSError, StaleFileError) as e:
        log.warning("写入 Spec Snapshot 章节失败: %s (%s)", pm_session_path, e)
        return False

    log.info("Spec Snapshot 章节已补齐: %s", pm_session_path)
    return True


def render_spec_snapshot_section(
    registry: dict[str, str],
    spec_ids: list[str] | None = None,
    snapshot_date: str | None = None,
) -> str:
    """生成标准化的 Spec Snapshot Markdown 章节。"""
    date_text = snapshot_date or datetime.now().strftime("%Y-%m-%d")
    ordered_ids = _resolve_snapshot_spec_ids(registry, spec_ids)
    rows = "\n".join(
        f"| {spec_id} | {registry[spec_id]} | {date_text} | 基线版本锁定 |"
        for spec_id in ordered_ids
    )
    return (
        "## Spec Snapshot（初始化时锁定，供后续版本漂移检测）\n\n"
        "> 以下版本号在项目补齐时从 spec_registry.json 读取并填入。\n\n"
        "| 规范编号 | 版本号 | 记录日期 | 说明 |\n"
        "|---------|--------|---------|------|\n"
        f"{rows}"
    )


def _resolve_snapshot_spec_ids(
    registry: dict[str, str],
    spec_ids: list[str] | None,
) -> list[str]:
    if spec_ids:
        ordered = [spec_id for spec_id in spec_ids if spec_id in registry]
        if ordered:
            return ordered
    return sorted(registry)
