"""PLC-HMI 概念映射：CLI 命令行入口（项目命令组（create/list/edit/delete））

像 PLC 的调试终端/工程师站，通过命令行直接操作功能块。
不经过 HMI 画面，直接调用 FB 或 SFB。

--- 原始注释 ---

project 子命令组 - 项目 CRUD

Commands:
    list                          列出工作空间内所有项目
    create --stack --id --name    创建新项目（调用 Copier 模板）
    show <ID> [--json]            查看项目详情
    edit <ID> [--phase] [--desc]  编辑项目元数据
    delete <ID> --confirm         删除项目
    recycle-list [--older-than N] 只读列出回收区
    restore <ID> [--stamp] [--apply]  把回收区里的项目目录搬回原处（默认只预演，只听用户本人）
    archive <ID> [--confirm]      把项目状态改成“已归档”（默认只预演，只听用户本人；目录不搬）
    reactivate <ID> [--confirm]   把“已归档”的项目改回“在研”（默认只预演，只听用户本人）
    retrofit <ID>                 补全 .copier-answers.yml 元数据文件
    import <PATH> [--move]        导入外部项目目录到工作空间
    register <ID> [--path] [--kind] [--status]  把已有项目登记到工作区登记表
    snapshot <ID> [--apply]       核验工程规范基线，显式采用已核实的新版本
"""

from __future__ import annotations

import json
import os
import re
import shutil
from typing import Any

import click
from rich.console import Console
from rich.table import Table
from yaml import dump as yaml_dump

from auto_pm.app_context import AppContext
from auto_pm.application.core.paths import (
    ProjectDestinationError,
    project_folder_name,
    resolve_project_destination,
)
from auto_pm.application.core.project_scanner import unfindable_project_folder
from auto_pm.application.core.project_specification import plc_creation_blocker
from auto_pm.application.core.template_library import TemplateLibraryError
from auto_pm.contracts.workspace_context import (
    KIND_LABELS,
    STATUS_LABELS,
    USER_STATUSES,
    kind_label,
    status_label,
)
from auto_pm.core.constants import (
    EQUIPMENT_TYPE_CODES,
    PLC_VENDOR_CODES,
    PROJECT_TYPE_CODES,
    get_equipment_type_label,
    get_project_type_label,
    get_template_name,
    is_siemens_plc_vendor,
)
from auto_pm.core.project_service import ProjectService
from auto_pm.core.template_service import resolve_template_service
from auto_pm.domain.models.project import (
    VALID_BUSINESS_LINES,
    InvalidBusinessLineError,
    resolve_business_line,
)
from auto_pm.ui.cli.caller_path import CallerPath
from auto_pm.ui.cli.runtime_identity_guard import require_runtime_identity

console = Console()

def _format_asset_summary_status(status: str) -> str:
    mapping = {
        "healthy": "健康",
        "warning": "需补齐",
        "missing": "缺失",
        "not_applicable": "不适用",
    }
    return mapping.get(status, status or "-")


def _print_asset_summary(extra: dict[str, object]) -> None:
    """输出工程资产摘要"""
    asset_summary = extra.get("asset_summary")
    if not isinstance(asset_summary, dict):
        return

    console.print(
        f"[cyan]工程资产:[/cyan] {_format_asset_summary_status(str(asset_summary.get('status', '')))}"
    )

    if asset_summary.get("status") == "not_applicable":
        messages = asset_summary.get("issue_messages") or []
        if messages:
            console.print(f"[cyan]资产说明:[/cyan] {messages[0]}")
        return

    console.print(
        f"[cyan]资产目录:[/cyan] {'已就绪' if asset_summary.get('asset_dir_exists') else '缺失'}"
    )

    io_points = asset_summary.get("io_points") or {}
    program_blocks = asset_summary.get("program_blocks") or {}
    communications = asset_summary.get("communications") or {}
    if isinstance(io_points, dict):
        console.print(f"[cyan]IO点表:[/cyan] {io_points.get('count', 0)} 条")
    if isinstance(program_blocks, dict):
        console.print(f"[cyan]程序块:[/cyan] {program_blocks.get('count', 0)} 个")
    if isinstance(communications, dict):
        console.print(f"[cyan]通讯对象:[/cyan] {communications.get('count', 0)} 个")

    issue_messages = asset_summary.get("issue_messages") or []
    if isinstance(issue_messages, list) and issue_messages:
        console.print(f"[cyan]资产问题:[/cyan] {len(issue_messages)} 项")
        for message in issue_messages[:3]:
            console.print(f"  - {message}")


@click.group(name="project")
@click.pass_context
def project_group(ctx: click.Context) -> None:
    """项目管理 - 列表/创建/查看/编辑/删除"""


@project_group.command(name="list")
@click.option(
    "--business-line",
    "-bl",
    type=click.Choice(list(VALID_BUSINESS_LINES)),
    default=None,
    help="按业务线筛选（从项目编号前缀提取）",
)
@click.option(
    "--stack",
    type=click.Choice(["plc", "python", "unknown"]),
    default=None,
    help="按技术栈筛选",
)
@click.option(
    "--phase",
    type=click.Choice(["developing", "commissioning", "production", "archived", ""]),
    default=None,
    help="按项目阶段筛选",
)
@click.option(
    "--kind",
    type=click.Choice([value for value in KIND_LABELS if value]),
    default=None,
    help="按项目性质筛选（登记表里的值）：equipment 设备 / library 公共库 / test 测试 / tool 工具",
)
@click.option(
    "--status",
    type=click.Choice([value for value in STATUS_LABELS if value]),
    default=None,
    help="按项目状态筛选（登记表里的值；没填的按 active 在研算）；deleted 从登记表列出已删除的项目和能不能搬回",
)
@click.option(
    "--all",
    "show_all",
    is_flag=True,
    help="全部列出：含已归档的，加上登记表里已删除的（默认不显示已归档）",
)
@click.option(
    "--search",
    default=None,
    help="关键字搜索（匹配项目编号/名称/描述）",
)
@click.option(
    "--json",
    "output_json",
    is_flag=True,
    help="以JSON格式输出结果",
)
@click.pass_context
def cmd_list(
    ctx: click.Context,
    business_line: str | None,
    stack: str | None,
    phase: str | None,
    kind: str | None,
    status: str | None,
    search: str | None,
    show_all: bool,
    output_json: bool,
) -> None:
    """列出工作空间内的项目；性质、状态读登记表（CHG-SCPT-2026-650），没登记的项目两栏显示“未登记”

    默认不显示已归档的（CHG-SCPT-2026-652）：用 --status archived 只看已归档，--all 全看。
    已删除的项目目录在回收区、扫不到，--status deleted 和 --all 从登记表把它们补出来。
    """
    from auto_pm.application.core.project_lifecycle_service import DeletedProject, deleted_projects

    app_ctx: AppContext = ctx.obj
    svc = ProjectService(app_ctx.workspace_root)
    projects = svc.list_projects()
    deleted: list[DeletedProject] = []
    if (status == "deleted" or (show_all and status is None)) and stack is None and phase is None:
        # 登记表里没有技术栈、阶段，按这两栏筛时不列已删除的；目录其实还扫得到的（比如手工搬回来了）按扫到的那一行列，不重复
        scanned = {p.project_id for p in projects}
        deleted = [d for d in deleted_projects(app_ctx.workspace_root) if d.project_id not in scanned]

    if business_line is not None:
        projects = [p for p in projects if p.project_id.split("-", 1)[0] == business_line]
        deleted = [d for d in deleted if d.project_id.split("-", 1)[0] == business_line]
    if stack is not None:
        projects = [p for p in projects if p.stack == stack]
    if phase is not None:
        projects = [p for p in projects if p.phase == phase]
    if kind is not None:
        projects = [p for p in projects if p.registered and p.kind == kind]
        deleted = [d for d in deleted if d.kind == kind]
    if search is not None:
        search_lower = search.lower()
        projects = [
            p
            for p in projects
            if search_lower in p.project_id.lower()
            or search_lower in p.name.lower()
            or search_lower in p.description.lower()
        ]
        deleted = [d for d in deleted if search_lower in d.project_id.lower()]
    hidden_archived = 0
    if status is not None:
        projects = [p for p in projects if p.registered and (p.status or "active") == status]
    elif not show_all:
        shown = [p for p in projects if not (p.registered and p.status == "archived")]
        hidden_archived = len(projects) - len(shown)
        projects = shown
    archived_note = (
        f"另有 {hidden_archived} 个已归档，用 `--status archived` 或 `--all` 看" if hidden_archived else ""
    )

    if output_json:
        rows: list[dict[str, Any]] = [p.model_dump() for p in projects]
        rows += [
            {
                "project_id": d.project_id,
                "path": d.project_root,
                "kind": d.kind,
                "status": "deleted",
                "registered": True,
                "restorable": d.restorable,
            }
            for d in deleted
        ]
        click.echo(json.dumps(rows, ensure_ascii=False, indent=2) if rows else "[]")
        return

    if not projects and not deleted:
        console.print("[yellow]未发现项目[/yellow]")
        if archived_note:
            console.print(archived_note, markup=False)
        return
    if not projects:
        _print_deleted_projects(deleted)
        return

    table = Table(title=f"项目列表 ({len(projects)} 个)")
    table.add_column("项目ID", style="cyan")
    table.add_column("名称", style="white")
    table.add_column("技术栈", style="green")
    table.add_column("版本", style="yellow")
    table.add_column("性质", style="magenta")
    table.add_column("状态", style="magenta")
    table.add_column("业务线", style="blue")
    table.add_column("来源", style="dim")
    table.add_column("路径", style="dim")

    for p in projects:
        table.add_row(
            p.project_id,
            p.name,
            p.stack,
            p.version,
            kind_label(p.kind) if p.registered else "未登记",
            status_label(p.status) if p.registered else "未登记",
            p.business_line or "-",
            p.source,
            os.path.relpath(p.path, app_ctx.workspace_root),
        )

    console.print(table)
    if deleted:
        _print_deleted_projects(deleted)
    if archived_note:
        console.print(archived_note, markup=False)


