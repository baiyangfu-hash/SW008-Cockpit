"""One explicit CHG in the current cockpit. No global lookup, transitions or approval calls."""

from __future__ import annotations

import hashlib
import re
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import Any

from auto_pm.application.core.agent_onboard_service import _PERSONAL_HANDOFF_ID, _TEAM_HANDOFF_ID
from auto_pm.application.core.planning_change_service import planning_changes
from auto_pm.application.core.pm_facade_service import PmFacadeService
from auto_pm.application.core.project_specification import order_specification_status
from auto_pm.contracts.planning_workflow import ScopeApprovalStage
from auto_pm.domain.change.constants import IMPACT_SCOPES, STATUS_LABELS, ChangeRequest
from auto_pm.domain.change.document_contract import heading_pattern
from auto_pm.domain.change.file_locator import AmbiguousChangeNumberError, ChangeFileLocator
from auto_pm.domain.change.parser import ChgParser
from auto_pm.domain.change.path_resolver import scan_change_files, validate_change_number
from auto_pm.infrastructure.control_root_guard import require_safe_workspace_path
from auto_pm.infrastructure.personal_planning import personal_project_cabinet
from auto_pm.infrastructure.personal_workspace import personal_state_root
from auto_pm.infrastructure.utils.file_utils import read_file


class ChangeReviewError(ValueError):
    """Fixed, displayable refusal without paths or underlying exception text."""


def _catalog(
    handoff: dict[str, Any], project: str,
) -> tuple[Path, str, dict[str, list[Path]]]:
    # A team registry may still use a personal ledger. Never fall back to the
    # shared namesake when that private registration disappears.
    root = Path(handoff.get("control_root") or "")
    folder = Path(handoff.get("project_root") or "")
    if not root.is_absolute() or not folder.is_absolute() or not folder.is_relative_to(root):
        raise ChangeReviewError("变更来源未核验，请核对当前工程。")
    identity = handoff.get("binding_identity")
    if not project or project != handoff["project_id"] or not isinstance(identity, str) or not identity:
        raise ChangeReviewError("当前工程身份未核验，请重新选择工程。")
    slot = personal_state_root(root)
    team = _TEAM_HANDOFF_ID.fullmatch(identity)
    if slot and (_PERSONAL_HANDOFF_ID.fullmatch(identity) or (team and team[1] == "personal")):
        cabinet = personal_project_cabinet(slot, project)
        source = "个人变更柜"
    elif slot is None and team and team[1] == "workspace":
        cabinet = folder
        located = ChangeFileLocator(str(root), ChgParser()).get_project_path(project)
        if not located or Path(located) != cabinet:
            raise ChangeReviewError("共享变更目录与当前登记不符，来源未核验。")
        source = "工程共享目录"
    else:
        raise ChangeReviewError("变更来源未核验，请核对当前工程的原登记。")
    files: dict[str, list[Path]] = {}
    for raw in scan_change_files(str(cabinet)):
        path = require_safe_workspace_path(cabinet, raw, label="变更单")
        number = validate_change_number(path.stem)
        files.setdefault(number, []).append(path)
    return root, source, files


def _selection(identity: str, number: str, files: list[Path]) -> str:
    # An opaque list-row binding, not an authority or a proof of approved content.
    if len(files) != 1:
        return ""
    path = files[0]
    meta = path.stat()
    stamp = (identity, number, str(path), meta.st_dev, meta.st_ino, meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns)
    return hashlib.sha256(repr(stamp).encode()).hexdigest()


