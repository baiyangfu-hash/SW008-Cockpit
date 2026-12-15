"""PLC-HMI 概念映射：CLI 命令行入口（模板命令组（模板列表/应用））

像 PLC 的调试终端/工程师站，通过命令行直接操作功能块。
不经过 HMI 画面，直接调用 FB 或 SFB。

--- 原始注释 ---

template 子命令组 - Copier 模板管理

Commands:
    list                列出可用模板
    update <ID>         对已有项目执行 Copier 模板增量更新
"""

from __future__ import annotations

import os
from pathlib import Path

import click
from rich.console import Console
from rich.table import Table

from auto_pm.app_context import AppContext
from auto_pm.application.core.project_service import ProjectService
from auto_pm.application.core.template_library import (
    TemplateLibraryError,
    bind_template_library,
    clear_template_library,
    configured_template_library,
    resolve_template_dirs,
)
from auto_pm.application.core.template_service import (
    TemplateUpdateUnavailableError,
    resolve_template_service,
)
from auto_pm.ui.cli.caller_path import CallerPath
from auto_pm.ui.cli.runtime_identity_guard import require_runtime_identity

console = Console()


@click.group(name="template")
@click.pass_context
def template_group(ctx: click.Context) -> None:
    """模板管理 - 列表/更新（Copier）"""


@template_group.command(name="list")
@click.pass_context
def cmd_list(ctx: click.Context) -> None:
    """列出可用模板"""
    app_ctx: AppContext = ctx.obj
    try:
        tpl_svc = resolve_template_service(app_ctx.templates_dir)
    except TemplateLibraryError as e:
        console.print(f"[red]错误: {e}[/red]")
        ctx.exit(1)

    entries = tpl_svc.list_template_entries()
    if not entries:
        console.print(f"[yellow]未发现模板（模板目录: {app_ctx.templates_dir}）[/yellow]")
        return

    bundled_norm = os.path.normcase(os.path.realpath(app_ctx.templates_dir))
    table = Table(title=f"可用模板 ({len(entries)} 个)")
    table.add_column("模板名称", style="cyan")
    table.add_column("来源", style="green")
    table.add_column("路径", style="dim")

    for name, path in entries:
        parent_norm = os.path.normcase(os.path.realpath(os.path.dirname(path)))
        source = "内置模板" if parent_norm == bundled_norm else "外部模板仓"
        table.add_row(name, source, path)

    console.print(table)


@template_group.group(name="library")
def library_group() -> None:
    """管理独立分仓的只读外部模板库偏好"""


@library_group.command(name="set")
@click.argument("directory", type=CallerPath(exists=True, file_okay=False, path_type=Path))
def cmd_library_set(directory: Path) -> None:
    """绑定独立的外部只读模板库目录（禁止指向包含真实工程登记表的整仓）"""
    try:
        bound = bind_template_library(directory)
        tpl_svc = resolve_template_service()
    except TemplateLibraryError as e:
        console.print(f"[red]错误: {e}[/red]")
        raise click.exceptions.Exit(1) from e
    external_names = [
        name
        for name, path in tpl_svc.list_template_entries()
        if os.path.normcase(os.path.realpath(os.path.dirname(path)))
        == os.path.normcase(os.path.realpath(bound))
    ]
    console.print(f"[green]已绑定外部模板库: {bound}[/green]")
    console.print(f"  发现外部模板 ({len(external_names)} 个): {', '.join(external_names)}")


@library_group.command(name="show")
@click.pass_context
def cmd_library_show(ctx: click.Context) -> None:
    """查看当前模板库绑定与搜索路径"""
    app_ctx: AppContext = ctx.obj
    try:
        external = configured_template_library()
        dirs = resolve_template_dirs(app_ctx.templates_dir)
        tpl_svc = resolve_template_service(app_ctx.templates_dir)
    except TemplateLibraryError as e:
        console.print(f"[red]错误: {e}[/red]")
        ctx.exit(1)

    if external is None:
        console.print("[yellow]外部模板库: 未绑定（仅使用内置起步模板）[/yellow]")
    else:
        console.print(f"[green]外部模板库: {external}[/green]")
    console.print(f"  搜索顺序: {' -> '.join(str(d) for d in dirs)}")
    console.print(f"  可用模板: {', '.join(tpl_svc.list_templates()) or '（无）'}")


@library_group.command(name="clear")
def cmd_library_clear() -> None:
    """清除外部模板库绑定，恢复仅使用内置模板"""
    clear_template_library()
    console.print("[green]已清除外部模板库绑定，恢复仅使用内置起步模板。[/green]")


@template_group.command(name="update")
@click.argument("project_id")
@click.option("--overwrite", is_flag=True, help="覆盖冲突文件")
@click.pass_context
def cmd_update(
    ctx: click.Context, project_id: str, overwrite: bool
) -> None:
    """对已有项目执行 Copier 模板增量更新"""
    app_ctx: AppContext = ctx.obj

    proj_svc = ProjectService(app_ctx.workspace_root)
    proj = proj_svc.get_project(project_id)
    if proj is None:
        console.print(f"[red]错误: 项目不存在: {project_id}[/red]")
        ctx.exit(1)

    require_runtime_identity(ctx, project_id)
    try:
        tpl_svc = resolve_template_service(app_ctx.templates_dir)
        tpl_svc.update_template(proj.path, overwrite=overwrite)
        console.print(f"[green]模板更新成功: {proj.path}[/green]")
    except TemplateLibraryError as e:
        console.print(f"[red]错误: {e}[/red]")
        ctx.exit(1)
    except FileNotFoundError as e:
        console.print(f"[red]错误: {e}[/red]")
        console.print("[yellow]项目缺少 .copier-answers.yml，无法增量更新[/yellow]")
        ctx.exit(1)
    except TemplateUpdateUnavailableError as e:
        console.print(f"[red]模板更新做不了: {e}[/red]")
        ctx.exit(1)
    except Exception as e:
        console.print(f"[red]更新失败: {e}[/red]")
        ctx.exit(1)