def _print_deleted_projects(deleted: list[Any]) -> None:
    """登记表里已删除的项目：目录在回收区，扫不到，所以单独一张表，写明能不能搬回。"""
    table = Table(title=f"已删除的项目 ({len(deleted)} 个，来自登记表)")
    table.add_column("项目ID", style="cyan")
    table.add_column("性质", style="magenta")
    table.add_column("状态", style="magenta")
    table.add_column("登记目录", style="dim")
    table.add_column("回收区", style="white")
    for item in deleted:
        table.add_row(item.project_id, kind_label(item.kind), status_label("deleted"), item.project_root, item.hint)
    console.print(table)



_STATION_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")
MAX_STATIONS = 8  # 模板里背景 DB 槽位文件只有 8 个（templates/plc-standard-project/copier.yml）


def _station_list_error(stations: tuple[str, ...]) -> str:
    """工位清单不合规时返回原因，合规返回空串。"""
    if len(stations) > MAX_STATIONS:
        return f"--station 最多 {MAX_STATIONS} 个，给了 {len(stations)} 个"
    if len(set(stations)) != len(stations):
        return "--station 里有重复的工位名"
    bad = [name for name in stations if not _STATION_NAME.match(name)]
    if bad:
        return f"工位名不合规（要英文字母开头，只用字母和数字）: {'、'.join(bad)}"
    return ""