def _scope(root: Path, facade: PmFacadeService, change: ChangeRequest) -> dict[str, Any]:
    try:
        saved = facade.review_change_scope(change, control_root=root)
        if saved is None:
            return {"problem": "缺少可对应本单的范围卡，工单审批未核验。"}
        card = saved.card
        stage = {
            ScopeApprovalStage.AWAITING_REVIEW: "待本人审批",
            ScopeApprovalStage.RESUME_APPROVAL: "审批中断，待本人复核",
            ScopeApprovalStage.AUTHORIZED_AWAITING_WORK: "账本记有决定，交接待核",
            ScopeApprovalStage.HANDED_OFF: "已交接，执行及验收须另核",
        }[saved.approval_stage]
        verification, specs = order_specification_status(root, card.spec_sources, card.spec_content_sha256)
        spec_note = {
            "verified": "范围卡所列原文摘要已核验",
            "version_verified": "仅核对版本，原文摘要未核验",
        }.get(verification, "规范原文未核验，须补证")
        return {
            "request": card.request_id, "revision": saved.revision, "stage": stage,
            "submitted": saved.submitted_at,
            "paths": list(card.scope_paths), "risks": list(card.risks), "nonGoals": list(card.non_goals),
            "criteria": list(card.acceptance_criteria), "specNote": spec_note,
            "specs": [f"{s['spec_id']}  {s['version']}" for s in specs],
        }
    except (RuntimeError, OSError, sqlite3.Error, ValueError):
        return {"problem": "原请求、范围卡或审批证据存在歧义或无法读取，未核验。请核对原单。"}


def _review_status(change: ChangeRequest) -> str:
    """Check evidence before linking a card. Legacy section/table maps collapse duplicates."""
    raw = read_file(change.file_path)
    parser = ChgParser()
    section = change.sections.get("3", "")
    headings = [line.lstrip() for line in raw.splitlines() if line.lstrip().startswith("#")]

    def unique(number: str, level: int) -> bool:
        pattern = heading_pattern(number, levels=(level,))
        return sum(bool(re.match(pattern, line)) for line in headings) == 1

    if not section or not unique("3", 2) or parser._split_sections(raw).get("3") != section:
        raise ChangeReviewError("变更基本信息章节缺失、重复或已改变，未核验。")
    if not unique("3.0", 3):
        raise ChangeReviewError("编号与项目章节缺失或有歧义，未核验。")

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
    if fields["项目编号"] != [change.project_id] or fields["变更编号"] != [change.change_number]:
        raise ChangeReviewError("项目编号或变更编号缺失、位置不符或有歧义，未核验。")
    if not unique("3.4", 3) or fields["变更状态"] != [change.status]:
        return ""
    return fields["变更状态"][0]


def review_change(
    project: str, number: str, selection: str,
    current: Callable[[str], dict[str, Any]], facade: PmFacadeService,
) -> dict[str, Any]:
    handoff = current(project)
    root, source, files = _catalog(handoff, project)
    identity = handoff["binding_identity"]
    if not number and not selection:
        return {
            "project": project, "name": handoff["project_name"], "source": source,
            "rows": [{"number": key, "selection": _selection(identity, key, paths)}
                     for key, paths in sorted(files.items(), reverse=True)],
        }
    paths = files.get(number, [])
    if len(paths) > 1:
        raise ChangeReviewError("同一来源有多份同号变更，存在歧义。请核对原单。")
    if not selection or selection != _selection(identity, number, paths):
        raise ChangeReviewError("原选择或变更来源已失效，未核验。请刷新后重选。")

    path = paths[0]
    try:
        change = planning_changes(root).get_change_request(number, project_id=project)
    except AmbiguousChangeNumberError as exc:
        raise ChangeReviewError("单据与所选工程、来源或变更编号不符，未核验。") from exc
    if not change or Path(change.file_path) != path or (change.project_id, change.change_number) != (project, number):
        raise ChangeReviewError("单据与所选工程、来源或变更编号不符，未核验。")
    status = _review_status(change)
    scope = _scope(root, facade, change) if status else {"problem": "申请信息中的单据状态缺失、无效或有歧义，工单审批未核验。"}
    checked = current(project)
    _, _, latest = _catalog(checked, project)
    if _selection(checked["binding_identity"], number, latest.get(number, [])) != selection:
        raise ChangeReviewError("读取时工程或单据发生变化，未核验。请刷新后重选。")
    # An auto-generated drafting note is not the applicant's business reason.
    necessity = change.necessity
    if necessity == "PlanningDraft 需生成可审查的真实 CHG 草稿。":
        necessity = "原单仅有系统制单说明，业务理由待核对。"
    return {
        "number": number, "status": STATUS_LABELS.get(status, "未核验"),
        "background": change.background, "necessity": necessity,
        "impact": [IMPACT_SCOPES.get(key, "未核验") for key in change.impact_scope], "date": change.apply_date,
        "risk": change.risk_level, "mitigation": change.mitigation,
        "scope": scope,
    }
