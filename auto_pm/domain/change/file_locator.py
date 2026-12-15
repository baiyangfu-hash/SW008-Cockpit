"""PLC-HMI 概念映射：SFB 库函数（文件定位器（查找项目中的变更单文件））

像 PLC 的 SFB/SFC 系统函数，被 FB 功能块（application/*_facade.py）调用，
不直接暴露给 HMI 画面。

--- 原始注释 ---

变更单文件路径定位器（M3-Iter2 从 ChangeService 拆分）

负责：
- 项目路径解析（_get_project_path）
- 变更编号生成（_generate_change_number）
- 变更单文件路径计算（_get_change_file_path）
- 跨项目变更单文件查找（_find_change_file）
- 全工作空间变更单扫描（_scan_all_change_files）

ChangeService 通过组合方式使用本模块，保持向后兼容。

M3-Iter6：路径常量统一到 auto_pm.core.paths，消除硬编码。
V0.2.1-P1-6：find_change_file/scan_all_change_files 改为递归识别项目目录，
              避免找到非项目目录（如 0100_PLC自动化/00_项目管理/）下的残留文件。
"""

from __future__ import annotations

import datetime
import json
import logging
import os
import re
from collections import Counter
from pathlib import Path

from auto_pm.change.path_resolver import (
    extract_domain_from_change_number,
    find_ledger_file,
    monitoring_dir_name,
    scan_change_files,
)
from auto_pm.core.paths import CHANGE_REQUESTS_PATH
from auto_pm.domain.change.document_contract import heading_pattern
from auto_pm.domain.change.parser import ChgParser
from auto_pm.domain.models import ChangeRequest, ChangeSummary
from auto_pm.utils.file_utils import read_file

log = logging.getLogger(__name__)


class AmbiguousChangeNumberError(ValueError):
    """项目、变更编号或来源不唯一，无法确认目标单据。"""


def verified_change_status(change: ChangeRequest) -> str:
    """Require explicit identity, then return the review status (empty if unverified)."""
    raw = read_file(change.file_path)
    parser = ChgParser()
    section = change.sections.get("3", "")
    headings = [line.lstrip() for line in raw.splitlines() if line.lstrip().startswith("#")]

    def unique(number: str, level: int) -> bool:
        pattern = heading_pattern(number, levels=(level,))
        return sum(bool(re.match(pattern, line)) for line in headings) == 1

    if not section or not unique("3", 2) or parser._split_sections(raw).get("3") != section:
        raise AmbiguousChangeNumberError("变更基本信息章节缺失、重复或已改变，未核验。")
    if not unique("3.0", 3):
        raise AmbiguousChangeNumberError("编号与项目章节缺失或有歧义，未核验。")

    # A field anywhere else in §3 cannot substitute for, or contradict, the required row.
    fields: dict[str, list[str]] = {"项目编号": [], "变更编号": [], "变更状态": []}
    part = ""
    for line in section.splitlines():
        line = line.strip()
        if line.startswith("#"):
            if not line.startswith("###"):
                break
            part = next(
                (key for key in ("3.0", "3.4") if re.match(heading_pattern(key, levels=(3,)) + r"(?!\.\d)", line)),
                "",
            )
        if not line.startswith("|"):
            continue
        cells = line[1:].removesuffix("|").split("|")
        label = cells[0].replace("**", "").strip()
        if label not in fields:
            continue
        # Keep invalid and misplaced rows in the count, including empty duplicates.
        value = ""
        if len(cells) == 2:
            if label == "变更状态" and part == "3.4":
                value = parser._read_explicit_status(line)
            elif label != "变更状态" and part == "3.0":
                value = parser._parse_table(line).get(label, "")
        fields[label].append(value)
    # Do not accept an additional identity declaration elsewhere in the document.
    for label in ("项目编号", "变更编号"):
        if len(re.findall(rf"^[ \t]*\|[ \t]*(?:\*\*)?{label}(?:\*\*)?[ \t]*\|", raw, re.MULTILINE)) != 1:
            raise AmbiguousChangeNumberError("项目编号或变更编号必须唯一，未核验。")
    if fields["项目编号"] != [change.project_id] or fields["变更编号"] != [change.change_number]:
        raise AmbiguousChangeNumberError("项目编号或变更编号缺失、位置不符或有歧义，未核验。")
    if not unique("3.4", 3) or fields["变更状态"] != [change.status]:
        return ""
    return fields["变更状态"][0]


