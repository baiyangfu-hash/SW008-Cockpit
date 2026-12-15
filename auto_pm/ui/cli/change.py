"""PLC-HMI 概念映射：CLI 命令行入口（变更命令组（create/list/show/edit/delete））

像 PLC 的调试终端/工程师站，通过命令行直接操作功能块。
不经过 HMI 画面，直接调用 FB 或 SFB。

--- 原始注释 ---

change 子命令组 - 变更单 CRUD + 状态流转

Commands:
    list <PID>                          列出项目变更单
    show <CHG-NUM>                      查看变更单详情
    create --pid --domain ...           创建变更单
    transition <CHG-NUM> --to <STATUS>  状态流转
    edit <CHG-NUM> --background ...     编辑变更单字段
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import click
from rich.console import Console
from rich.table import Table

from auto_pm.app_context import AppContext
from auto_pm.application.core.planning_change_service import planning_changes
from auto_pm.change.change_service import ChangeService, missing_process_scope, process_scope_dirs
from auto_pm.change.constants import (
    ALL_STATUSES,
    APPROVING_STATUSES,
    BUSINESS_NATURES,
    DOMAINS,
    IMPACT_SCOPES,
    STATUS_LABELS,
    URGENCY_LEVELS,
)
from auto_pm.change.file_locator import AmbiguousChangeNumberError
from auto_pm.change.track_classifier import ChangeTrack, ChangeTrackClassifier
from auto_pm.infrastructure.personal_planning import change_ledger_directory
from auto_pm.infrastructure.personal_workspace import personal_state_root
from auto_pm.models import ChangeRequest
from auto_pm.ui.cli.approval_pin import refuse_agent_approval, require_approval_pin
from auto_pm.ui.cli.caller_path import CallerPath
from auto_pm.ui.cli.runtime_identity_guard import (
    require_runtime_identity,
    require_runtime_identity_for_change,
)

console = Console()

# click.Choice 选项（从规范常量动态生成）
_DOMAIN_CHOICES = list(DOMAINS.keys())
_NATURE_CHOICES = list(BUSINESS_NATURES.keys())
_SCOPE_CHOICES = list(IMPACT_SCOPES.keys())
_URGENCY_CHOICES = list(URGENCY_LEVELS.keys())
_STATUS_CHOICES = sorted(ALL_STATUSES)


# ════════════════════════════════════════════════════════════
#  M3.5-6: Markdown 表格解析辅助函数（供 cmd_show 渲染 §6/§8/§9/§10）
# ════════════════════════════════════════════════════════════

def _parse_md_table(text: str) -> tuple[list[str], list[list[str]]]:
    """解析 Markdown 表格为表头+数据行

    Args:
        text: 包含 Markdown 表格的文本（可含非表格行）

    Returns:
        (header_cells, data_rows) — 表头单元格列表 + 数据行列表
        无表格时返回 ([], [])
    """
    header: list[str] = []
    rows: list[list[str]] = []
    seen_header = False

    for line in text.split("\n"):
        line = line.strip()
        if not line.startswith("|"):
            continue
        # 跳过分隔行（|---|---|）
        if re.match(r"^\|[\s\-:|]+\|$", line):
            continue
        # 按 | 分割，去除首尾空单元格
        cells = [c.strip() for c in line.split("|")]
        if cells and cells[0] == "":
            cells = cells[1:]
        if cells and cells[-1] == "":
            cells = cells[:-1]
        if not cells:
            continue
        if not seen_header:
            header = cells
            seen_header = True
        else:
            rows.append(cells)

    return header, rows


def _extract_subsection(section_text: str, sub_num: str) -> str:
    """从章节文本中提取子章节（如 §8.1、§10.3）

    Args:
        section_text: 章节正文（如 cr.sections["8"]）
        sub_num: 子章节号（如 "8.1"）

    Returns:
        子章节文本（含标题行），未找到返回空字符串
    """
    pattern = re.compile(
        rf"###\s*{re.escape(sub_num)}\s*[.、：:]*(.*?)(?=\n###|\n##|\Z)",
        re.DOTALL,
    )
    match = pattern.search(section_text)
    return match.group(0) if match else ""


def _truncate(text: str, max_len: int = 60) -> str:
    """截断长文本，保留可读性"""
    text = text.strip()
    if len(text) <= max_len:
        return text
    return text[:max_len - 3] + "..."


# ════════════════════════════════════════════════════════════
#  §6/§8/§9/§10 显示函数
# ════════════════════════════════════════════════════════════

def _display_section_6(cr: ChangeRequest) -> None:
    """显示 §6 变更影响分析"""
    section = cr.sections.get("6", "")
    if not section:
        return

    # 判断是否有实质内容
    has_constraint = bool(cr.constraint_impacts)
    has_domain = any(info.get("affected") for info in cr.domain_impacts.values())
    has_propagation = bool(cr.propagation_chain) or bool(cr.related_changes)
    has_risk = bool(cr.risk_level) or bool(cr.mitigation)
    if not (has_constraint or has_domain or has_propagation or has_risk):
        return

    console.print()
    console.print("[bold cyan]═══ §6 变更影响分析 ═══[/bold cyan]")

    # §6.1 项目约束影响
    if has_constraint:
        s61 = _extract_subsection(section, "6.1")
        if s61:
            header, rows = _parse_md_table(s61)
            if header and rows:
                table = Table(title="§6.1 项目约束影响（PMBOK五大约束）", show_lines=False)
                for h in header:
                    table.add_column(_truncate(h, 20), style="white", no_wrap=False)
                for row in rows:
                    # 补齐列数
                    while len(row) < len(header):
                        row.append("")
                    table.add_row(*[_truncate(c, 50) for c in row[:len(header)]])
                console.print(table)

    # §6.1 风险评估（独立于约束表，CLI edit 可单独设置）
    if has_risk:
        if cr.risk_level:
            risk_labels = {"none": "无", "low": "低", "medium": "中", "high": "高"}
            console.print(f"  [cyan]风险等级:[/cyan] {risk_labels.get(cr.risk_level, cr.risk_level)}")
        if cr.mitigation:
            console.print(f"  [cyan]缓解措施:[/cyan] {_truncate(cr.mitigation, 100)}")

    # §6.2 技术领域影响
    if has_domain:
        s62 = _extract_subsection(section, "6.2")
        if s62:
            header, rows = _parse_md_table(s62)
            if header and rows:
                table = Table(title="§6.2 技术领域影响", show_lines=False)
                for h in header:
                    table.add_column(_truncate(h, 20), style="white", no_wrap=False)
                for row in rows:
                    while len(row) < len(header):
                        row.append("")
                    table.add_row(*[_truncate(c, 50) for c in row[:len(header)]])
                console.print(table)

    # §6.3 变更传播链
    if has_propagation:
        console.print()
        console.print("[bold]§6.3 变更传播链:[/bold]")
        if cr.propagation_chain:
            console.print(f"  [dim]{cr.propagation_chain}[/dim]")
        if cr.related_changes:
            console.print(f"  [cyan]关联变更单:[/cyan] {', '.join(cr.related_changes)}")


def _display_section_8(cr: ChangeRequest) -> None:
    """显示 §8 变更审批"""
    section = cr.sections.get("8", "")
    if not section:
        return

    # §8.1 审批流程
    s81 = _extract_subsection(section, "8.1")
    if s81:
        header, rows = _parse_md_table(s81)
        if header and rows:
            console.print()
            console.print("[bold cyan]═══ §8 变更审批 ═══[/bold cyan]")
            table = Table(title="§8.1 审批流程", show_lines=False)
            for h in header:
                table.add_column(_truncate(h, 15), style="white", no_wrap=False)
            for row in rows:
                while len(row) < len(header):
                    row.append("")
                table.add_row(*[_truncate(c, 50) for c in row[:len(header)]])
            console.print(table)

    # §8.2 审批结论
    s82 = _extract_subsection(section, "8.2")
    if s82:
        header, rows = _parse_md_table(s82)
        if rows:
            for row in rows:
                cells = [c for c in row if c]
                if cells:
                    console.print(f"  [cyan]审批结论:[/cyan] {_truncate(' | '.join(cells), 120)}")


def _display_section_9(cr: ChangeRequest) -> None:
    """显示 §9 变更实施记录"""
    section = cr.sections.get("9", "")
    if not section:
        return

    header, rows = _parse_md_table(section)
    if not header or not rows:
        return

    console.print()
    console.print("[bold cyan]═══ §9 变更实施记录 ═══[/bold cyan]")
    table = Table(title="实施记录", show_lines=False)
    for h in header:
        table.add_column(_truncate(h, 15), style="white", no_wrap=False)
    for row in rows:
        while len(row) < len(header):
            row.append("")
        table.add_row(*[_truncate(c, 50) for c in row[:len(header)]])
    console.print(table)


def _display_section_10(cr: ChangeRequest) -> None:
    """显示 §10 变更验证"""
    section = cr.sections.get("10", "")
    if not section:
        return

    has_verify = cr.has_section_10_verify
    has_conclusion = bool(cr.section_10_conclusion)
    if not (has_verify or has_conclusion):
        return

    console.print()
    console.print("[bold cyan]═══ §10 变更验证 ═══[/bold cyan]")

    # §10.1 验证项清单
    if has_verify:
        s101 = _extract_subsection(section, "10.1")
        if s101:
            header, rows = _parse_md_table(s101)
            if header and rows:
                table = Table(title="§10.1 验证项清单", show_lines=False)
                for h in header:
                    table.add_column(_truncate(h, 15), style="white", no_wrap=False)
                for row in rows:
                    while len(row) < len(header):
                        row.append("")
                    table.add_row(*[_truncate(c, 50) for c in row[:len(header)]])
                console.print(table)

    # §10.2 跨领域联动验证
    s102 = _extract_subsection(section, "10.2")
    if s102:
        header, rows = _parse_md_table(s102)
        if header and rows:
            table = Table(title="§10.2 跨领域联动验证", show_lines=False)
            for h in header:
                table.add_column(_truncate(h, 20), style="white", no_wrap=False)
            for row in rows:
                while len(row) < len(header):
                    row.append("")
                table.add_row(*[_truncate(c, 50) for c in row[:len(header)]])
            console.print(table)

    # §10.3 验证结论
    if has_conclusion:
        s103 = _extract_subsection(section, "10.3")
        if s103:
            header, rows = _parse_md_table(s103)
            if rows:
                for row in rows:
                    cells = [c for c in row if c]
                    if cells:
                        console.print(f"  [cyan]验证结论:[/cyan] {_truncate(' | '.join(cells), 120)}")
            else:
                console.print(f"  [cyan]验证结论:[/cyan] {cr.section_10_conclusion}")


@click.group(name="change")
@click.option("--shared", is_flag=True, help="在个人工作区明确选择工程内已有的共享变更单。")
@click.pass_context
def change_group(ctx: click.Context, shared: bool) -> None:
    """变更管理。个人工作区新建和办理的变更默认保存在本机，团队工作区仍使用工程变更台账。"""
    ctx.meta["shared_changes"] = shared


def _changes(ctx: click.Context) -> ChangeService:
    workspace = Path(ctx.obj.workspace_root)
    if ctx.meta.get("shared_changes"):
        return ChangeService(str(workspace))
    return planning_changes(workspace)


@change_group.command(name="list")
@click.argument("project_id")
@click.option("--status", type=click.Choice(_STATUS_CHOICES), default=None, help="按状态筛选")
@click.option("--domain", type=click.Choice(_DOMAIN_CHOICES), default=None, help="按领域筛选")
@click.option("--full", "full_mode", is_flag=True, default=False, help="完整模式：标题列自动换行不截断（适合详细查看）")
@click.pass_context
def cmd_list(
    ctx: click.Context,
    project_id: str,
    status: str | None,
    domain: str | None,
    full_mode: bool,
) -> None:
    """列出项目变更单

    默认紧凑模式：关键短列（编号/领域/性质/范围/状态/申请人/日期）不换行，
    标题列单行省略号截断。--full 模式下标题列自动换行完整显示。
    """
    svc = _changes(ctx)
    summaries = svc.list_change_requests(project_id, status=status, domain=domain)

    if not summaries:
        console.print("[yellow]未发现变更单[/yellow]")
        return

    table = Table(title=f"变更单列表 ({len(summaries)} 条) - 项目 {project_id}", expand=False)
    # 关键短列：min_width 保证不被压缩，no_wrap 保证不换行
    table.add_column("变更编号", style="cyan", no_wrap=True, min_width=19)
    table.add_column("领域", style="green", no_wrap=True, min_width=6)
    table.add_column("性质", style="blue", no_wrap=True, min_width=6)
    table.add_column("影响范围", style="magenta", no_wrap=True, min_width=13)
    table.add_column("状态", style="yellow", no_wrap=True, min_width=6)
    table.add_column("申请人", style="white", no_wrap=True, min_width=6)
    table.add_column("申请日期", style="dim", no_wrap=True, min_width=10)
    # 标题列：ratio=1 吸收剩余空间；默认单行省略号截断，--full 自动换行
    table.add_column(
        "标题",
        style="white",
        no_wrap=not full_mode,
        overflow="fold" if full_mode else "ellipsis",
        ratio=1,
    )

    for s in summaries:
        table.add_row(
            s.change_number,
            s.domain,
            s.business_nature,
            ",".join(s.impact_scope),
            STATUS_LABELS.get(s.status, s.status),
            s.applicant,
            s.apply_date,
            s.title,
        )

    console.print(table)


def _print_track(cr: ChangeRequest, listed: list[str], workspace: str | Path) -> None:
    # §5 also has two automatically included workflow directories. They do not
    # establish which project files the submitter intends to change.
    automatic = process_scope_dirs(cr.file_path, workspace) if cr.file_path else []
    affected = [path for path in listed if path not in automatic]
    track = ChangeTrackClassifier.classify(cr.domain, cr.business_nature, cr.impact_scope, affected)
    if not affected:
        console.print("  推荐通道: Full Track（尚未列明受影响文件）")
    elif track == ChangeTrack.QUICK:
        console.print("  推荐通道: Quick Track（局部改动）")
    else:
        console.print("  推荐通道: Full Track（按完整流程审查）")


@change_group.command(name="show")
@click.argument("change_number")
@click.option("--pid", default=None, help="项目编号（跨项目单号冲突时必填，TD-A04 修复）")
@click.pass_context
def cmd_show(ctx: click.Context, change_number: str, pid: str | None) -> None:
    """查看变更单详情"""
    svc = _changes(ctx)
    try:
        cr = svc.get_change_request(change_number, project_id=pid)
    except AmbiguousChangeNumberError as e:
        console.print(f"[red]错误: {e}[/red]")
        ctx.exit(1)

    if cr is None:
        console.print(f"[red]错误: 变更单不存在: {change_number}[/red]")
        ctx.exit(1)

    console.print(f"[cyan]变更编号:[/cyan] {cr.change_number}")
    console.print(f"[cyan]项目编号:[/cyan] {cr.project_id}")
    console.print(f"[cyan]项目名称:[/cyan] {cr.project_name}")
    console.print(f"[cyan]技术领域:[/cyan] {cr.domain} ({DOMAINS.get(cr.domain, '?')})")
    console.print(f"[cyan]业务性质:[/cyan] {cr.business_nature} ({BUSINESS_NATURES.get(cr.business_nature, '?')})")
    console.print(f"[cyan]影响范围:[/cyan] {','.join(cr.impact_scope)}")
    console.print(f"[cyan]紧急程度:[/cyan] {cr.urgency} ({URGENCY_LEVELS.get(cr.urgency, '?')})")
    console.print(f"[cyan]当前状态:[/cyan] {STATUS_LABELS.get(cr.status, cr.status)}")
    console.print(f"[cyan]申请人:[/cyan]   {cr.applicant}")
    console.print(f"[cyan]申请日期:[/cyan] {cr.apply_date}")
    console.print(f"[cyan]预计实施:[/cyan] {cr.planned_date}")
    console.print()
    console.print("[cyan]变更背景:[/cyan]")
    console.print(cr.background)
    console.print()
    console.print("[cyan]变更必要性:[/cyan]")
    console.print(cr.necessity)
    if cr.references and cr.references != "待补充":
        console.print()
        console.print("[cyan]参考依据:[/cyan]")
        console.print(cr.references)

    _print_track(cr, svc.read_change_files(cr.change_number, project_id=cr.project_id) or [], ctx.obj.workspace_root)

    # M3.5-6: 渲染 §6/§8/§9/§10 章节内容（仅当存在实质内容时显示）
    _display_section_6(cr)
    _display_section_8(cr)
    _display_section_9(cr)
    _display_section_10(cr)

    if cr.file_path:
        console.print()
        console.print(f"[dim]文件路径: {cr.file_path}[/dim]")


@change_group.command(name="create")
@click.option("--pid", "project_id", required=True, help="项目编号")
@click.option("--domain", type=click.Choice(_DOMAIN_CHOICES), required=True, help="技术领域")
@click.option("--nature", "business_nature", type=click.Choice(_NATURE_CHOICES), required=True, help="业务性质")
@click.option("--scope", "impact_scope", multiple=True, type=click.Choice(_SCOPE_CHOICES), required=True, help="影响范围（可多次指定）")
@click.option("--applicant", required=True, help="变更申请人")
@click.option("--background", required=True, help="变更背景")
@click.option("--necessity", required=True, help="变更必要性")
@click.option("--references", "references", default="", help="参考依据")
@click.option("--planned-date", default=None, help="预计实施日期（YYYY-MM-DD，默认今天）")
@click.option("--urgency", type=click.Choice(_URGENCY_CHOICES), default="normal", help="紧急程度")
@click.option("--file", "files", multiple=True, help="本次涉及的仓库相对路径，可重复；写入变更单 §5 并用于分级")
@click.option(
    "--files-from", type=CallerPath(exists=True, dir_okay=False, path_type=Path),
    help="从 UTF-8 文件读取本次涉及的路径，一行一条，可与 --file 合用",
)
@click.pass_context
def cmd_create(
    ctx: click.Context,
    project_id: str,
    domain: str,
    business_nature: str,
    impact_scope: tuple[str, ...],
    applicant: str,
    background: str,
    necessity: str,
    references: str,
    planned_date: str | None,
    urgency: str,
    files: tuple[str, ...],
    files_from: Path | None,
) -> None:
    """创建变更单（生成 CHG-*.md 文件并更新台帐）"""
    require_runtime_identity(ctx, project_id)
    app_ctx: AppContext = ctx.obj
    personal = personal_state_root(app_ctx.workspace_root) is not None
    if personal and ctx.meta.get("shared_changes"):
        raise click.ClickException("个人工作区的新建变更默认保存在本机。请使用 change create，--shared 用于办理已有共享变更。")
    svc = _changes(ctx)

    if files_from is not None:
        files = (*files, *_read_files_from(ctx, files_from))

    try:
        cr = svc.create_change_request(
            project_id=project_id,
            domain=domain,
            business_nature=business_nature,
            impact_scope=list(impact_scope),
            applicant=applicant,
            background=background,
            necessity=necessity,
            references=references,
            planned_date=planned_date,
            urgency=urgency,
            files=files,
        )
        console.print(f"[green]变更单创建成功: {cr.change_number}[/green]")
        if personal:
            console.print("  保存位置: 本机个人变更台账")
        listed = svc.read_change_files(cr.change_number, project_id=project_id) or []
        _print_track(cr, listed, app_ctx.workspace_root)
        console.print(f"  领域: {domain} ({DOMAINS[domain]})")
        console.print(f"  性质: {business_nature} ({BUSINESS_NATURES[business_nature]})")
        console.print(f"  范围: {','.join(impact_scope)}")
        console.print(f"  状态: {STATUS_LABELS.get(cr.status, cr.status)}")
        if cr.file_path:
            console.print(f"  文件: {cr.file_path}")
        if listed:
            console.print(f"  §5 涉及文件（含适用流程目录）: {', '.join(listed)}")
    except ValueError as e:
        console.print(f"[red]创建失败: {e}[/red]")
        ctx.exit(1)
    except Exception as e:
        console.print(f"[red]创建异常: {e}[/red]")
        ctx.exit(1)


@change_group.command(name="verify")
@click.argument("project_id")
@click.option("--ledger-check", "ledger_check", is_flag=True, default=False,
              help="CHG-108 缺陷3: 对账门禁——校验变更单文件 vs 台账记录一致性，差异时报错退出")
@click.option(
    "--section5-dry-run",
    "section5_dry_run",
    is_flag=True,
    default=False,
    help="CHG-746: 只读扫描项目存量变更单的 §5.1 机读路径清单格式并输出分类统计（不修改文件、不阻断）",
)
@click.option("--verbose", is_flag=True, help="提交跟踪警告或 §5.1 干跑列出全部明细（默认每类只列前 10/30 个）")
@click.pass_context
def cmd_verify(
    ctx: click.Context,
    project_id: str,
    ledger_check: bool,
    section5_dry_run: bool,
    verbose: bool,
) -> None:
    """变更单验证（CHG-108 缺陷 3：对账门禁；CHG-746：§5.1 路径存量干跑）

    \b
    --ledger-check: 对账门禁，检测台账与 CHG 文件的一致性
      退出码 0 = 对账无差异，共享变更单另需在 HEAD 提交里（门禁通过）
      退出码 1 = 项目不存在
      退出码 2 = 有差异（门禁失败，需用 ledger reconcile --fix 修复），或有变更单未提交（先提交再验证）
    --section5-dry-run: 只读扫描存量变更单 §5.1 机读路径清单，不修改文件、不阻断（退出码 0）
    """
    if not ledger_check and not section5_dry_run:
        console.print("[yellow]请指定验证项，目前支持: --ledger-check / --section5-dry-run[/yellow]")
        ctx.exit(1)

    from auto_pm.core.project_service import ProjectService

    app_ctx: AppContext = ctx.obj
    svc = ProjectService(app_ctx.workspace_root)
    project_path = svc.find_project_path(project_id)
    if project_path is None:
        console.print(f"[red]错误: 项目不存在: {project_id}[/red]")
        ctx.exit(1)

    directory = change_ledger_directory(
        app_ctx.workspace_root, project_id, project_path, shared=bool(ctx.meta.get("shared_changes"))
    )
    console.print(f"  台账目录: {directory}", markup=False)
    if section5_dry_run:
        change_svc = _changes(ctx)
        dry_report = change_svc.dry_run_section5_paths(project_id, project_path=str(directory))
        counts = dry_report["counts"]
        console.print()
        console.print(f"[bold cyan]═══ 变更单 §5.1 机读路径存量干跑（只读）: {project_id} ═══[/bold cyan]")
        console.print(
            f"  总计: {dry_report['total']} | "
            f"[green]合规: {counts['ok']}[/green] | "
            f"[yellow]占位符: {counts['placeholder']}[/yellow] | "
            f"[red]无效/散文: {counts['invalid']}[/red]"
        )
        invalid_items = dry_report["invalid"]
        shown = invalid_items if verbose else invalid_items[:30]
        for item in shown:
            reasons = "；".join(item.get("errors") or [])
            console.print(f"  - {item['change_number']} ({item['status']}): {reasons}")
        if not verbose and len(invalid_items) > len(shown):
            console.print(f"  [dim]... 其余 {len(invalid_items) - len(shown)} 条可用 --verbose 展开[/dim]")
        if not ledger_check:
            return

    from auto_pm.change.ledger_reconciler import LedgerReconciler

    reconciler = LedgerReconciler()
    diff = reconciler.reconcile(str(directory))

    console.print()
    console.print(f"[bold cyan]═══ 变更单对账门禁: {project_id} ═══[/bold cyan]")
    console.print(f"  [cyan]结果:[/cyan] {diff.summary()}")

    from auto_pm.ui.cli.ledger import exit_with_tracking

    if diff.is_clean:
        console.print("[green]✅ 门禁通过: 台账与变更单文件一致[/green]")
    else:
        console.print("[red]❌ 门禁失败: 检测到差异[/red]")
        if diff.missing_in_ledger:
            console.print(f"  [red]台账缺失 {len(diff.missing_in_ledger)} 条: {', '.join(diff.missing_in_ledger)}[/red]")
        if diff.orphan_in_ledger:
            console.print(f"  [yellow]台账孤儿 {len(diff.orphan_in_ledger)} 条: {', '.join(diff.orphan_in_ledger)}[/yellow]")
        if diff.status_mismatches:
            console.print(f"  [red]状态不一致 {len(diff.status_mismatches)} 条[/red]")
        target = " --shared" if ctx.meta.get("shared_changes") else ""
        console.print(f"[dim]提示: 运行 `auto-pm ledger reconcile {project_id}{target} --fix` 自动修复缺失行和状态不一致[/dim]")

    code = 0 if diff.is_clean else 2
    if directory != Path(project_path):
        ctx.exit(code)
    exit_with_tracking(ctx, code, directory, verbose=verbose, block=True)


@change_group.command(name="transition")
@click.argument("change_number")
@click.option("--to", "new_status", type=click.Choice(_STATUS_CHOICES), required=True, help="目标状态")
@click.option("--approver", default="", help="审批人/实施人")
@click.option("--comment", default="", help="审批意见/返工原因")
@click.option("--verification-conclusion", default="全部通过", help="验证结论（completed 状态必填）")
@click.option(
    "--allow-partial-verification",
    is_flag=True,
    default=False,
    help="允许部分验证闭环（CHG-085：§10.1 存在未通过项时，标注待验证项后允许流转到 completed）",
)
@click.option("--pid", default=None, help="项目编号（跨项目单号冲突时必填，TD-A04 修复）")
@click.option(
    "--approval-evidence-ref",
    "approval_evidence_ref",
    default="",
    help="agent 会话批准（--to approved 或 --to conditionally_approved）或推到完成（--to completed）时必填：用户原话位置 user-confirmation:<用户消息的时间或编号>；用户本人在终端运行可不填",
)
@click.pass_context
def cmd_transition(
    ctx: click.Context,
    change_number: str,
    new_status: str,
    approver: str,
    comment: str,
    verification_conclusion: str,
    allow_partial_verification: bool,
    pid: str | None,
    approval_evidence_ref: str,
) -> None:
    """状态流转（更新变更单章节并持久化状态）；批准（approved）和有条件批准（conditionally_approved）在已启用批准口令时须用户本人在终端输入口令。"""
    app_ctx: AppContext = ctx.obj
    if new_status in APPROVING_STATUSES:
        # Before anything else, and whether or not a PIN is committed: an agent session approves only with the user's
        # own words as evidence (F16; the user chose "A" on 2026-10-31).  A conditional approval is an approval: the
        # guard used to name only "approved", so an agent could reach the same gates through "conditionally_approved"
        # (TD-SW008-217, audit 511; the user agreed to the fix on 2026-11-02).
        refuse_agent_approval(f"批准变更单 {change_number}", approval_evidence_ref)
        # The PIN is looked up in the very root ChangeService writes to (audit 72, high-2).
        proof = require_approval_pin(
            app_ctx.workspace_root, summary=f"批准变更单 {change_number}", purpose="change-approve", subject=f"{pid or ''}:{change_number}",
            approver=approver,
        )
        if proof is not None:
            approver = proof.approver
    elif new_status == "completed":
        # K6: 推到完成 is the user's too (FLOW-001; AGENTS.md 交卷到收口 step 8).  The board's “推到完成” button brings its click
        # evidence and the deploy bookkeeping brings the user's switch consent; an agent session with neither is refused here.
        refuse_agent_approval(f"把变更单 {change_number} 推到完成", approval_evidence_ref)
    # After the approval PIN (audit 72): a PIN refusal comes first, as it always did; no write happens before this check.
    svc = _changes(ctx)
    require_runtime_identity_for_change(ctx, change_number, pid, change_service=svc)

    try:
        cr = svc.transition_status(
            change_number=change_number,
            new_status=new_status,
            approver=approver,
            comment=comment,
            verification_conclusion=verification_conclusion,
            allow_partial_verification=allow_partial_verification,
            project_id=pid,
        )
        if cr is None:
            console.print(f"[red]错误: 变更单不存在: {change_number}[/red]")
            ctx.exit(1)
        # 审计日志：记录变更单状态流转（关键流程操作追溯）
        from auto_pm.logging.audit import audit_log
        audit_log(
            "change_transition",
            change_number=change_number,
            new_status=new_status,
            approver=approver or "",
            approval_evidence_ref=approval_evidence_ref,
        )
        console.print(f"[green]状态流转成功: {change_number}[/green]")
        console.print(f"  新状态: {STATUS_LABELS.get(cr.status, cr.status)}")
        if cr.file_path:
            console.print(f"  文件: {cr.file_path}")
        if cr.status == "completed":
            console.print(
                "  [dim]提示: 已完成变更单可通过受控归档同步进 main（先干跑核对）："
                "python 01_Project自动化项目管理/Python自动化项目总库/02_在研项目/SW-2026-008_auto-pm_自动化项目管理工具/scripts/pm_merge.py "
                f"archive-changes {cr.project_id} --chg {cr.change_number} --dry-run[/dim]"
            )
    except ValueError as e:
        console.print(f"[red]流转失败: {e}[/red]")
        ctx.exit(1)
    except Exception as e:
        console.print(f"[red]流转异常: {e}[/red]")
        ctx.exit(1)


# M3.5-8: change edit 命令支持的风险等级选项
_RISK_LEVEL_CHOICES = ["none", "low", "medium", "high"]


def _read_files_from(ctx: click.Context, source: Path) -> list[str]:
    """D-140: read the §5 file list from a UTF-8 text file (one path per line; blank lines and ``#`` lines are skipped).

    A path list in a file never crosses the shell's command line, so a long list of Chinese paths cannot be cut in
    the middle of a character there (D-133). ``utf-8-sig`` also accepts the BOM that Windows PowerShell writes (D-136).
    """

    try:
        text = source.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as error:
        console.print(f"[red]错误: --files-from 文件不是有效的 UTF-8：{ascii(str(source))}（{error.reason}）[/red]")
        ctx.exit(2)
        raise  # unreachable: ctx.exit raises; keeps the type checker honest
    lines = [line.strip() for line in text.splitlines()]
    paths = [line for line in lines if line and not line.startswith("#")]
    if not paths:
        console.print(f"[red]错误: --files-from 文件里没有任何路径：{source}[/red]")
        ctx.exit(2)
    return paths


@change_group.command(name="edit")
@click.argument("change_number")
@click.option("--background", default=None, help="§4 变更背景")
@click.option("--necessity", default=None, help="§4 变更必要性")
@click.option("--references", default=None, help="§4 参考依据")
@click.option("--planned-date", default=None, help="§3.4 预计实施日期（YYYY-MM-DD）")
@click.option("--urgency", type=click.Choice(_URGENCY_CHOICES), default=None, help="§3.4 紧急程度")
@click.option("--risk-level", type=click.Choice(_RISK_LEVEL_CHOICES), default=None, help="§6.1 风险等级")
@click.option("--mitigation", default=None, help="§6.1 缓解措施")
@click.option("--propagation-chain", default=None, help="§6.3 变更传播链")
@click.option("--file", "files", multiple=True, help="§5 涉及文件/交付物（仓库相对路径，可重复）；批准范围读这一栏")
@click.option(
    "--files-from",
    "files_from",
    type=CallerPath(exists=True, dir_okay=False, path_type=Path),
    default=None,
    help="从文本文件读 §5 涉及文件清单（UTF-8，一行一条，空行和 # 开头的行忽略）；可与 --file 合用，绕开命令行传中文路径（D-140）",
)
@click.option(
    "--after-approval",
    "after_approval",
    is_flag=True,
    help="单子已不是草稿时改 §5 涉及文件必须加此开关（批准范围的来源被改动，会打印改前改后清单）",
)
@click.option("--pid", default=None, help="项目编号（跨项目单号冲突时必填，TD-A04 修复）")
@click.pass_context
def cmd_edit(
    ctx: click.Context,
    change_number: str,
    background: str | None,
    necessity: str | None,
    references: str | None,
    planned_date: str | None,
    urgency: str | None,
    risk_level: str | None,
    mitigation: str | None,
    propagation_chain: str | None,
    files: tuple[str, ...],
    files_from: Path | None,
    after_approval: bool,
    pid: str | None,
) -> None:
    """编辑变更单字段（支持 §4 基本字段 + §6 影响分析字符串字段）

    constraint_impacts/domain_impacts 两个 dict 字段因 CLI 输入繁琐，
    留给 GUI EditChangeDialog 编辑（见 spec.md M3.5-8 说明）。
    """
    app_ctx: AppContext = ctx.obj
    svc = _changes(ctx)
    require_runtime_identity_for_change(ctx, change_number, pid, change_service=svc)

    # 收集实际要更新的字段（跳过 None）
    updates: dict[str, Any] = {}
    if background is not None:
        updates["background"] = background
    if necessity is not None:
        updates["necessity"] = necessity
    if references is not None:
        updates["references"] = references
    if planned_date is not None:
        updates["planned_date"] = planned_date
    if urgency is not None:
        updates["urgency"] = urgency
    if risk_level is not None:
        updates["risk_level"] = risk_level
    if mitigation is not None:
        updates["mitigation"] = mitigation
    if propagation_chain is not None:
        updates["propagation_chain"] = propagation_chain
    if files_from is not None:
        files = (*files, *_read_files_from(ctx, files_from))
    if files:
        updates["files"] = list(dict.fromkeys(files))

    if not updates:
        console.print("[yellow]未指定要更新的字段，请使用 --background/--necessity 等选项[/yellow]")
        ctx.exit(1)

    before_files: list[str] = []
    status_before = ""
    try:
        if "files" in updates:
            # D-97: §5 is where the approved file scope is read from, so editing it after the record left draft is a scope change.
            existing = svc.get_change_request(change_number, project_id=pid)
            if existing is None:
                console.print(f"[red]错误: 变更单不存在: {change_number}[/red]")
                ctx.exit(1)
            else:
                current = svc.read_change_files(change_number, project_id=pid) or []
                before_files = current
                status_before = existing.status
                if existing.status != "draft" and not after_approval:
                    console.print(
                        f"[red]拒绝: 变更单 {change_number} 状态为 {existing.status}（不是草稿），改 §5 涉及文件会改动批准范围的来源。"
                        "确需补写请加 --after-approval；当前清单："
                        f"{', '.join(current) or '（空）'}[/red]"
                    )
                    ctx.exit(1)
                planned = list(
                    dict.fromkeys(
                        (*updates["files"], *missing_process_scope(updates["files"], existing.file_path or "", app_ctx.workspace_root))
                    )
                )
                if planned == current and len(updates) == 1:
                    console.print(f"[yellow]没有变化: {change_number} 的 §5 涉及文件已经是这份清单：{', '.join(current)}[/yellow]")
                    return

        cr = svc.update_change_request(change_number, lookup_project_id=pid, **updates)
        if cr is None:
            console.print(f"[red]错误: 变更单不存在: {change_number}[/red]")
            ctx.exit(1)
        console.print(f"[green]变更单已更新: {change_number}[/green]")
        console.print(f"  更新字段: {', '.join(updates.keys())}")
        if "files" in updates:
            after_files = svc.read_change_files(change_number, project_id=pid) or []
            auto_added = [path for path in after_files if path not in updates["files"]]
            console.print(f"  §5 涉及文件 改前: {', '.join(before_files) or '（空）'}")
            console.print(f"  §5 涉及文件 改后: {', '.join(after_files)}")
            _print_track(cr, after_files, app_ctx.workspace_root)
            if auto_added:
                console.print(f"  [cyan]自动补齐流程目录（流程预检）: {', '.join(auto_added)}[/cyan]")
            if status_before and cr.status != status_before:  # D-154: the approval no longer covers the new list
                console.print(
                    f"[yellow]  文件清单变了，原批准不再覆盖：状态 {status_before} → {cr.status}，需要重新批准后才能继续实施[/yellow]"
                )
        if cr.file_path:
            console.print(f"  文件: {cr.file_path}")
    except click.exceptions.Exit:
        raise
    except ValueError as e:
        console.print(f"[red]更新失败: {e}[/red]")
        ctx.exit(1)
    except Exception as e:
        console.print(f"[red]更新异常: {e}[/red]")
        ctx.exit(1)