@project_group.command(name="create")
@click.option("--stack", type=click.Choice(["plc", "python"]), required=True, help="技术栈")
@click.option("--id", "project_id", required=False, default=None, help="项目编号（如 DJ-2099-901），与 --auto-id 互斥")
@click.option("--auto-id", is_flag=True, default=False, help="自动生成项目编号（{业务线}-{年份}-{序号:03d}），与 --id 互斥")
@click.option("--name", "project_name", required=True, help="项目名称")
@click.option("--desc", "description", default="", help="项目描述")
@click.option(
    "--business-line",
    "-bl",
    type=click.Choice(list(VALID_BUSINESS_LINES)),
    default=None,
    help="指定业务线（默认从项目编号前缀推断，不一致时警告）",
)
@click.option(
    "--mode",
    type=click.Choice(["shared-library", "test-suite", "standard-project"]),
    default="standard-project",
    help="PLC 项目模式（仅 --stack=plc 时有效）",
)
@click.option(
    "--library-name",
    "library_name",
    default=None,
    help="共享库名称（仅 --mode=shared-library 时有效，默认从项目名称推断）",
)
@click.option(
    "--project-type",
    type=click.Choice(PROJECT_TYPE_CODES),
    default=None,
    help="项目类型（如 single_machine/line_project）",
)
@click.option(
    "--equipment-type",
    type=click.Choice(EQUIPMENT_TYPE_CODES),
    default=None,
    help="设备类型（如 conveyor/packaging）",
)
@click.option(
    "--plc-vendor",
    type=click.Choice(PLC_VENDOR_CODES),
    default=None,
    help="PLC 品牌（如 Siemens/Mitsubishi）",
)
@click.option("--plc-model", default=None, help="PLC 型号（如 S7-1200）")
@click.option(
    "--dest-dir",
    "dest_dir",
    type=CallerPath(file_okay=False),
    default=None,
    help="项目存放目录（默认: 工作区分类目录；相对路径按你敲命令时所在的目录算，不能在发布目录里）",
)
@click.option("--base-project", "base_project", default=None, help="溯源父项目（例如用于改造类项目时传入原项目编号）")
@click.option(
    "--station",
    "stations",
    multiple=True,
    help="工位名（可重复，最多 8 个，如 --station Station1 --station Station2）；只对 PLC 标准项目有效，不写就是只有 Station1",
)
@click.option("--dry-run", is_flag=True, help="仅预览，不创建工程、不占号")
@click.pass_context
def cmd_create(
    ctx: click.Context,
    stack: str,
    project_id: str | None,
    auto_id: bool,
    project_name: str,
    description: str,
    business_line: str | None,
    mode: str,
    library_name: str | None,
    project_type: str | None,
    equipment_type: str | None,
    plc_vendor: str | None,
    plc_model: str | None,
    dest_dir: str | None,
    base_project: str | None,
    stations: tuple[str, ...],
    dry_run: bool,
) -> None:
    """创建新项目（调用 Copier 模板生成骨架）"""
    app_ctx: AppContext = ctx.obj

    # 工位实例清单（CHG-SCPT-2026-635）：每个工位一个背景 DB，共用 FB_1001；规则与模板 copier.yml 的校验一致
    if stations:
        if stack != "plc" or mode != "standard-project":
            console.print("[red]错误: --station 只能用于 --stack plc --mode standard-project[/red]")
            ctx.exit(1)
        station_error = _station_list_error(stations)
        if station_error:
            console.print(f"[red]错误: {station_error}[/red]")
            ctx.exit(1)

    # 互斥校验：--id 和 --auto-id 不能同时使用
    if project_id and auto_id:
        console.print("[red]错误: --id 和 --auto-id 不能同时使用[/red]")
        ctx.exit(1)

    # 自动生成项目编号
    if auto_id:
        bl = business_line or ("DJ" if stack == "plc" else "SW")
        try:
            svc = ProjectService(app_ctx.workspace_root)
            project_id = svc.generate_project_code(bl)
            if not dry_run:
                console.print(f"预计项目编号（尚未占号）: {project_id}")
        except Exception as e:
            console.print(f"[red]错误: 自动生成项目编号失败: {e}[/red]")
            ctx.exit(1)

    # 必填校验：必须提供 --id 或 --auto-id
    if not project_id:
        console.print("[red]错误: 必须提供 --id 或 --auto-id[/red]")
        ctx.exit(1)

    # 业务线推断：未指定时从项目编号前缀提取；前缀不在白名单直接拒绝，不落盘（D2）
    try:
        business_line, notice = resolve_business_line(project_id, business_line)
    except InvalidBusinessLineError as e:
        console.print(f"[red]错误: {e}[/red]")
        ctx.exit(1)
    if notice:
        console.print(f"[yellow]提示: {notice}[/yellow]")

    if stack == "plc" and project_type is None:
        default_project_types = {
            "standard-project": "single_machine",
            "shared-library": "shared_library",
            "test-suite": "test_suite",
        }
        project_type = default_project_types.get(mode, "single_machine")

    # 根据技术栈选择模板（M3-Iter7: 统一从 core.constants 读取；H-2: 支持 mode 参数）
    try:
        tpl_svc = resolve_template_service(app_ctx.templates_dir)
    except TemplateLibraryError as error:
        console.print(f"[red]错误: {error}[/red]")
        ctx.exit(1)
    available_templates = tpl_svc.list_templates()
    template_name = get_template_name(
        stack,
        mode,
        available=available_templates,
        plc_vendor=plc_vendor or "",
    )

    # 默认项目存放目录：优先使用工作区下的分类目录，废除写死在 auto-pm 源码包的逻辑
    try:
        dest_root = resolve_project_destination(app_ctx.workspace_root, stack, dest_dir)
        project_dir = project_folder_name(project_id, project_name)
    except ProjectDestinationError as error:
        console.print(f"[red]错误: {error}[/red]")
        ctx.exit(1)

    # 目标路径
    dest_path = os.path.join(dest_root, project_dir)

    if os.path.exists(dest_path):
        console.print(f"[red]错误: 目标路径已存在: {dest_path}[/red]")
        ctx.exit(1)

    # V0.2.1-P1-4: shared-library 模式需要 library_name 参数
    if stack == "plc" and mode == "shared-library":
        if library_name is None:
            # 从项目名称推断：移除空格，首字母大写（如 "系统库" → "系统库"）
            # 若项目名称是英文则直接使用，否则提示用户指定
            inferred_lib = project_name.replace(" ", "").replace("_", "")
            if inferred_lib and inferred_lib[0].isalpha():
                library_name = inferred_lib
                console.print(
                    f"[yellow]提示: shared-library 模式未指定 --library-name，"
                    f"从项目名称推断为 '{library_name}'[/yellow]"
                )
            else:
                console.print("[red]错误: shared-library 模式需要 --library-name 参数[/red]")
                ctx.exit(1)

    if dry_run:
        ProjectService(app_ctx.workspace_root).check_project_destination(project_id, dest_path)
        click.echo(f"[DRY-RUN] 仅预览，不创建工程、不占号。预计位置: {dest_path}")
        console.print(f"  模板: {template_name}")
        console.print(f"  编号: {project_id}")
        console.print(f"  名称: {project_name}")
        console.print(f"  技术栈: {stack}")
        console.print(f"  模式: {mode}")
        console.print(f"  业务线: {business_line}")
        console.print(f"  项目类型: {project_type or '-'}")
        console.print(f"  设备类型: {equipment_type or '-'}")
        console.print(f"  PLC 品牌: {plc_vendor or '-'}")
        console.print(f"  PLC 型号: {plc_model or '-'}")
        if stations:
            console.print(f"  工位: {'、'.join(stations)}")
        if library_name:
            console.print(f"  库名称: {library_name}")
        if stack == "plc":
            blocker = plc_creation_blocker(app_ctx.workspace_root)
            click.echo(f"  当前不能创建：{blocker}" if blocker else "  PLC 适用规范已核验，创建时将重新核验。")
        return

    if stack == "plc":
        if (
            plc_vendor
            and not is_siemens_plc_vendor(plc_vendor)
            and template_name not in available_templates
        ):
            console.print(
                f"[red]错误: 内置起步模板 plc-starter 仅提供 Siemens SCL 样例，不支持品牌 {plc_vendor}；"
                f"未找到可用模板 {template_name}，请先安装对应品牌的专标模板。[/red]"
            )
            ctx.exit(1)

    # 调用 Copier 模板
    # V0.2.1-P1-3: data 字典增加 stack/mode/business_line 字段
    # V0.2.1-P1-4: shared-library 模式增加 library_name 字段
    data: dict[str, Any] = {
        "project_id": project_id,
        "project_name": project_name,
        "description": description or project_name,
        "version": "V1.0.0",
        "stack": stack,
        "mode": mode if stack == "plc" else "",
        "business_line": business_line,
        "phase": "initiating",
    }
    if base_project:
        data["base_project"] = base_project
    if library_name:
        data["library_name"] = library_name
    for key, value in (
        ("project_type", project_type),
        ("equipment_type", equipment_type),
        ("plc_vendor", plc_vendor),
        ("plc_model", plc_model),
    ):
        if value:
            data[key] = value
    if stations:
        data["station_instances"] = list(stations)

    try:
        with ProjectService(app_ctx.workspace_root).reserve_project_destination(project_id, dest_path):
            if stack == "plc" and (blocker := plc_creation_blocker(app_ctx.workspace_root)):
                raise ValueError(blocker)
            creation = tpl_svc.copy_template(template_name, dest_path, data)
        # 不再往 PM_SESSION 里写 Spec Snapshot（TD-SW008-583）：PM_SESSION 已退役，读快照的检查也已退役（TD-561）；
        # 以前按 PM_SESSION_<项目号>.md 找文件，共享库模式生成的是 PM_SESSION_<库名>.md，找不到就让建项目退出码 1。
        # 审计日志：记录项目创建操作（电气部门试用期间操作追溯）
        from auto_pm.logging.audit import audit_log
        audit_log(
            "project_create",
            project_id=project_id,
            project_name=project_name,
            stack=stack,
            mode=mode if stack == "plc" else "",
            business_line=business_line,
            path=dest_path,
        )
        console.print(f"[green]项目创建成功: {dest_path}[/green]")
        console.print(f"  项目编号: {project_id}")
        console.print(f"  项目名称: {project_name}")
        console.print(f"  技术栈: {stack}")
        console.print(f"  模式: {mode if stack == 'plc' else '-'}")
        console.print(f"  业务线: {business_line}")
        console.print(f"  项目类型: {project_type or '-'}")
        console.print(f"  设备类型: {equipment_type or '-'}")
        console.print(f"  PLC 品牌: {plc_vendor or '-'}")
        console.print(f"  PLC 型号: {plc_model or '-'}")
        if library_name:
            console.print(f"  库名称: {library_name}")
        if creation.get("personal_birth_recorded") is True:
            click.echo("工程已创建，尚未登记。请本人从工程大厅打开该目录，完成个人工作区接管。")
            return
        # TD-SW008-266 F9：create 不碰治理文件，登记是单独一步（pm orient / 批准 / 开 Work 都要先登记）
        console.print(
            f"[cyan]下一步:[/cyan] 由用户或主执行在控制根登记（main.py project register {project_id}，"
            "可先加 --dry-run 预览），agent 请勿自行登记；登记表会留下未提交改动，提交后才能开 Run，否则 pm verify 会拒绝"
        )
    except FileNotFoundError as e:
        console.print(f"[red]错误: 模板不存在 - {e}[/red]")
        ctx.exit(1)
    except Exception as e:
        console.print(f"[red]创建失败: {e}[/red]")
        ctx.exit(1)