class ChangeFileLocator:
    """变更单文件路径定位器

    CHG-SCPT-2026-146: 5大过程组统一路径，破坏性切换后不再区分 PLC / Python。
    封装变更单文件的路径约定（04_监控/01_变更管理/）和查找逻辑。
    """

    # 变更单搜索路径（直接拼接 CHG-{domain}/{change_number}.md 的基础路径，含 01_变更单）
    # CHG-SCPT-2026-146: 5大过程组统一路径，破坏性切换后单路径
    # 注：path_resolver._CHANGE_SEARCH_PATHS 用 CHANGE_SCAN_PATH（不含 01_变更单）做递归扫描；
    #     此处需要含 01_变更单 的完整路径以直接定位文件
    CHANGE_FILE_SEARCH_PATHS = [
        os.path.join(*CHANGE_REQUESTS_PATH),
        os.path.join("11_监控", "01_变更管理", "01_变更单"),
        os.path.join("00_项目管理", "01_变更管理", "01_变更单"),
    ]

    def __init__(self, workspace_root: str, parser: ChgParser) -> None:
        self.workspace_root = workspace_root
        self._parser = parser

    def get_project_path(self, project_id: str) -> str | None:
        """根据项目编号获取项目路径

        项目目录命名约定为 ``{project_id}_{project_name}``（见 cmd_create），
        因此优先按 ``{project_id}_`` 前缀匹配；同时保留精确匹配以向后兼容。

        V0.2.1-P2-3: 递归搜索工作空间子目录。项目可能创建在技术栈子目录下
        （如 0100_PLC自动化/ 或 01_Project自动化项目管理/Python自动化项目总库/02_在研项目/），
        仅搜索 workspace_root 一层会找不到这些项目。
        """
        # 0. Check if workspace root itself matches the project_id (e.g. running in auto-pm own workspace root)
        try:
            # Check if PM_SESSION_*.md exists in workspace_root and matches project_id
            for entry in os.listdir(self.workspace_root):
                if entry.startswith("PM_SESSION_") and entry.endswith(".md"):
                    pid = entry[len("PM_SESSION_"):-len(".md")]
                    if pid == project_id:
                        return self.workspace_root
            # Or if .copier-answers.yml in workspace_root has project_id
            answers_path = os.path.join(self.workspace_root, ".copier-answers.yml")
            if os.path.isfile(answers_path):
                import yaml
                with open(answers_path, encoding="utf-8") as f:
                    answers = yaml.safe_load(f) or {}
                if answers.get("project_id") == project_id:
                    return self.workspace_root
        except Exception:
            pass

        # 1. 精确匹配（向后兼容：目录名 == project_id）
        candidate = os.path.join(self.workspace_root, project_id)
        if os.path.isdir(candidate):
            return candidate

        if not os.path.isdir(self.workspace_root):
            return None

        prefix = project_id + "_"

        # 2. 工作空间根目录直接匹配
        try:
            for name in os.listdir(self.workspace_root):
                full_path = os.path.join(self.workspace_root, name)
                if (name == project_id or name.startswith(prefix)) and os.path.isdir(full_path):
                    return full_path
        except OSError:
            pass

        # V0.2.1-P2-3: 3. 递归搜索子目录（项目可能在技术栈子目录下）
        return self._recursive_find_project_dir(
            self.workspace_root, project_id, prefix, depth=0, max_depth=4
        )

    def _recursive_find_project_dir(
        self,
        current_dir: str,
        project_id: str,
        prefix: str,
        depth: int,
        max_depth: int,
    ) -> str | None:
        """递归搜索项目目录

        策略：
        1. 遍历当前目录的子目录
        2. 若子目录名匹配 project_id 或前缀，返回该目录
        3. 若子目录不是项目目录，递归搜索
        4. 若子目录是项目目录（但不匹配），跳过（不递归进入其他项目）
        """
        if depth > max_depth:
            return None

        try:
            entries = os.listdir(current_dir)
        except OSError:
            return None

        # 跳过隐藏目录和 Python 缓存目录
        filtered = [
            e for e in entries
            if not e.startswith(".") and not e.startswith("__")
        ]

        for entry in filtered:
            entry_path = os.path.join(current_dir, entry)
            if not os.path.isdir(entry_path):
                continue

            # 检查是否是目标项目目录
            if entry == project_id or entry.startswith(prefix):
                return entry_path

            # 若不是项目目录，递归搜索
            # 使用与 ProjectScanner 相同的标志判断是否为项目目录
            if not self._is_project_dir(entry_path):
                result = self._recursive_find_project_dir(
                    entry_path, project_id, prefix, depth + 1, max_depth
                )
                if result:
                    return result

        return None

    def generate_change_number(self, project_path: str, domain: str) -> str:
        """生成变更编号 CHG-{DOMAIN}-{YYYY}-{XXX}

        扫描已有变更单，确定下一个序号
        """
        year = str(datetime.date.today().year)
        change_files = scan_change_files(project_path)

        # 找出同领域同年的最大序号
        max_seq = 0
        prefix = f"CHG-{domain}-{year}-"
        for cf in change_files:
            basename = os.path.splitext(os.path.basename(cf))[0]
            if basename.startswith(prefix):
                seq_str = basename[len(prefix):]
                try:
                    seq = int(seq_str)
                    max_seq = max(max_seq, seq)
                except ValueError:
                    pass

        # 同步检查台帐中已记录的最大序号（防止文件删除后编号回退）
        # 注意：必须解析台帐表格的"变更编号"列，而非全文正则匹配，
        # 否则描述列中的 CHG 编号引用（如"原 CHG-PLC-2026-006"）会被误判为有效条目
        ledger_path = find_ledger_file(project_path)
        if ledger_path:
            ledger_content = read_file(ledger_path)
            if ledger_content:
                for line in ledger_content.splitlines():
                    line = line.strip()
                    if not line.startswith("|"):
                        continue
                    cells = [c.strip() for c in line.split("|")]
                    if len(cells) < 3:
                        continue
                    # 第2列是"变更编号"列（首列 | 后是空字符串，所以 cells[2] 是序号后的变更编号）
                    # 跳过表头和分隔行
                    cn_cell = cells[2]
                    if "变更编号" in cn_cell or cn_cell.startswith("---"):
                        continue
                    # 跳过标记为缺失的条目
                    if "缺失" in cn_cell:
                        continue
                    for match in re.finditer(rf"{re.escape(prefix)}(\d+)", cn_cell):
                        seq = int(match.group(1))
                        max_seq = max(max_seq, seq)

        next_seq = max_seq + 1
        result = f"CHG-{domain}-{year}-{next_seq:03d}"
        log.debug("生成变更编号: %s (已有同领域最大序号=%d)", result, max_seq)
        return result

    def get_change_file_path(self, project_path: str, change_number: str) -> str:
        """根据变更编号获取文件路径

        按优先级搜索多套目录约定（PLC / Python），命中已有目录返回，
        未命中时使用 PLC 约定路径（默认创建路径）。

        格式: {搜索路径}/CHG-{DOMAIN}/CHG-{DOMAIN}-{YYYY}-{XXX}.md
        """
        domain = extract_domain_from_change_number(change_number)
        # 优先匹配已有目录
        for rel_path in self.CHANGE_FILE_SEARCH_PATHS:
            base_dir = os.path.join(project_path, rel_path, f"CHG-{domain}")
            if os.path.isdir(base_dir):
                return os.path.join(base_dir, f"{change_number}.md")
        # 未匹配已有目录 → 使用5大过程组统一路径（默认创建路径）
        # CHG-SCPT-2026-146: 统一路径 04_监控/01_变更管理/01_变更单/
        # 只有 11_监控 的旧布局项目建在 11_监控 下，不多造一个 04_监控（TD-SW008-186）
        return os.path.join(
            project_path,
            monitoring_dir_name(project_path),
            *CHANGE_REQUESTS_PATH[1:],
            f"CHG-{domain}",
            f"{change_number}.md",
        )

    def find_change_file(
        self,
        change_number: str,
        project_id: str | None = None,
        require_unique: bool = False,
    ) -> str | None:
        """根据变更编号查找文件

        递归遍历工作空间下的项目目录，按 PLC / Python 两套路径约定搜索。

        识别项目目录的标志（与 ProjectScanner 对齐）：
        - .copier-answers.yml
        - .plc.json
        - PM_SESSION_*.md

        非项目目录（如 0100_PLC自动化/00_项目管理/）会被跳过，
        避免找到残留的空变更单文件。

        Args:
            change_number: 变更单编号
            project_id: 项目编号（可选）。提供时只在该项目目录内搜索，避免跨项目单号
                       冲突时返回错误项目的文件（TD-A04）；项目定位失败或项目内没有该单
                       都返回 None，不再回退到全工作空间（M3-CHGUNIQ）。未提供时仍递归
                       全工作空间搜索并返回第一个匹配（向后兼容）。
            require_unique: 写操作用。未提供 project_id 且同号单在多个项目里都有时，抛
                       ``AmbiguousChangeNumberError`` 并列出候选，不再碰巧改到先遍历到的那个
                       项目的单子（TD-SW008-176）。
        """
        domain = extract_domain_from_change_number(change_number)
        if not domain:
            log.warning("查找变更单: 无法从编号提取领域 %s", change_number)
            return None

        if not os.path.isdir(self.workspace_root):
            log.warning("查找变更单: 工作空间目录不存在 %s", self.workspace_root)
            return None

        # TD-A04：提供 project_id 时只在该项目目录内搜索；找不到不回退（M3-CHGUNIQ），
        # 否则会把别的项目的同号变更单当成本项目的来读写
        if project_id:
            project_path = self.get_project_path(project_id)
            if not project_path:
                log.warning("查找变更单: project_id=%s 未定位到项目目录", project_id)
                return None
            result = self._find_change_in_project(
                project_path, change_number, domain, require_unique=require_unique
            )
            if not result:
                log.debug(
                    "查找变更单: project_id=%s 的项目目录内没有变更单 %s", project_id, change_number
                )
            return result

        if require_unique:
            matches: list[str] = []
            self._recursive_find_all(self.workspace_root, change_number, domain, 0, 5, matches)
            if len(matches) > 1:
                listed = "；".join(matches)
                raise AmbiguousChangeNumberError(
                    f"变更单号 {change_number} 在 {len(matches)} 个项目里都有，请用 --pid 指定项目。候选: {listed}"
                )
            return matches[0] if matches else None

        # 递归遍历工作空间，只在项目目录内搜索变更单文件（向后兼容）
        return self._recursive_find_change_file(
            self.workspace_root, change_number, domain, depth=0, max_depth=5
        )

    def _find_change_in_project(
        self,
        project_path: str,
        change_number: str,
        domain: str,
        *,
        require_unique: bool = False,
    ) -> str | None:
        """在指定项目目录内按 PLC/Python 两套路径约定搜索变更单文件

        TD-A04 修复新增：提供 project_id 时走此方法，避免递归全工作空间。
        WBS-12：当 require_unique=True 且同项目内多套目录布局都命中同一编号时拒绝，避免静默择一。
        """
        matches: list[str] = []
        seen: set[str] = set()
        for rel_path in self.CHANGE_FILE_SEARCH_PATHS:
            candidate = os.path.join(
                project_path, rel_path, f"CHG-{domain}", f"{change_number}.md"
            )
            if os.path.isfile(candidate):
                key = os.path.normcase(os.path.realpath(candidate))
                if key not in seen:
                    seen.add(key)
                    matches.append(candidate)
        if require_unique and len(matches) > 1:
            listed = "；".join(matches)
            raise AmbiguousChangeNumberError(
                f"变更单号 {change_number} 在同一项目的 {len(matches)} 处目录布局中均存在，"
                f"请先核对重复文件。候选: {listed}"
            )
        return matches[0] if matches else None

    def read_owned_file(
        self, file_path: str, change_number: str, project_id: str | None,
    ) -> ChangeRequest:
        """Cross-check explicit document identity against the requested key and the cabinet."""
        try:
            parsed: ChangeRequest = self._parser.parse(file_path)
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise AmbiguousChangeNumberError(
                f"变更单 {change_number} 无法解析以核实工程归属，已拒绝操作: {file_path}"
            ) from exc

        if not parsed.file_path:
            raise AmbiguousChangeNumberError("无法读取变更单，归属未核实。")
        if parsed.change_number != change_number or Path(file_path).stem != change_number:
            raise AmbiguousChangeNumberError("变更单文件名、请求与正文中的变更编号不一致，已拒绝操作。")
        verified_change_status(parsed)
        file_pid = parsed.project_id
        dir_pid = self.resolve_project_id_for_path(file_path)

        if dir_pid is None:
            raise AmbiguousChangeNumberError(
                f"变更单 {change_number} 的所在工程目录归属未核实，已拒绝操作: {file_path}"
            )
        if file_pid in {"", "待补充", "待填写", "-", "—"}:
            raise AmbiguousChangeNumberError(
                f"变更单 {change_number} 文件缺少有效项目编号，归属未核实，已拒绝操作: {file_path}"
            )
        if dir_pid != file_pid:
            raise AmbiguousChangeNumberError(
                f"变更单 {change_number} 文件声明的项目编号（{file_pid}）与所在工程归属（{dir_pid}）不一致，已拒绝操作。"
            )
        if project_id and dir_pid != project_id:
            raise AmbiguousChangeNumberError(
                f"变更单 {change_number} 定位结果（{dir_pid}）与指定项目（{project_id}）不一致，已拒绝操作。"
            )
        return parsed

    def verified_summaries(self, folder: str, project_id: str | None = None) -> list[ChangeSummary]:
        """Only list unambiguous documents in this cabinet, without trusting inferred fields."""
        paths = scan_change_files(folder)
        counts = Counter(Path(path).stem for path in paths)
        summaries: list[ChangeSummary] = []
        for path in paths:
            number = Path(path).stem
            try:
                if counts[number] != 1:
                    raise AmbiguousChangeNumberError("工程内变更编号重复")
                change = self.read_owned_file(path, number, project_id)
                summaries.append(self._parser.to_summary(change))
            except (OSError, ValueError) as exc:
                log.warning("变更单 %s 归属未核实，未列入已核实列表：%s", number, exc)
        return summaries

    def resolve_project_id_for_path(self, file_path: str) -> str | None:
        """解析变更单文件路径所属且经核实的项目编号；无法核实时返回 None。"""
        try:
            root = Path(self.workspace_root).resolve()
            current = Path(file_path).resolve().parent
        except OSError:
            return None

        while current == root or root in current.parents:
            if self._is_project_dir(str(current)):
                return self._project_id_from_dir(current)
            if current == root:
                break
            parent = current.parent
            if parent == current:
                break
            current = parent
        return None

    @staticmethod
    def _project_id_from_dir(project_dir: Path) -> str | None:
        answers_path = project_dir / ".copier-answers.yml"
        if answers_path.is_file():
            try:
                import yaml

                with open(answers_path, encoding="utf-8") as handle:
                    answers = yaml.safe_load(handle) or {}
                if isinstance(answers, dict):
                    raw = answers.get("project_id")
                    if isinstance(raw, str) and raw.strip():
                        return raw.strip()
            except (OSError, ValueError):
                pass

        try:
            session_ids = sorted(
                entry[len("PM_SESSION_") : -len(".md")].strip()
                for entry in os.listdir(project_dir)
                if entry.startswith("PM_SESSION_") and entry.endswith(".md")
            )
            non_empty = [pid for pid in session_ids if pid]
            if len(non_empty) == 1:
                return non_empty[0]
            if len(non_empty) > 1:
                return None
        except OSError:
            pass

        plc_path = project_dir / ".plc.json"
        if plc_path.is_file():
            try:
                plc_data = json.loads(plc_path.read_text(encoding="utf-8"))
                if isinstance(plc_data, dict):
                    raw = plc_data.get("project_id")
                    if isinstance(raw, str) and raw.strip():
                        return raw.strip()
            except (OSError, UnicodeDecodeError, ValueError):
                pass

        match = re.match(r"^([A-Z][A-Z0-9]*-\d{4}-\d{3,})(?:_|$)", project_dir.name)
        return match.group(1) if match else None

    def _is_project_dir(self, dir_path: str) -> bool:
        """判断目录是否为项目目录（与 ProjectScanner 标志对齐）

        项目目录标志：
        - .copier-answers.yml（Copier 模板生成的项目）
        - .plc.json（PLC 项目）
        - PM_SESSION_*.md（PM 会话记录）
        """
        if os.path.isfile(os.path.join(dir_path, ".copier-answers.yml")):
            return True
        if os.path.isfile(os.path.join(dir_path, ".plc.json")):
            return True
        try:
            for entry in os.listdir(dir_path):
                if entry.startswith("PM_SESSION_") and entry.endswith(".md"):
                    return True
        except OSError:
            pass
        return False

    def _recursive_find_all(
        self,
        current_dir: str,
        change_number: str,
        domain: str,
        depth: int,
        max_depth: int,
        matches: list[str],
    ) -> None:
        """与 ``_recursive_find_change_file`` 同一套遍历规则，但收集全部命中（每个项目目录至多一个）。"""
        if depth > max_depth:
            return
        try:
            entries = sorted(os.listdir(current_dir))
        except OSError:
            return
        if self._is_project_dir(current_dir):
            found = self._find_change_in_project(
                current_dir, change_number, domain, require_unique=True
            )
            if found:
                matches.append(found)
            return
        for entry in entries:
            if entry.startswith(".") or entry.startswith("__"):
                continue
            entry_path = os.path.join(current_dir, entry)
            if os.path.isdir(entry_path):
                self._recursive_find_all(entry_path, change_number, domain, depth + 1, max_depth, matches)

    def _recursive_find_change_file(
        self,
        current_dir: str,
        change_number: str,
        domain: str,
        depth: int,
        max_depth: int,
    ) -> str | None:
        """递归查找变更单文件

        策略：
        1. 进入目录后先判断是否为项目目录
        2. 若是项目目录，按 PLC/Python 两套路径约定搜索变更单文件
        3. 若不是项目目录，继续递归子目录
        """
        if depth > max_depth:
            return None

        try:
            entries = os.listdir(current_dir)
        except OSError:
            return None

        # 跳过隐藏目录和 Python 缓存目录
        filtered_entries = [
            e for e in entries
            if not e.startswith(".") and not e.startswith("__")
        ]

        # 若是项目目录，按路径约定搜索变更单文件
        if self._is_project_dir(current_dir):
            for rel_path in self.CHANGE_FILE_SEARCH_PATHS:
                candidate = os.path.join(
                    current_dir,
                    rel_path,
                    f"CHG-{domain}",
                    f"{change_number}.md",
                )
                if os.path.isfile(candidate):
                    return candidate
            # 项目目录内不再递归（变更单应放在项目根的标准路径下）
            return None

        # 非项目目录：递归子目录
        for entry in filtered_entries:
            entry_path = os.path.join(current_dir, entry)
            if not os.path.isdir(entry_path):
                continue
            result = self._recursive_find_change_file(
                entry_path, change_number, domain, depth + 1, max_depth
            )
            if result:
                return result

        return None

    def scan_all_change_files(self) -> list[ChangeSummary]:
        """扫描工作空间所有项目的变更单文件（无 DB 时的回退路径）

        递归遍历 workspace_root，只在项目目录内调用 scan_change_files
        解析所有 CHG-*.md 文件并转换为 ChangeSummary。

        V0.2.1-P1-6：改为递归识别项目目录，避免扫描非项目目录
        （如 0100_PLC自动化/00_项目管理/）下的残留文件。
        """
        summaries: list[ChangeSummary] = []
        if not os.path.isdir(self.workspace_root):
            return summaries

        self._recursive_scan_projects(self.workspace_root, summaries, depth=0, max_depth=5)
        return summaries

    def _recursive_scan_projects(
        self,
        current_dir: str,
        summaries: list[ChangeSummary],
        depth: int,
        max_depth: int,
    ) -> None:
        """递归扫描项目目录，收集变更单摘要"""
        if depth > max_depth:
            return

        try:
            entries = os.listdir(current_dir)
        except OSError:
            return

        filtered_entries = [
            e for e in entries
            if not e.startswith(".") and not e.startswith("__")
        ]

        # 若是项目目录，扫描其变更单文件
        if self._is_project_dir(current_dir):
            summaries.extend(self.verified_summaries(current_dir))
            # 项目目录内不再递归
            return

        # 非项目目录：递归子目录
        for entry in filtered_entries:
            entry_path = os.path.join(current_dir, entry)
            if not os.path.isdir(entry_path):
                continue
            self._recursive_scan_projects(entry_path, summaries, depth + 1, max_depth)