@project_group.command(name="show")
@click.argument("project_id")
@click.option("--json", "output_json", is_flag=True, help="以JSON格式输出结果")
@click.pass_context
def cmd_show(ctx: click.Context, project_id: str, output_json: bool) -> None:
    """查看项目详情"""
    app_ctx: AppContext = ctx.obj
    svc = ProjectService(app_ctx.workspace_root)
    proj = svc.get_project(project_id)

    if proj is None:
        console.print(f"[red]错误: 项目不存在: {project_id}[/red]")
        ctx.exit(1)

    if output_json:
        click.echo(json.dumps(proj.model_dump(), ensure_ascii=False, indent=2))
    else:
        console.print(f"[cyan]项目ID:[/cyan] {proj.project_id}")
        console.print(f"[cyan]名称:[/cyan]   {proj.name}")
        console.print(f"[cyan]技术栈:[/cyan] {proj.stack}")
        console.print(f"[cyan]版本:[/cyan]   {proj.version}")
        console.print(f"[cyan]阶段:[/cyan]   {proj.phase or '-'}")
        console.print(f"[cyan]性质:[/cyan]   {kind_label(proj.kind) if proj.registered else '未登记'}")
        console.print(f"[cyan]状态:[/cyan]   {status_label(proj.status) if proj.registered else '未登记'}")
        console.print(f"[cyan]业务线:[/cyan] {proj.business_line or '-'}")
        console.print(
            f"[cyan]项目类型:[/cyan] {get_project_type_label(proj.project_type) if proj.project_type else '-'}"
        )
        console.print(
            f"[cyan]设备类型:[/cyan] {get_equipment_type_label(proj.equipment_type) if proj.equipment_type else '-'}"
        )
        console.print(f"[cyan]PLC品牌:[/cyan] {proj.plc_vendor or '-'}")
        console.print(f"[cyan]PLC型号:[/cyan] {proj.plc_model or '-'}")
        console.print(f"[cyan]描述:[/cyan]   {proj.description}")
        console.print(f"[cyan]来源:[/cyan]   {proj.source}")
        console.print(f"[cyan]路径:[/cyan]   {proj.path}")
        _print_asset_summary(proj.extra)

    # P3-8: 自动生成 ai_context.json 供 cockpit/AI 技能恢复上下文
    from auto_pm.cli import write_ai_context
    write_ai_context(
        workspace_root=app_ctx.workspace_root,
        project_id=proj.project_id,
        project_name=proj.name,
        stack=proj.stack,
        phase=proj.phase or "",
        project_path=proj.path,
    )


@project_group.command(name="edit")
@click.argument("project_id")
@click.option("--phase", default=None, help="更新项目阶段")
@click.option("--desc", "description", default=None, help="更新项目描述")
@click.option("--version", default=None, help="更新项目版本")
@click.option(
    "--business-line",
    "-bl",
    type=click.Choice(list(VALID_BUSINESS_LINES)),
    default=None,
    help="更新业务线（写入 .copier-answers.yml 覆盖从编号前缀提取的值）",
)
@click.pass_context
def cmd_edit(
    ctx: click.Context,
    project_id: str,
    phase: str | None,
    description: str | None,
    version: str | None,
    business_line: str | None,
) -> None:
    """编辑项目元数据（写入 .copier-answers.yml）"""
    app_ctx: AppContext = ctx.obj
    svc = ProjectService(app_ctx.workspace_root)

    kwargs: dict[str, str] = {}
    if phase is not None:
        kwargs["phase"] = phase
    if description is not None:
        kwargs["description"] = description
    if version is not None:
        kwargs["version"] = version
    if business_line is not None:
        kwargs["business_line"] = business_line

    if not kwargs:
        console.print(
            "[yellow]未指定更新字段（使用 --phase/--desc/--version/--business-line）[/yellow]"
        )
        return

    require_runtime_identity(ctx, project_id)
    try:
        svc.update_project_meta(project_id, **kwargs)
        console.print(f"[green]项目元数据已更新: {project_id}[/green]")
        console.print(f"  更新字段: {', '.join(kwargs.keys())}")
    except FileNotFoundError as e:
        console.print(f"[red]错误: {e}[/red]")
        ctx.exit(1)


def _user_proof_or_exit(
    ctx: click.Context, control_root: str, *, summary: str, purpose: str, subject: str, evidence_ref: str, action: str
) -> str:
    """破坏性命令的最后一道门：已启用批准口令时在终端输入口令，否则要用户原话证据；不满足就退出，返回证据。"""
    from auto_pm.application.core.approval_proof_service import (
        ApprovalProofError,
        ApprovalProofService,
    )
    from auto_pm.contracts.user_evidence import user_evidence_problem
    from auto_pm.ui.cli.approval_pin import approval_pin_enforced, read_approval_pin

    evidence = evidence_ref.strip()
    if approval_pin_enforced(control_root):
        pin = read_approval_pin(control_root, summary=summary)
        try:
            _, evidence = ApprovalProofService(control_root).resolve(
                pin=pin, approver="", evidence_ref=evidence, purpose=purpose, subject=subject
            )
        except ApprovalProofError as error:
            console.print(f"[red]拒绝: {error}[/red]")
            ctx.exit(1)
    elif problem := user_evidence_problem(evidence):
        console.print(f"[red]拒绝: {problem}；{action}只听用户本人（--approval-evidence-ref）[/red]")
        ctx.exit(1)
    return evidence


@project_group.command(name="delete")
@click.argument("project_id")
@click.option("--confirm", is_flag=True, help="确认删除（破坏性操作）")
@click.option(
    "--approval-evidence-ref",
    default="",
    help="用户原话所在的位置，写成 user-confirmation:<用户消息的时间或编号>；已启用批准口令时改为在终端输入口令",
)
@click.pass_context
def cmd_delete(ctx: click.Context, project_id: str, confirm: bool, approval_evidence_ref: str) -> None:
    """删除项目（破坏性操作）：只听用户本人，开着任务或有未提交改动时拒绝，目录先搬进回收区可搬回。"""
    from auto_pm.application.core.lease_handover_service import agent_markers
    from auto_pm.application.core.project_delete_guard import (
        ProjectDeleteError,
        delete_blockers,
        mark_registry_deleted,
        recycle_project,
    )

    app_ctx: AppContext = ctx.obj
    svc = ProjectService(app_ctx.workspace_root)
    proj = svc.get_project(project_id)

    if proj is None:
        console.print(f"[red]错误: 项目不存在: {project_id}[/red]")
        ctx.exit(1)

    if not confirm:
        console.print(f"[yellow]警告: 即将删除项目: {proj.path}[/yellow]")
        console.print("[yellow]请使用 --confirm 确认删除[/yellow]")
        ctx.exit(1)

    markers = agent_markers(os.environ)
    if markers:
        console.print(
            f"[red]拒绝: 删除项目只听用户本人，当前环境带 agent 标记（{', '.join(markers)}）。"
            "请把完整命令交给用户，在用户自己的终端运行；agent 不得索要口令、代填或绕过。[/red]"
        )
        ctx.exit(1)

    control_root = str(getattr(app_ctx, "control_root", "") or app_ctx.workspace_root)
    blockers = delete_blockers(app_ctx.workspace_root, project_id, proj.path, control_root=control_root)
    if blockers:
        console.print(f"[red]拒绝: 项目 {project_id} 现在不能删除，先处理下面的事：[/red]")
        for blocker in blockers:
            console.print(f"  - {blocker}")
        ctx.exit(1)

    evidence = _user_proof_or_exit(
        ctx,
        control_root,
        summary=f"删除项目 {project_id}：整个目录会搬进回收区",
        purpose="project-delete",
        subject=project_id,
        evidence_ref=approval_evidence_ref,
        action="删除",
    )

    try:
        recycled = recycle_project(app_ctx.workspace_root, proj.path, project_id)
    except ProjectDeleteError as e:
        console.print(f"[red]删除失败: {e}[/red]")
        ctx.exit(1)

    # 审计日志：记录项目删除操作（破坏性操作必须审计）
    from auto_pm.logging.audit import audit_log

    audit_log(
        "project_delete",
        project_id=project_id,
        project_name=proj.name,
        path=proj.path,
        recycled_to=str(recycled),
        approval_evidence_ref=evidence,
    )
    console.print(f"[green]项目已删除: {proj.path}[/green]")
    console.print(f"  已搬进回收区，需要时可搬回: project restore {project_id}（先预演）")
    console.print(f"  回收区位置: {recycled}")
    console.print("  回收区不会自动清理；想看里面有什么、多久了：project recycle-list")
    try:
        console.print(f"  {mark_registry_deleted(app_ctx.workspace_root, project_id)}")
    except ProjectDeleteError as e:
        console.print(f"[red]{e}；请用户本人核对 SYS-2026-001_WorkspaceGovernance/workspace_registry.json[/red]")
        ctx.exit(1)


@project_group.command(name="recycle-list")
@click.option("--older-than", type=click.IntRange(min=0), default=None, help="只列搬进回收区已满这么多天的（天数）")
@click.option("--json", "output_json", is_flag=True, help="以JSON格式输出结果")
@click.pass_context
def cmd_recycle_list(ctx: click.Context, older_than: int | None, output_json: bool) -> None:
    """只读：列出回收区里被删掉的项目目录和搬进来多久了；不删、不搬、不改任何文件（TD-208）。"""
    from datetime import UTC, datetime

    from auto_pm.application.core.project_delete_guard import list_recycled

    app_ctx: AppContext = ctx.obj
    now = datetime.now(UTC)
    items = list_recycled(app_ctx.workspace_root)
    if older_than is not None:
        items = [item for item in items if (item.age_days(now) or 0) >= older_than and item.recycled_at is not None]
    if output_json:
        click.echo(
            json.dumps(
                [
                    {
                        "project_id": item.project_id,
                        "stamp": item.stamp,
                        "path": str(item.path),
                        "age_days": item.age_days(now),
                    }
                    for item in items
                ],
                ensure_ascii=False,
            )
        )
        return
    if not items:
        console.print("回收区里没有符合条件的项目目录。")
        return
    for item in items:
        age = item.age_days(now)
        console.print(f"{item.project_id}  {'时间未知' if age is None else f'{age} 天前'}  {item.path}")
    console.print("只读列表：这里不会删除任何东西；要清理请由用户本人手工处理，要找回用 project restore <项目编号>（先预演）。")


@project_group.command(name="restore")
@click.argument("project_id")
@click.option("--stamp", default="", help="回收区里这个项目有好几份时，指定搬回哪一份（project recycle-list 里的时间戳）")
@click.option("--apply", "apply_", is_flag=True, help="真的搬回；不加只预演，什么都不改")
@click.option(
    "--approval-evidence-ref",
    default="",
    help="用户原话所在的位置，写成 user-confirmation:<用户消息的时间或编号>；已启用批准口令时改为在终端输入口令",
)
@click.pass_context
def cmd_restore(ctx: click.Context, project_id: str, stamp: str, apply_: bool, approval_evidence_ref: str) -> None:
    """把回收区里的项目目录搬回原处（CHG-SCPT-2026-650）：默认只预演；--apply 只听用户本人，和 project delete 同一口径。

    原处已有同名目录就拒绝。搬回后登记表里这一条的状态改回删除前的值；登记表里没有这一条的，只提示去登记，不自动登记。
    """
    from auto_pm.application.core.lease_handover_service import agent_markers
    from auto_pm.application.core.project_delete_guard import (
        ProjectDeleteError,
        plan_restore,
        restore_project,
    )

    app_ctx: AppContext = ctx.obj
    try:
        plan = plan_restore(app_ctx.workspace_root, project_id, stamp)
    except ProjectDeleteError as e:
        console.print(f"[red]错误: {e}[/red]")
        ctx.exit(1)
    console.print(f"回收区里的这一份: {plan.item.path}")
    console.print(f"搬回到: {plan.target_relative}（原位置来自{plan.target_from}）")
    if plan.problems:
        console.print(f"[red]拒绝: 不能搬回 {project_id}：[/red]")
        for problem in plan.problems:
            console.print(f"  - {problem}")
        ctx.exit(1)
    if not apply_:
        console.print("[yellow]预演（没加 --apply）：什么都没改。要真的搬回，请用户本人加 --apply 再运行。[/yellow]")
        return

    markers = agent_markers(os.environ)
    if markers:
        console.print(
            f"[red]拒绝: 搬回项目只听用户本人，当前环境带 agent 标记（{', '.join(markers)}）。"
            "请把完整命令交给用户，在用户自己的终端运行；agent 不得索要口令、代填或绕过。[/red]"
        )
        ctx.exit(1)
    control_root = str(getattr(app_ctx, "control_root", "") or app_ctx.workspace_root)
    evidence = _user_proof_or_exit(
        ctx,
        control_root,
        summary=f"把项目 {project_id} 从回收区搬回 {plan.target_relative}",
        purpose="project-restore",
        subject=project_id,
        evidence_ref=approval_evidence_ref,
        action="搬回",
    )
    try:
        registry_note = restore_project(app_ctx.workspace_root, plan)
    except ProjectDeleteError as e:
        console.print(f"[red]搬回失败: {e}[/red]")
        ctx.exit(1)

    from auto_pm.logging.audit import audit_log

    audit_log(
        "project_restore",
        project_id=project_id,
        recycled_from=str(plan.item.path),
        path=plan.target_relative,
        approval_evidence_ref=evidence,
    )
    console.print(f"[green]项目已搬回: {plan.target_relative}[/green]")
    console.print(f"  {registry_note}")


def _refuse_agent_or_continue(ctx: click.Context, action: str) -> None:
    """只听用户本人的命令：当前环境带 agent 标记就拒绝并退出。"""
    from auto_pm.application.core.lease_handover_service import agent_markers

    markers = agent_markers(os.environ)
    if markers:
        console.print(
            f"[red]拒绝: {action}只听用户本人，当前环境带 agent 标记（{', '.join(markers)}）。"
            "请把完整命令交给用户，在用户自己的终端运行；agent 不得索要口令、代填或绕过。[/red]"
        )
        ctx.exit(1)


@project_group.command(name="archive")
@click.argument("project_id")
@click.option("--confirm", is_flag=True, help="真的归档；不加只预演，什么都不改")
@click.option(
    "--approval-evidence-ref",
    default="",
    help="用户原话所在的位置，写成 user-confirmation:<用户消息的时间或编号>；已启用批准口令时改为在终端输入口令",
)
@click.pass_context
def cmd_archive(ctx: click.Context, project_id: str, confirm: bool, approval_evidence_ref: str) -> None:
    """把项目归档（CHG-SCPT-2026-652）：只把登记表里的项目状态改成“已归档”，目录不搬，编号和路径不变。

    默认只预演；--confirm 只听用户本人，和 project delete 同一口径。归档前查五件事，有一件不过就拒绝：
    卡全关、收口走完、没有已验收没收口的卡、没有没提交的改动、收件箱没有待处理条目。
    """
    from auto_pm.application.core.project_lifecycle_service import (
        ProjectLifecycleError,
        apply_plan,
        plan_archive,
        record_status_change,
    )

    app_ctx: AppContext = ctx.obj
    proj = ProjectService(app_ctx.workspace_root).get_project(project_id)
    if proj is None:
        console.print(f"[red]错误: 项目不存在: {project_id}[/red]")
        ctx.exit(1)
    if confirm:
        _refuse_agent_or_continue(ctx, "归档项目")
    control_root = str(getattr(app_ctx, "control_root", "") or app_ctx.workspace_root)
    plan = plan_archive(app_ctx.workspace_root, project_id, proj.path, control_root=control_root)

    console.print(f"归档前的五项检查（项目 {project_id}）：")
    for check in plan.checks:
        console.print(f"  [{'通过' if check.passed else '不过'}] {check.name}", markup=False)
        for problem in check.problems:
            console.print(f"      - {problem}", markup=False)
        if check.problems and check.advice:
            console.print(f"      {check.advice}", markup=False)
    if plan.change_hints:
        console.print("没完成的变更单（只是提示，不挡）：归档前请确认这些单要不要先收口")
        for hint in plan.change_hints:
            console.print(f"  - {hint}", markup=False)
    if plan.blockers:
        console.print(f"[red]拒绝: 项目 {project_id} 现在不能归档，先处理下面的事：[/red]")
        for blocker in plan.blockers:
            console.print(f"  - {blocker}", markup=False)
        ctx.exit(1)
    console.print(f"将要改的那一行：{plan.change_line}", markup=False)
    if not confirm:
        console.print("[yellow]预演（没加 --confirm）：什么都没改。要真的归档，请用户本人加 --confirm 再运行。[/yellow]")
        return

    evidence = _user_proof_or_exit(
        ctx,
        control_root,
        summary=f"归档项目 {project_id}：登记表里的项目状态改成“已归档”，目录不搬",
        purpose="project-archive",
        subject=project_id,
        evidence_ref=approval_evidence_ref,
        action="归档",
    )
    try:
        change = apply_plan(app_ctx.workspace_root, plan)
    except ProjectLifecycleError as e:
        console.print(f"[red]归档失败: {e}[/red]")
        ctx.exit(1)

    record_status_change("project_archive", change, evidence)
    console.print(f"[green]项目已归档: {project_id}[/green]（目录没动；要改回在研：project reactivate {project_id}）")


@project_group.command(name="reactivate")
@click.argument("project_id")
@click.option("--confirm", is_flag=True, help="真的改回在研；不加只预演，什么都不改")
@click.option(
    "--approval-evidence-ref",
    default="",
    help="用户原话所在的位置，写成 user-confirmation:<用户消息的时间或编号>；已启用批准口令时改为在终端输入口令",
)
@click.pass_context
def cmd_reactivate(ctx: click.Context, project_id: str, confirm: bool, approval_evidence_ref: str) -> None:
    """把“已归档”的项目改回“在研”（CHG-SCPT-2026-652）：默认只预演；--confirm 只听用户本人。

    不是“已归档”的项目拒绝，并写明它现在是什么状态。
    """
    from auto_pm.application.core.project_lifecycle_service import (
        ProjectLifecycleError,
        apply_plan,
        plan_reactivate,
        record_status_change,
    )

    app_ctx: AppContext = ctx.obj
    if confirm:
        _refuse_agent_or_continue(ctx, "重新激活项目")
    plan = plan_reactivate(app_ctx.workspace_root, project_id)
    if plan.blockers:
        console.print("[red]拒绝: 不能重新激活：[/red]")
        for blocker in plan.blockers:
            console.print(f"  - {blocker}", markup=False)
        ctx.exit(1)
    console.print(f"将要改的那一行：{plan.change_line}", markup=False)
    if not confirm:
        console.print("[yellow]预演（没加 --confirm）：什么都没改。要真的改回在研，请用户本人加 --confirm 再运行。[/yellow]")
        return

    control_root = str(getattr(app_ctx, "control_root", "") or app_ctx.workspace_root)
    evidence = _user_proof_or_exit(
        ctx,
        control_root,
        summary=f"重新激活项目 {project_id}：登记表里的项目状态由“已归档”改回“在研”",
        purpose="project-reactivate",
        subject=project_id,
        evidence_ref=approval_evidence_ref,
        action="重新激活",
    )
    try:
        change = apply_plan(app_ctx.workspace_root, plan)
    except ProjectLifecycleError as e:
        console.print(f"[red]重新激活失败: {e}[/red]")
        ctx.exit(1)

    record_status_change("project_reactivate", change, evidence)
    console.print(f"[green]项目已改回在研: {project_id}[/green]")


@project_group.command(name="retrofit")
@click.argument("project_id")
@click.pass_context
def cmd_retrofit(ctx: click.Context, project_id: str) -> None:
    """为已有项目补全元数据文件（.copier-answers.yml 及 PLC 标志文件）"""
    app_ctx: AppContext = ctx.obj
    svc = ProjectService(app_ctx.workspace_root)
    proj = svc.get_project(project_id)

    if proj is None:
        console.print(f"[red]错误: 项目不存在: {project_id}[/red]")
        ctx.exit(1)

    # 1. 补全 .copier-answers.yml
    copier_answers_path = os.path.join(proj.path, ".copier-answers.yml")
    # TD-230：项目锚点已经在，运行身份就能解析，有冲突时先拒绝再写；锚点还没有时这条命令正是在建锚点，身份此时无从核对
    if os.path.isfile(copier_answers_path):
        require_runtime_identity(ctx, project_id)
    if os.path.isfile(copier_answers_path):
        console.print("[yellow]项目已有 .copier-answers.yml，跳过[/yellow]")
    else:
        # Generate .copier-answers.yml content
        # M3-Iter7: 统一从 core.constants 读取模板名映射
        template_name = get_template_name(proj.stack)
        content = {
            "_commit": "HEAD",
            "_src_path": f"templates/{template_name}",
            "project_id": proj.project_id,
            "project_name": proj.name,
            "description": proj.description,
            "version": proj.version,
        }
        try:
            from auto_pm.utils.file_utils import write_file
            write_file(copier_answers_path, yaml_dump(content, default_flow_style=False, allow_unicode=True))
            console.print(f"[green].copier-answers.yml 已创建: {copier_answers_path}[/green]")
        except Exception as e:
            console.print(f"[red]创建 .copier-answers.yml 失败: {e}[/red]")
            ctx.exit(1)

    # 2. 对 PLC 项目，补全标志文件（.plc.json/PM_SESSION/PRD）
    # H-8: 使用 PlcService 层而非直接调用 PlcRepairer（遵循 Phase 1 的 C-3 修复原则）
    if proj.stack == "plc":
        try:
            from auto_pm.plc.service import PlcService

            plc_svc = PlcService(app_ctx.workspace_root)
            repair_result = plc_svc.repair(proj.path, dry_run=False)
            console.print(
                f"[green]PLC 标志文件补全完成: "
                f"fixed={repair_result.fixed_count}, "
                f"skipped={repair_result.skipped_count}[/green]"
            )
        except Exception as e:
            console.print(f"[red]PLC 标志文件补全失败: {e}[/red]")


@project_group.command(name="snapshot")
@click.argument("project_id")
@click.option("--dry-run", is_flag=True, help="只核验工程规范基线（默认）")
@click.option("--apply", "apply_update", is_flag=True, help="明确采用已核实的库版本，并记录原版本与依据")
@click.option("--json", "output_json", is_flag=True, help="以 JSON 输出各规范编号、版本与结论")
@click.option("--candidate-dir", help="只读核验候选目录，须与 --dry-run 同用，禁止采用")
@click.option("--expected-manifest-sha256", help="独立可信回执中的清单 SHA-256，不能从候选自取")
@click.pass_context
def cmd_snapshot(
    ctx: click.Context, project_id: str, dry_run: bool, apply_update: bool, output_json: bool,
    candidate_dir: str | None, expected_manifest_sha256: str | None,
) -> None:
    """逐项核验 PM_SESSION 的 Spec Snapshot。默认只读，有未通过项返回 1。"""
    from pathlib import Path

    from auto_pm.application.core.pm_session_service import select_pm_session
    from auto_pm.domain.plc.spec_snapshot import SnapshotResult, check_project_snapshot

    if candidate_dir is not None or expected_manifest_sha256 is not None:
        from auto_pm.application.core.spec_candidate import check_candidate
        from auto_pm.ui.cli.caller_path import anchor_to_caller

        if not candidate_dir or not dry_run or apply_update:
            raise click.UsageError("候选预检必须指定 --candidate-dir 和 --dry-run，禁止 --apply")
        report = check_candidate(
            Path(ctx.obj.workspace_root), project_id, Path(anchor_to_caller(candidate_dir)),
            expected_manifest_sha256 or "",
        )
        if output_json:
            click.echo(json.dumps(report, ensure_ascii=False))
        else:
            click.echo(f"只读预检 {report['status']}，未采用、未修改绑定。")
            if report.get("schema_version") == 1:
                click.echo("仅核候选内容与适用性，完整源登记、检索包及责任信息未核验。未批准，禁止采用。")
            for check in report["checks"]:
                click.echo(f"{check['item']}: {check['status']} {check.get('reason', '')}".rstrip())
        if report["status"] != "passed":
            ctx.exit(1)
        return

    if dry_run and apply_update:
        raise click.UsageError("--dry-run 与 --apply 不能同时指定")
    app_ctx: AppContext = ctx.obj
    proj = ProjectService(app_ctx.workspace_root).get_project(project_id)
    if proj is None:
        result = SnapshotResult("unverified", f"项目不存在：{project_id}")
    else:
        if apply_update:
            require_runtime_identity(ctx, project_id)
        try:
            project = Path(proj.path).resolve()
            session = select_pm_session(project, project_id)
            if not session.resolve().is_relative_to(project):
                raise ValueError(f"PM_SESSION 位于工程目录外：{session}")
            result = check_project_snapshot(Path(app_ctx.workspace_root), session, apply=apply_update)
        except (ValueError, OSError) as exc:
            result = SnapshotResult("unverified", str(exc))
    if output_json:
        click.echo(json.dumps({**result.as_dict(), "dry_run": not apply_update}, ensure_ascii=False))
    else:
        if result.checks:
            table = Table(title="工程规范基线")
            for heading in ("规范编号", "工程版本", "登记版本", "正文版本", "核验结论"):
                table.add_column(heading)
            for check in result.checks:
                table.add_row(check.spec_id, check.snapshot_version or "未知", check.registry_version or "未知",
                              check.document_version or "—", check.detail)
            console.print(table)
        if result.detail:
            click.echo(result.detail)
        if result.updated:
            click.echo("已采用规范库版本，旧基线与采用依据已记入 PM_SESSION。")
        elif result.drifts:
            click.echo("可用 --apply 明确采用版本，所有工程引用均须可核实。")
    if result.status not in {"passed", "updated"}:
        ctx.exit(1)


@project_group.command(name="import")
@click.argument("path", type=CallerPath(exists=True, file_okay=False))
@click.option("--move", is_flag=True, help="移动而非复制（默认复制）")
@click.option("--force", is_flag=True, help="强制覆盖已存在的目标目录")
@click.option(
    "--business-line",
    "-bl",
    type=click.Choice(list(VALID_BUSINESS_LINES)),
    default=None,
    help="指定业务线（默认从项目编号前缀推断）",
)
@click.option(
    "--stack",
    type=click.Choice(["plc", "python"]),
    default=None,
    help="技术栈（默认按目录内容识别：有 .plc.json 是 plc，有 pyproject/setup 或 .py 文件是 python）",
)
@click.option(
    "--approval-evidence-ref",
    default="",
    help="--force 覆盖时必填：用户原话位置 user-confirmation:<用户消息的时间或编号>；已启用批准口令时改为在终端输入口令",
)
@click.pass_context
def cmd_import(
    ctx: click.Context,
    path: str,
    move: bool,
    force: bool,
    business_line: str | None,
    stack: str | None,
    approval_evidence_ref: str,
) -> None:
    """导入外部项目目录：落点和 project create 同一个函数（PLC 进 0100_PLC自动化，其余进 Python 在研目录）

    复制时不带源仓库的 .git（原仓库的历史和远端留在源目录）；--move 会连 .git 一起搬，并提示。
    """
    app_ctx: AppContext = ctx.obj
    source_path = os.path.abspath(path)
    dirname = os.path.basename(source_path)
    unfindable = unfindable_project_folder(dirname)  # TD-SW008-619：导入后的文件夹名就是源目录名
    if unfindable:
        console.print(f"[red]错误: {unfindable}[/red]")
        ctx.exit(1)

    # TD-SW008-563：先认技术栈；--stack 和目录内容对不上时拒绝，不猜
    detected = ProjectService(app_ctx.workspace_root).detect_stack(source_path)
    if stack is not None and detected != "unknown" and stack != detected:
        console.print(f"[red]错误: 指定了 --stack {stack}，但目录内容看起来是 {detected} 项目[/red]")
        ctx.exit(1)
    stack = stack or detected
    # TD-SW008-564、D-344：落点和 project create 同一个函数——PLC 进 0100_PLC自动化，其余（python、认不出的）进 Python 在研目录
    try:
        dest_root = resolve_project_destination(app_ctx.workspace_root, stack)
    except ProjectDestinationError as error:
        console.print(f"[red]错误: {error}[/red]")
        ctx.exit(1)
    dest_path = os.path.join(dest_root, dirname)

    # 先校验、后落盘（D2）：指定了业务线时，编号前缀必须在白名单；放在任何复制、移动、覆盖之前
    if business_line is not None:
        try:
            _, notice = resolve_business_line(
                ProjectService._extract_id_from_dirname(source_path),
                business_line,
                # TD-SW008-570：import 没有 --auto-id，不能让人去用它
                remedy="或把目录改名成“编号_名称”（如 SW-2026-901_工具名）再导入",
            )
        except InvalidBusinessLineError as e:
            console.print(f"[red]错误: {e}[/red]")
            ctx.exit(1)
        if notice:
            console.print(f"[yellow]提示: {notice}[/yellow]")

    svc = ProjectService(app_ctx.workspace_root)
    project_id = svc.import_project_id(source_path)
    ctx.with_resource(svc.reserve_project_destination(
        project_id, dest_path, replace=force, moving_from=source_path if move else None
    ))
    if os.path.exists(dest_path):
        if not force:
            console.print(f"[red]错误: 目标路径已存在: {dest_path}（使用 --force 覆盖）[/red]")
            ctx.exit(1)
        # 同类写法（TD-193 同类排查）：覆盖不再 rmtree 原目录，先整体搬进回收区，覆盖错了可以搬回
        from auto_pm.application.core.lease_handover_service import agent_markers
        from auto_pm.application.core.project_delete_guard import (
            ProjectDeleteError,
            overwrite_blockers,
            recycle_project,
            uncommitted_blockers,
        )

        # TD-208：覆盖等于把现有项目整个换掉，与 project delete 同一道门——agent 环境拒绝、项目还开着任务时拒绝
        markers = agent_markers(os.environ)
        if markers:
            console.print(
                f"[red]拒绝: --force 覆盖只听用户本人，当前环境带 agent 标记（{', '.join(markers)}）。"
                "请把完整命令交给用户，在用户自己的终端运行。[/red]"
            )
            ctx.exit(1)
        control_root = str(getattr(app_ctx, "control_root", "") or app_ctx.workspace_root)
        blockers = overwrite_blockers(control_root, dirname) + uncommitted_blockers(
            app_ctx.workspace_root, dest_path
        )
        if blockers:
            console.print(f"[red]拒绝: {dirname} 现在不能覆盖，先处理下面的事：[/red]")
            for blocker in blockers:
                console.print(f"  - {blocker}")
            ctx.exit(1)
        _user_proof_or_exit(
            ctx,
            control_root,
            summary=f"覆盖已有项目目录 {dirname}：原目录会搬进回收区",
            purpose="project-import-force",
            subject=dirname,
            evidence_ref=approval_evidence_ref,
            action="覆盖",
        )

        try:
            recycled = recycle_project(app_ctx.workspace_root, dest_path, dirname)
        except ProjectDeleteError as e:
            console.print(f"[red]覆盖失败: {e}[/red]")
            ctx.exit(1)
        console.print(f"[yellow]强制覆盖: {dest_path}（原目录已搬进回收区: {recycled}）[/yellow]")

    os.makedirs(os.path.dirname(dest_path), exist_ok=True)

    has_git = os.path.exists(os.path.join(source_path, ".git"))
    try:
        if move:
            shutil.move(source_path, dest_path)
            console.print(f"[green]项目已移动: {dest_path}[/green]")
            if has_git:
                console.print(
                    "[yellow]注意: 源目录的 .git 也一起搬进来了，在工作区里提交时会变成嵌入仓库。"
                    "要保留原仓库的历史和远端，改用复制（不加 --move）；不需要就删掉项目里的 .git。[/yellow]"
                )
        else:
            # TD-SW008-565：不复制 .git，免得在工作区里变成嵌入仓库、和原远端断开
            shutil.copytree(source_path, dest_path, ignore=shutil.ignore_patterns(".git"))
            console.print(f"[green]项目已复制: {dest_path}[/green]")
            if has_git:
                console.print(
                    f"[yellow]提示: 没有复制源仓库的 .git；原仓库的历史和远端还在 {source_path}[/yellow]"
                )
    except OSError as e:
        console.print(f"[red]导入失败: {e}[/red]")
        ctx.exit(1)

    # 导入后补全 .copier-answers.yml（如果仍缺少）
    try:
        svc.retrofit_project_by_path(dest_path, stack_hint=stack if stack != "unknown" else None)
        console.print("[green].copier-answers.yml 已补全[/green]")
    except FileExistsError:
        pass  # 已有 .copier-answers.yml，正常
    except Exception as e:
        console.print(f"[yellow]补全元数据失败: {e}[/yellow]")

    console.print(f"  项目编号: {project_id}")
    console.print(f"  技术栈: {stack}")
    console.print(f"  导入路径: {dest_path}")

    # 同步到 DB 缓存（如果 DB 已存在）
    db_path = os.path.join(app_ctx.workspace_root, ".auto-pm", "index.db")
    if os.path.isfile(db_path):
        try:
            from auto_pm.db.connection import DatabaseManager

            db = DatabaseManager(app_ctx.workspace_root)
            db.init_schema()
            svc_with_db = ProjectService(app_ctx.workspace_root, db=db)
            svc_with_db.sync_to_cache(force_full=True)
            console.print("[green]DB 缓存已同步[/green]")
        except Exception as e:
            console.print(f"[yellow]DB 缓存同步失败（不影响导入）: {e}[/yellow]")


@project_group.command(name="register")
@click.argument("project_id")
@click.option(
    "--path",
    "project_path",
    default=None,
    help="项目目录（工作区相对路径或绝对路径）；不给则在工作区内按项目编号查找",
)
@click.option(
    "--kind",
    type=click.Choice([value for value in KIND_LABELS if value]),
    default=None,
    help="项目性质：equipment 设备 / library 公共库 / test 测试 / tool 工具；不给写空（显示“未分类”）",
)
@click.option(
    "--status",
    type=click.Choice(list(USER_STATUSES)),
    default=None,
    help="项目状态：active 在研 / paused 暂停 / archived 已归档；不给写空（按“在研”）",
)
@click.option("--dry-run", is_flag=True, help="只显示将要登记的内容，不写登记表")
@click.pass_context
def cmd_register(
    ctx: click.Context, project_id: str, project_path: str | None, kind: str | None, status: str | None, dry_run: bool
) -> None:
    """把已有项目登记到工作区登记表（登记后 pm orient、批准、驾驶舱才认识它）"""
    from auto_pm.core.workspace_registry_service import (
        WorkspaceRegistryError,
        WorkspaceRegistryService,
    )

    app_ctx: AppContext = ctx.obj
    try:
        result = WorkspaceRegistryService(app_ctx.workspace_root).register(
            project_id, project_path, dry_run=dry_run, kind=kind or "", status=status or ""
        )
    except WorkspaceRegistryError as e:
        console.print(f"[red]登记失败: {e}[/red]")
        ctx.exit(1)

    mapping = result.mapping
    if result.already_registered:
        console.print(f"[green]项目已登记，未改动: {mapping.project_id} -> {mapping.project_root}[/green]")
        return
    if result.written:
        console.print(f"[green]项目已登记: {mapping.project_id}[/green]")
        console.print(
            "[yellow]提示: 登记表 SYS-2026-001_WorkspaceGovernance/workspace_registry.json 已改动、尚未提交。"
            "开 Run 之前请先把它提交（在控制根），再从新的提交建 .auto-pm/worktrees/ 下的隔离工位；"
            "否则这处改动会被当成范围外的改动，pm verify 会拒绝。[/yellow]"
        )
    else:
        console.print(f"[yellow]预览（--dry-run，未写入）: {mapping.project_id}[/yellow]")
    console.print(f"  项目目录: {mapping.project_root}")
    console.print(f"  控制项目: {mapping.control_project_id or '-'}")
    console.print(f"  运行版本目录: {mapping.runtime_root or '-'}")
    console.print(f"  项目性质: {kind_label(mapping.kind)}  项目状态: {status_label(mapping.status)}")


@project_group.group(name="hooks")
def hooks_group() -> None:
    """管理项目的 Git Pre-commit 提交门禁与自愈钩子"""
    pass


@hooks_group.command(name="install")
@click.argument("project_id")
@click.pass_context
def cmd_hooks_install(ctx: click.Context, project_id: str) -> None:
    """为已有项目安装 Git Pre-commit 提交门禁与自愈钩子"""
    app_ctx: AppContext = ctx.obj
    svc = ProjectService(app_ctx.workspace_root)
    proj = svc.get_project(project_id)

    if proj is None:
        console.print(f"[red]错误: 项目不存在: {project_id}[/red]")
        ctx.exit(1)

    require_runtime_identity(ctx, project_id)
    result = svc.install_git_hooks(proj.path)
    if result["success"]:
        console.print(f"[green]{result['message']}[/green]")
    else:
        console.print(f"[red]安装失败: {result['message']}[/red]")
        ctx.exit(1)


@hooks_group.command(name="uninstall")
@click.argument("project_id")
@click.pass_context
def cmd_hooks_uninstall(ctx: click.Context, project_id: str) -> None:
    """为已有项目卸载 Git Pre-commit 提交门禁钩子"""
    app_ctx: AppContext = ctx.obj
    svc = ProjectService(app_ctx.workspace_root)
    proj = svc.get_project(project_id)

    if proj is None:
        console.print(f"[red]错误: 项目不存在: {project_id}[/red]")
        ctx.exit(1)

    require_runtime_identity(ctx, project_id)
    result = svc.uninstall_git_hooks(proj.path)
    if result["success"]:
        console.print(f"[green]{result['message']}[/green]")
    else:
        console.print(f"[red]卸载失败: {result['message']}[/red]")
        ctx.exit(1)


@hooks_group.command(name="status")
@click.argument("project_id")
@click.pass_context
def cmd_hooks_status(ctx: click.Context, project_id: str) -> None:
    """查看项目 Git Pre-commit 提交门禁的安装状态"""
    app_ctx: AppContext = ctx.obj
    svc = ProjectService(app_ctx.workspace_root)
    proj = svc.get_project(project_id)

    if proj is None:
        console.print(f"[red]错误: 项目不存在: {project_id}[/red]")
        ctx.exit(1)

    installed = svc.is_git_hooks_installed(proj.path)
    if installed:
        console.print("[green]🟢 已激活 (auto-pm Pre-commit 提交门禁已装配)[/green]")
    else:
        console.print("[yellow]🟡 未激活 (未装配 Git 提交门禁)[/yellow]")


@project_group.command(name="takeover-preview")
@click.argument("project_id")
@click.option("--source-git", required=True, help="隔离的裸 Git 副本绝对路径")
@click.option("--source-commit", required=True, help="已核实来源的完整提交 SHA")
@click.option("--target", required=True, help="尚未创建的独立目标绝对路径")
@click.option("--business-file", multiple=True, required=True, help="项目内需求说明或流程图相对路径，可重复")
@click.option("--expected-review-sha256", help="独立留存的原审阅范围摘要，仅作一致性比对，不授予接手权限")
@click.option("--json", "output_json", is_flag=True, help="输出完整的只读审阅清单")
@click.pass_context
def cmd_takeover_preview(
    ctx: click.Context, project_id: str, source_git: str, source_commit: str, target: str,
    business_file: tuple[str, ...], expected_review_sha256: str | None, output_json: bool,
) -> None:
    """只读预演旧治理工程的独立接手，仅核对指定设计资料，不执行迁移。"""
    from pathlib import Path

    from auto_pm.application.core.takeover_preview import preview_takeover

    result = preview_takeover(
        project_id, Path(source_git), source_commit, Path(target), business_file,
        expected_review_sha256=expected_review_sha256,
    )
    click.echo(json.dumps(result, ensure_ascii=False, indent=None if output_json else 2))
    ctx.exit(1)
