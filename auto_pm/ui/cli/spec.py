"""PLC-HMI 概念映射：CLI 命令行入口（规范命令组（check/index/frontmatter/report））

像 PLC 的调试终端/工程师站，通过命令行直接操作功能块。
不经过 HMI 画面，直接调用 FB 或 SFB。

--- 原始注释 ---

规范管理命令组 - 整合自 specmgr 工具（SW-2026-006）

提供规范检查、索引生成、frontmatter 同步、健康报告能力。

每个子命令的 --workspace/-w 参数为可选，未指定时回退到全局 auto-pm -w
（通过 ctx.obj/AppContext 继承），统一 -w 语义。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import click
from rich.console import Console

from auto_pm.application.core.project_specification import _source_id
from auto_pm.domain.spec.core.checker_base import CheckResult, Severity
from auto_pm.domain.spec.core.config import CHECK_SCOPES, WorkspaceConfig, load_config
from auto_pm.domain.spec.core.scanner import SpecScanner
from auto_pm.domain.spec.core.vault import (
    LEGACY_VAULT_DIR,
    SpecVaultError,
    bind_spec_vault,
    clear_spec_vault,
    read_registry_file,
    read_selected_document,
    read_vault_registry,
    resolve_spec_vault,
)
from auto_pm.domain.spec.services.check_svc import CheckService
from auto_pm.domain.spec.services.fix_svc import FixResult, can_auto_fix
from auto_pm.domain.spec.services.frontmatter_svc import FrontmatterService
from auto_pm.domain.spec.services.index_svc import IndexService
from auto_pm.domain.spec.services.report_svc import ReportService
from auto_pm.ui.cli.approval_pin import refuse_agent_approval
from auto_pm.ui.cli.caller_path import CallerPath, anchor_to_caller
from auto_pm.ui.cli.runtime_identity_guard import check_selected_workspace

console = Console()

# Obsidian 规范库只能由用户批准后改写（AGENTS.md 知识库迭代铁律）；agent 会话没有用户原话凭据就拒绝。
SPEC_WRITE_ACTION = "改写 Obsidian 规范库（索引、frontmatter、自动修复）"
_LEGACY_SPEC_DOMAINS = (
    "01_项目管理域", "02_Python开发域", "03_PLC自动化域", "04_驾驶舱与全栈域", "05_跨域工具规范",
)

_SEVERITY_ICONS = {Severity.ERROR: "🔴", Severity.WARNING: "🟡", Severity.INFO: "🟢"}
_SEVERITY_COLORS = {Severity.ERROR: "red", Severity.WARNING: "yellow", Severity.INFO: "green"}
_SEVERITY_LABELS = {Severity.ERROR: "错误", Severity.WARNING: "警告", Severity.INFO: "提示"}
_ASCII_SEVERITY_ICONS = {
    Severity.ERROR: "[ERR]",
    Severity.WARNING: "[WARN]",
    Severity.INFO: "[INFO]",
}


def _iter_registry_specs(registry: dict[str, object]) -> list[tuple[str, dict[str, object]]]:
    specs = registry.get("specs", {})
    if not isinstance(specs, dict):
        return []
    return [
        (spec_id, spec)
        for spec_id, spec in specs.items()
        if isinstance(spec_id, str) and isinstance(spec, dict)
    ]


def _supports_unicode_output() -> bool:
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    try:
        "🟡✅⏭️🔧".encode(encoding)
    except (LookupError, UnicodeEncodeError):
        return False
    return True


def _is_non_spec_artifact(md_file: Path) -> bool:
    normalized_parts = {part.replace("\\", "/") for part in md_file.parts}
    return bool(
        {
            "04_变更管理",
            "01_变更单",
            "02_变更记录",
        }
        & normalized_parts
    )


def _is_shared_spec_candidate(path: Path, root: Path, scanner: SpecScanner) -> bool:
    relative = path.relative_to(root)
    if any(part.startswith(".") for part in relative.parts):
        return False
    try:
        resolved = path.resolve()
        if not resolved.is_relative_to(root) or not resolved.is_file():
            return False
    except (OSError, RuntimeError):
        return False
    if relative.parts[0] in _LEGACY_SPEC_DOMAINS or scanner.extract_spec_number(path):
        return True
    metadata = scanner.extract_frontmatter(resolved) or {}
    return isinstance(metadata.get("spec_id"), str) and bool(metadata["spec_id"].strip())


def _should_skip_schema_mismatch(spec: dict[str, object]) -> bool:
    lifecycle = str(spec.get("lifecycle", "")).lower()
    canonical_path = str(spec.get("canonical_path", "")).replace("\\", "/")
    return lifecycle in {"deprecated", "archived", "history"} or "/_archive/" in f"/{canonical_path}"


def _is_allowed_duplicate_dir(prefix: str, dirs: list[str]) -> bool:
    return prefix == "01" and set(dirs).issubset({"01_启动", "01_需求与设计"})


def _resolve_workspace(workspace: str | None, ctx: click.Context | None = None) -> Path:
    """解析工作空间路径并校验存在性。

    支持从 ctx.obj (AppContext) 回退全局 -w，统一 -w 语义：
    spec 子命令 -w 优先 > 全局 -w > 报错。
    """
    if workspace is None and ctx is not None:
        # spec 子命令未指定 -w 时，回退到全局 -w（通过 AppContext）
        app_ctx = ctx.obj
        if app_ctx is not None and hasattr(app_ctx, "workspace_root"):
            workspace = app_ctx.workspace_root
    if workspace is None:
        console.print(
            "[red]错误: 必须通过 -w 指定工作空间根目录（全局 auto-pm -w 或 spec 子命令 -w）[/red]"
        )
        raise SystemExit(1)
    ws = Path(workspace).resolve()
    if not ws.exists():
        console.print(f"[red]错误: 工作空间路径不存在: {workspace}[/red]")
        raise SystemExit(1)
    return ws


def _load_ws_config(config_path: Path | None, workspace: Path, *, writing: bool = False) -> WorkspaceConfig | None:
    """加载工作空间配置文件(YAML)。返回 None 表示用默认配置。"""
    if config_path is None:
        return WorkspaceConfig(workspace=workspace, workspace_writes_only=True) if writing else None
    if not config_path.exists():
        console.print(f"[red]错误: 配置文件不存在: {config_path}[/red]")
        raise SystemExit(1)
    cfg = load_config(config_path)
    # 用 -w 指定的 workspace 覆盖 config 中的 workspace(-w 优先)
    cfg.workspace = workspace
    cfg.workspace_writes_only = writing
    if writing:
        cfg.guard_write(cfg.full_registry_path)
    return cfg


class _SpecGroup(click.Group):
    def invoke(self, ctx: click.Context) -> object:
        try:
            return super().invoke(ctx)
        except (SpecVaultError, OSError) as error:
            raise click.ClickException(str(error)) from error


@click.group(name="spec", cls=_SpecGroup)
def spec_group() -> None:
    """规范管理 - 检查/索引/frontmatter/报告（整合自 specmgr）"""


@spec_group.group(name="vault")
def vault_group() -> None:
    """管理当前用户为各工作空间共用的只读规范库。"""


@vault_group.command(name="set")
@click.argument("directory", type=CallerPath(exists=True, file_okay=False, path_type=Path))
def set_vault(directory: Path) -> None:
    """选用包含 spec_registry.json 的规范库目录。"""
    bind_spec_vault(directory)
    click.echo(f"已选用只读规范库 {directory}")


@vault_group.command(name="show")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 输出当前路径和状态")
@click.pass_context
def show_vault(ctx: click.Context, as_json: bool) -> None:
    """显示当前工作空间使用的规范库和可读状态。"""
    vault = resolve_spec_vault(_resolve_workspace(None, ctx))
    status = vault.status()
    if as_json:
        details = {
            "root": str(vault.root),
            "registry_path": str(vault.registry_path),
            "bound": vault.bound,
            "status": status,
        }
        click.echo(json.dumps(details, ensure_ascii=False))
    else:
        label = {"ready": "可读取", "unreadable": "无法读取", "unconfigured": "未配置"}[status]
        click.echo(f"{label}  {vault.registry_path}")


@vault_group.command(name="read")
@click.argument("spec_id")
@click.option("--json", "as_json", is_flag=True, help="输出来源、版本、原文件摘要和完整 Markdown 文本")
def read_vault_spec(spec_id: str, as_json: bool) -> None:
    """按完整编号只读查阅已选规范库的原文，不判断工程适用性，不采纳或授权。"""
    document = read_selected_document(spec_id)
    source_id = _source_id(document.vault)
    if as_json:
        click.echo(json.dumps({
            "spec_id": spec_id, "version": document.version, "document_version": document.document_version,
            "source": "external", "source_id": source_id, "relative_path": document.relative_path,
            "sha256": document.sha256, "text": document.text,
            "read_only": True, "project_applicability": "not_evaluated",
            "adoption_granted": False, "execution_granted": False,
        }, ensure_ascii=False))
        return
    click.echo(f"{spec_id}  登记版本 {document.version}  文件版本 {document.document_version or '未声明'}")
    click.echo(f"外部只读规范库 {source_id}  {document.relative_path}")
    click.echo(f"原文件 SHA-256  {document.sha256}")
    click.echo("仅供查阅，未判断工程适用性，不构成正式采用或工单授权。")
    click.echo("── Markdown 全文 ──")
    click.echo(document.text.replace("\r\n", "\n").replace("\r", "\n"), nl=False)


@vault_group.command(name="clear")
def clear_vault() -> None:
    """取消当前用户的规范库绑定。"""
    clear_spec_vault()
    click.echo("已清除规范库绑定")


@spec_group.command(name="check")
@click.option("--workspace", "-w", default=None, type=CallerPath(file_okay=False), help="工作空间根目录（未指定时回退全局 -w）")
@click.option("--fix", "auto_fix", is_flag=True, help="自动修复可修复的问题（SHC-002/007）")
@click.option("--dry-run", is_flag=True, help="仅预览修复操作，不实际修改文件")
@click.option("--format", "fmt", type=click.Choice(["table", "json"]), default="table", help="输出格式")
@click.option("--check-id", "-c", multiple=True, help="只运行指定检查项（如 -c SHC-001）")
@click.option(
    "--severity",
    type=click.Choice(["error", "warning", "info"]),
    default="info",
    help="最低严重级别",
)
@click.option("--scope", type=click.Choice(CHECK_SCOPES), default="workspace", help="检查范围")
@click.option(
    "--project-root",
    type=CallerPath(path_type=Path),
    help="项目根目录，scope=project 时必填",
)
@click.option(
    "--config",
    "config_path",
    type=CallerPath(path_type=Path),
    default=None,
    help="工作空间配置文件路径(YAML，含 spec_dirs/registry_path/output_paths)",
)
@click.option("--quiet", is_flag=True, help="只输出 ERROR 级别结果 + 退出码")
@click.option("--verbose", "-v", is_flag=True, help="显示详细 diff 信息（版本差异/文件路径等）")
@click.option(
    "--approval-evidence-ref",
    "approval_evidence_ref",
    default="",
    help="agent 会话改写规范库时必填：用户原话位置 user-confirmation:<用户消息的时间或编号>；用户本人在终端运行可不填",
)
@click.pass_context
def cmd_check(
    ctx: click.Context,
    workspace: str | None,
    auto_fix: bool,
    dry_run: bool,
    fmt: str,
    check_id: tuple[str, ...],
    severity: str,
    scope: str,
    project_root: Path | None,
    config_path: Path | None,
    quiet: bool,
    verbose: bool,
    approval_evidence_ref: str,
) -> None:
    """运行规范健康检查（SHC-001~010）；--fix 会改写规范库文件"""
    ws = _resolve_workspace(workspace, ctx)
    if auto_fix and not dry_run:
        if config_path is None:
            resolve_spec_vault(ws).guard_write()
        refuse_agent_approval(SPEC_WRITE_ACTION, approval_evidence_ref)
        check_selected_workspace(ctx, ws)
    ws_config = _load_ws_config(config_path, ws, writing=auto_fix and not dry_run)

    resolved_project_root: Path | None = None
    if scope == "project":
        if project_root is None:
            console.print("[red]错误: scope=project 时必须通过 --project-root 指定项目根目录[/red]")
            raise SystemExit(1)
        resolved_project_root = project_root.resolve()
        if not resolved_project_root.exists():
            console.print(f"[red]错误: 项目根目录不存在: {project_root}[/red]")
            raise SystemExit(1)
        try:
            resolved_project_root.relative_to(ws)
        except ValueError:
            console.print("[red]错误: 项目根目录必须位于工作空间内部[/red]")
            raise SystemExit(1)

    svc = CheckService(ws, config=ws_config)
    output = svc.run(
        check_ids=list(check_id) or None,
        min_severity=Severity[severity.upper()],
        auto_fix=auto_fix,
        dry_run=dry_run,
        scope=scope,
        project_root=resolved_project_root,
    )

    if quiet:
        # quiet 模式:只输出 ERROR 级别结果
        error_results = [r for r in output.results if r.severity == Severity.ERROR]
        if fmt == "json":
            _output_check_json(error_results, None)
        else:
            for r in error_results:
                console.print(f"[red]ERROR [{r.check_id}]: {r.message}[/red]")
    elif fmt == "json":
        _output_check_json(output.results, output.fix_results, verbose=verbose)
    else:
        _output_check_table(output.results, output.fix_results, auto_fix, verbose=verbose)

    raise SystemExit(output.exit_code)


def _output_check_json(
    results: list[CheckResult],
    fix_results: list[FixResult] | None = None,
    verbose: bool = False,
) -> None:
    data: list[dict[str, object]] = [
        {
            "check_id": r.check_id,
            "severity": r.severity.name,
            "message": r.message,
            "details": r.details,
            "fix_suggestion": r.fix_suggestion,
            "auto_fixable": can_auto_fix(r),
        }
        for r in results
    ]
    out: dict[str, object] = {"check_results": data}
    if verbose:
        out["verbose"] = True
        out["summary"] = {
            "total": len(results),
            "error": sum(1 for r in results if r.severity == Severity.ERROR),
            "warning": sum(1 for r in results if r.severity == Severity.WARNING),
            "info": sum(1 for r in results if r.severity == Severity.INFO),
        }
    if fix_results is not None:
        out["fix_results"] = [
            {"check_id": fr.check_id, "applied": fr.applied, "message": fr.message}
            for fr in fix_results
        ]
    click.echo(json.dumps(out, ensure_ascii=False, indent=2))


def _output_check_table(
    results: list[CheckResult],
    fix_results: list[FixResult] | None = None,
    show_fix: bool = False,
    verbose: bool = False,
) -> None:
    unicode_output = _supports_unicode_output()
    severity_icons = (
        _SEVERITY_ICONS if unicode_output else _ASCII_SEVERITY_ICONS
    )
    summary_icons = ("🔴", "🟡", "🟢") if unicode_output else ("E", "W", "I")
    status_icons = ("✅", "⏭️") if unicode_output else ("OK", "SKIP")

    if not results:
        console.print("[green]✅ 所有检查通过！[/green]" if unicode_output else "[green]所有检查通过[/green]")
        return

    # verbose 模式：按 check_id 分组显示
    if verbose:
        from collections import defaultdict
        grouped: dict[str, list[CheckResult]] = defaultdict(list)
        for r in results:
            grouped[r.check_id].append(r)

        for check_id, items in sorted(grouped.items()):
            console.print(f"\n[bold cyan]{'─' * 60}[/bold cyan]")
            console.print(f"[bold cyan]  [{check_id}] 共 {len(items)} 项[/bold cyan]")
            for i, r in enumerate(items, 1):
                icon = severity_icons[r.severity]
                color = _SEVERITY_COLORS[r.severity]
                console.print(f"  [{color}]{icon} #{i} {r.message}[/{color}]")
                if r.details:
                    for detail_line in r.details.split("\n"):
                        console.print(f"     [dim]│ {detail_line}[/dim]")
                if r.fix_suggestion:
                    console.print(f"     [cyan]└ 建议: {r.fix_suggestion}[/cyan]")
        console.print(f"\n[bold cyan]{'─' * 60}[/bold cyan]")
    else:
        for r in results:
            icon = severity_icons[r.severity]
            label = _SEVERITY_LABELS[r.severity]
            color = _SEVERITY_COLORS[r.severity]
            fixable_tag = " [可自动修复]" if show_fix and can_auto_fix(r) else ""
            console.print(f"[{color}]  {icon} {label}: {r.message}{fixable_tag}[/{color}]")
            if r.details:
                console.print(f"[dim]    详情: {r.details}[/dim]")
            if r.fix_suggestion:
                console.print(f"[cyan]    建议: {r.fix_suggestion}[/cyan]")

    console.print("")
    console.print("-" * 60)

    error_count = sum(1 for r in results if r.severity == Severity.ERROR)
    warning_count = sum(1 for r in results if r.severity == Severity.WARNING)
    info_count = sum(1 for r in results if r.severity == Severity.INFO)

    console.print(
        f"  汇总: {summary_icons[0]} 错误 {error_count} | {summary_icons[1]} 警告 {warning_count} | "
        f"{summary_icons[2]} 提示 {info_count} | 共 {len(results)} 项"
    )

    if fix_results is not None:
        console.print("")
        fix_title = "  🔧 修复结果:" if unicode_output else "  修复结果:"
        console.print(f"[bright_cyan]{fix_title}[/bright_cyan]")
        applied_count = 0
        for fr in fix_results:
            status_icon = status_icons[0] if fr.applied else status_icons[1]
            console.print(f"    {status_icon} [{fr.check_id}] {fr.message}")
            if fr.applied:
                applied_count += 1
        console.print(
            f"  修复汇总: {status_icons[0]} 已修复 {applied_count} | "
            f"{status_icons[1]} 跳过 {len(fix_results) - applied_count}"
        )


@spec_group.command(name="index")
@click.option("--workspace", "-w", default=None, type=CallerPath(file_okay=False), help="工作空间根目录（未指定时回退全局 -w）")
@click.option(
    "--domain",
    type=click.Choice(["pm", "plc", "python", "all"]),
    default="all",
    help="只生成指定域（默认 all）",
)
@click.option(
    "--config",
    "config_path",
    type=CallerPath(path_type=Path),
    default=None,
    help="工作空间配置文件路径(YAML，含 spec_dirs/registry_path/output_paths)",
)
@click.option("--quiet", is_flag=True, help="只输出错误信息，不输出成功生成结果")
@click.option(
    "--approval-evidence-ref",
    "approval_evidence_ref",
    default="",
    help="agent 会话改写规范库时必填：用户原话位置 user-confirmation:<用户消息的时间或编号>；用户本人在终端运行可不填",
)
@click.pass_context
def cmd_index(
    ctx: click.Context,
    workspace: str | None,
    domain: str,
    config_path: Path | None,
    quiet: bool,
    approval_evidence_ref: str,
) -> None:
    """生成规范索引文件（会改写规范库里的索引文件）"""
    ws = _resolve_workspace(workspace, ctx)
    if config_path is None:
        resolve_spec_vault(ws).guard_write()
    refuse_agent_approval(SPEC_WRITE_ACTION, approval_evidence_ref)
    check_selected_workspace(ctx, ws)
    ws_config = _load_ws_config(config_path, ws, writing=True)
    svc = IndexService(ws, config=ws_config)
    domains = None if domain == "all" else [domain]
    output = svc.run(domains=domains)

    if quiet:
        # quiet 模式:只输出错误
        for err in output.errors:
            console.print(f"[red]{err}[/red]")
        return

    unicode_output = _supports_unicode_output()
    ok_icon = "✅" if unicode_output else "[OK]"
    fail_icon = "❌" if unicode_output else "[FAIL]"

    for f in output.generated_files:
        console.print(f"[green]{ok_icon} 已生成: {f}[/green]")

    for err in output.errors:
        console.print(f"[red]{fail_icon} 生成失败: {err}[/red]")


@spec_group.command(name="frontmatter")
@click.option("--workspace", "-w", default=None, type=CallerPath(file_okay=False), help="工作空间根目录（未指定时回退全局 -w）")
@click.option("--fix", is_flag=True, help="实际执行写入（默认仅预览）")
@click.option("--spec-id", default=None, help="只处理指定规范")
@click.option(
    "--config",
    "config_path",
    type=CallerPath(path_type=Path),
    default=None,
    help="工作空间配置文件路径(YAML，含 spec_dirs/registry_path/output_paths)",
)
@click.option("--quiet", is_flag=True, help="只输出错误信息，不输出扫描/预览结果")
@click.option(
    "--approval-evidence-ref",
    "approval_evidence_ref",
    default="",
    help="agent 会话改写规范库时必填：用户原话位置 user-confirmation:<用户消息的时间或编号>；用户本人在终端运行可不填",
)
@click.pass_context
def cmd_frontmatter(
    ctx: click.Context,
    workspace: str | None,
    fix: bool,
    spec_id: str | None,
    config_path: Path | None,
    quiet: bool,
    approval_evidence_ref: str,
) -> None:
    """检查/同步规范 frontmatter

    默认仅预览将添加的 frontmatter；使用 --fix 实际写入。
    """
    ws = _resolve_workspace(workspace, ctx)
    if fix:
        if config_path is None:
            resolve_spec_vault(ws).guard_write()
        refuse_agent_approval(SPEC_WRITE_ACTION, approval_evidence_ref)
        check_selected_workspace(ctx, ws)
    ws_config = _load_ws_config(config_path, ws, writing=fix)
    svc = FrontmatterService(ws, config=ws_config)
    items = svc.preview(spec_id=spec_id)

    if quiet:
        # quiet 模式:只输出 error 项
        for item in items:
            if item.status == "error":
                console.print(f"[red]ERROR: {item.spec_id} 处理失败[/red]")
        return

    if not items:
        console.print("[yellow]没有需要处理的规范文件[/yellow]")
        return

    unicode_output = _supports_unicode_output()
    warn_icon = "⚠️" if unicode_output else "[WARN]"
    fail_icon = "❌" if unicode_output else "[FAIL]"
    write_icon = "📝" if unicode_output else "[WRITE]"

    mode = "实际修改" if fix else "DRY-RUN（仅预览）"
    pending_count = sum(1 for i in items if i.status == "pending")
    console.print(f"扫描到 {len(items)} 个规范，其中 {pending_count} 个需要添加frontmatter")
    console.print(f"模式: {mode}")
    console.print("-" * 50)

    for item in items:
        if item.status == "skipped":
            if item.is_deprecated:
                continue
            if item.has_frontmatter:
                continue
            if not item.file_exists:
                console.print(f"[yellow]  {warn_icon} 文件不存在: {item.file_path}[/yellow]")
            continue

        if item.status == "error":
            console.print(f"[red]  {fail_icon} 处理失败: {item.spec_id}[/red]")
            continue

        if item.status == "pending":
            if not fix:
                console.print(f"[cyan]  [DRY-RUN] 将添加frontmatter到: {item.spec_id}[/cyan]")
                preview = item.new_frontmatter[:80]
                console.print(f"    {preview}...")
            else:
                console.print(f"[green]  {write_icon} 添加frontmatter到: {item.spec_id}[/green]")

    if fix and pending_count > 0:
        pending_items = [i for i in items if i.status == "pending"]
        result = svc.apply(pending_items)
        console.print("-" * 50)
        console.print(
            f"[green]完成！修改: {result.modified_count}, "
            f"跳过: {result.skipped_count}, "
            f"错误: {result.error_count}[/green]"
        )
    else:
        skipped = sum(1 for i in items if i.status == "skipped")
        errors = sum(1 for i in items if i.status == "error")
        console.print("-" * 50)
        console.print(
            f"[cyan]预览完成！待修改: {pending_count}, "
            f"跳过: {skipped}, "
            f"错误: {errors}[/cyan]"
        )


@spec_group.command(name="report")
@click.option("--workspace", "-w", default=None, type=CallerPath(file_okay=False), help="工作空间根目录（未指定时回退全局 -w）")
@click.option("--output", "-o", required=True, type=CallerPath(dir_okay=False, path_type=Path), help="规范库外的输出文件路径")
@click.option(
    "--format",
    "fmt",
    type=click.Choice(["markdown", "json"]),
    default="markdown",
    help="输出格式",
)
@click.option(
    "--config",
    "config_path",
    type=CallerPath(path_type=Path),
    default=None,
    help="工作空间配置文件路径(YAML，含 spec_dirs/registry_path/output_paths)",
)
@click.option("--quiet", is_flag=True, help="成功时不输出，仅失败时输出错误")
@click.option(
    "--approval-evidence-ref",
    expose_value=False,
    hidden=True,
)
@click.pass_context
def cmd_report(
    ctx: click.Context,
    workspace: str | None,
    output: Path,
    fmt: str,
    config_path: Path | None,
    quiet: bool,
) -> None:
    """生成规范元数据汇总报告"""
    ws = _resolve_workspace(workspace, ctx)
    if output.resolve().is_relative_to((ws / LEGACY_VAULT_DIR).resolve()):
        raise SpecVaultError("工作空间规范库为只读，请将 --output 指向库外文件。")
    ws_config = _load_ws_config(config_path, ws)
    svc = ReportService(ws, config=ws_config)
    result = svc.generate(fmt=fmt, output_path=output)

    if quiet:
        # quiet 模式:成功时无输出
        return

    ok_icon = "✅" if _supports_unicode_output() else "[OK]"
    console.print(f"[green]{ok_icon} 报告已生成: {result.output_path}[/green]")


@spec_group.command(name="lint")
@click.option("--workspace", "-w", default=None, type=CallerPath(file_okay=False), help="工作空间根目录（未指定时回退全局 -w）")
@click.option(
    "--rule",
    "-r",
    multiple=True,
    type=click.Choice(["orphan_file", "path_drift", "schema_mismatch", "duplicate_dir", "stale_root", "all"]),
    default=("all",),
    help="指定检查规则（默认 all）",
)
@click.option("--format", "fmt", type=click.Choice(["table", "json"]), default="table", help="输出格式")
@click.option(
    "--config",
    "config_path",
    type=CallerPath(path_type=Path),
    default=None,
    help="工作空间配置文件路径",
)
@click.pass_context
def cmd_lint(
    ctx: click.Context,
    workspace: str | None,
    rule: tuple[str, ...],
    fmt: str,
    config_path: Path | None,
) -> None:
    """规范注册表专项 lint 检查（5条注册表级规则）

    \b
    规则说明:
      orphan_file    - 物理存在但未在 spec_registry.json 注册的 .md 文件
      path_drift     - canonical_path 与实际物理文件位置不一致的规范
      schema_mismatch- frontmatter 缺少必要字段（spec_id/title/lifecycle）的规范
      duplicate_dir  - 项目目录中存在重复编号目录（如 3个 04_前缀）
      stale_root     - spec_registry.json 中 workspace_root 与实际工作空间不符
    """
    ws = _resolve_workspace(workspace, ctx)
    ws_config = _load_ws_config(config_path, ws)

    config = ws_config or WorkspaceConfig(workspace=ws)
    vault = config.vault
    if vault is not None:
        registry = read_vault_registry(vault)
    else:
        registry = read_registry_file(config.full_registry_path)
    shared = vault is not None and vault.bound
    run_all = "all" in rule
    issues: list[dict[str, str]] = []

    # ── LINT-001: stale_root ──────────────────────────────────────────────
    if (run_all or "stale_root" in rule) and not shared:
        stored_root = str(registry.get("workspace_root", ""))
        stored_path = Path(stored_root)
        if stored_path != ws:
            issues.append({
                "rule": "LINT-001/stale_root",
                "severity": "ERROR",
                "message": "workspace_root 路径过期",
                "detail": f"registry 中: {stored_root!r} | 实际应为: {ws}",
                "suggestion": f'将 spec_registry.json 中 workspace_root 改为 "{ws}"',
            })

    # ── LINT-002: orphan_file ─────────────────────────────────────────────
    if run_all or "orphan_file" in rule:
        if vault is not None and vault.bound:
            spec_dirs = [vault.root]
            display_root = vault.root
        elif ws_config is not None:
            spec_dirs = config.full_spec_dirs
            display_root = ws
        else:
            spec_dirs = [ws / LEGACY_VAULT_DIR / name for name in _LEGACY_SPEC_DOMAINS]
            display_root = ws
        scanner = SpecScanner(ws, config=config)
        registered_paths: set[Path] = set()
        for _spec_id, spec in _iter_registry_specs(registry):
            cp = spec.get("canonical_path", "")
            if isinstance(cp, str) and cp:
                registered_paths.add(config.resolve_document(cp))

        for spec_dir in spec_dirs:
            if not spec_dir.exists():
                continue
            for md_file in spec_dir.rglob("*.md"):
                if md_file.name.startswith("00_INDEX"):
                    continue
                if _is_non_spec_artifact(md_file):
                    continue
                if shared and not _is_shared_spec_candidate(md_file, display_root, scanner):
                    continue
                resolved = md_file.resolve()
                if resolved not in registered_paths:
                    issues.append({
                        "rule": "LINT-002/orphan_file",
                        "severity": "WARNING",
                        "message": "孤立规范文件（未在 registry 注册）",
                        "detail": str(md_file.relative_to(display_root)) if md_file.is_relative_to(display_root) else str(md_file),
                        "suggestion": "在 spec_registry.json 中添加对应注册条目，或移入 _archive/",
                    })

    # ── LINT-003: path_drift ──────────────────────────────────────────────
    if run_all or "path_drift" in rule:
        for spec_id, spec in _iter_registry_specs(registry):
            cp = spec.get("canonical_path", "")
            if not isinstance(cp, str) or not cp:
                continue
            full_path = config.resolve_document(cp)
            if not full_path.exists():
                issues.append({
                    "rule": "LINT-003/path_drift",
                    "severity": "ERROR",
                    "message": f"[{spec_id}] canonical_path 对应文件不存在（路径漂移）",
                    "detail": str(cp),
                    "suggestion": "更新 canonical_path 到文件实际位置，或恢复文件",
                })

    # ── LINT-004: schema_mismatch ─────────────────────────────────────────
    if run_all or "schema_mismatch" in rule:
        import re

        required_fields = {"spec_id", "title", "lifecycle"}
        # 同时接受新旧字段名
        field_aliases = {"spec_id": {"spec_id", "id"}, "title": {"title", "name"}, "lifecycle": {"lifecycle", "status"}}

        for spec_id, spec in _iter_registry_specs(registry):
            cp = spec.get("canonical_path", "")
            if not isinstance(cp, str) or not cp:
                continue
            if _should_skip_schema_mismatch(spec):
                continue
            full_path = config.resolve_document(cp)
            if not full_path.exists():
                continue
            try:
                text = full_path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                issues.append({
                    "rule": "LINT-004/schema_mismatch",
                    "severity": "WARNING",
                    "message": f"[{spec_id}] 不是合法 UTF-8，无法检查 YAML frontmatter",
                    "detail": str(cp),
                    "suggestion": "用 UTF-8 重新保存该文件",
                })
                continue
            if not text.startswith("---"):
                issues.append({
                    "rule": "LINT-004/schema_mismatch",
                    "severity": "WARNING",
                    "message": f"[{spec_id}] 缺少 YAML frontmatter",
                    "detail": str(cp),
                    "suggestion": "运行 `auto-pm spec frontmatter --fix` 自动添加",
                })
                continue
            fm_end = text.find("---", 3)
            if fm_end == -1:
                continue
            fm_text = text[3:fm_end]
            for field in required_fields:
                aliases = field_aliases[field]
                found = any(re.search(rf"^\s*{alias}\s*:", fm_text, re.MULTILINE) for alias in aliases)
                if not found:
                    issues.append({
                        "rule": "LINT-004/schema_mismatch",
                        "severity": "WARNING",
                        "message": f"[{spec_id}] frontmatter 缺少必要字段: {field}（或其别名 {aliases}）",
                        "detail": str(cp),
                        "suggestion": f"在 frontmatter 中添加 {field}: 字段",
                    })

    # ── LINT-005: duplicate_dir ───────────────────────────────────────────
    if run_all or "duplicate_dir" in rule:
        project_roots = [
            ws / "0100_PLC自动化",
        ]
        import re as _re

        for proj_root in project_roots:
            if not proj_root.exists():
                continue
            for project_dir in proj_root.iterdir():
                if not project_dir.is_dir():
                    continue
                prefix_counter: dict[str, list[str]] = {}
                for sub in project_dir.iterdir():
                    if not sub.is_dir():
                        continue
                    m = _re.match(r"^(\d+)_", sub.name)
                    if m:
                        prefix = m.group(1)
                        prefix_counter.setdefault(prefix, []).append(sub.name)
                for prefix, dirs in prefix_counter.items():
                    if len(dirs) > 1 and not _is_allowed_duplicate_dir(prefix, dirs):
                        issues.append({
                            "rule": "LINT-005/duplicate_dir",
                            "severity": "WARNING",
                            "message": f"[{project_dir.name}] 目录编号 {prefix}_ 重复",
                            "detail": "重复目录: " + ", ".join(dirs),
                            "suggestion": "参照 PROJ-016 规范，将重复目录重命名为唯一编号",
                        })

    # ── 输出 ──────────────────────────────────────────────────────────────
    unicode_output = _supports_unicode_output()
    severity_icons = {"ERROR": ("🔴" if unicode_output else "[ERR]"), "WARNING": ("🟡" if unicode_output else "[WARN]")}
    severity_colors = {"ERROR": "red", "WARNING": "yellow"}

    if fmt == "json":
        click.echo(json.dumps({"lint_results": issues, "total": len(issues)}, ensure_ascii=False, indent=2))
    else:
        if not issues:
            ok_icon = "✅" if unicode_output else "[OK]"
            console.print(f"[green]{ok_icon} 所有 lint 规则通过！[/green]")
        else:
            console.print(f"\n[bold]规范注册表 Lint 报告[/bold] — 共发现 [bold red]{len(issues)}[/bold red] 个问题\n")
            console.print("─" * 70)
            for issue in issues:
                sev = issue["severity"]
                icon = severity_icons.get(sev, "")
                color = severity_colors.get(sev, "white")
                console.print(f"[{color}]{icon} [{issue['rule']}] {issue['message']}[/{color}]")
                if issue.get("detail"):
                    console.print(f"   [dim]路径: {issue['detail']}[/dim]")
                if issue.get("suggestion"):
                    console.print(f"   [cyan]建议: {issue['suggestion']}[/cyan]")
                console.print()

        error_count = sum(1 for i in issues if i["severity"] == "ERROR")
        warning_count = sum(1 for i in issues if i["severity"] == "WARNING")
        console.print("─" * 70)
        console.print(f"  汇总: 🔴 ERROR {error_count} | 🟡 WARNING {warning_count} | 共 {len(issues)} 项")

    raise SystemExit(1 if any(i["severity"] == "ERROR" for i in issues) else 0)


# ── sync 子命令 ─────────────────────────────────────────────────────────────


@spec_group.command("sync")
@click.option("-w", "--workspace", default=None, type=CallerPath(file_okay=False), help="工作空间根目录（未指定时回退全局 -w）")
@click.option("--config", "config_path", default=None, type=CallerPath(), help="工作空间配置文件路径")
@click.option(
    "--approval-evidence-ref",
    "approval_evidence_ref",
    default="",
    help="agent 会话改写规范库时必填：用户原话位置 user-confirmation:<用户消息的时间或编号>；用户本人在终端运行可不填",
)
@click.pass_context
def sync(
    ctx: click.Context, workspace: str | None, config_path: str | None, approval_evidence_ref: str
) -> None:
    """一键全量同步与重构 Obsidian 全局规范仓库 (DEV-030 V2.2.0)

    流水线原子操作：
    1. 重新生成 00_INDEX_全局规范索引.md 及各业务线通用规范 README
    2. 执行全局规范健康检查 (SHC-001~014)
    """
    ws = _resolve_workspace(workspace, ctx)
    if config_path is None:
        resolve_spec_vault(ws).guard_write()
    refuse_agent_approval(SPEC_WRITE_ACTION, approval_evidence_ref)
    check_selected_workspace(ctx, ws)
    ws_config = _load_ws_config(Path(config_path) if config_path else None, ws, writing=True)
    unicode_output = _supports_unicode_output()

    console.print("[bold cyan]==================================================[/bold cyan]")
    console.print("[bold cyan]  auto-pm Obsidian 全局规范仓库自动同步流水线     [/bold cyan]")
    console.print("[bold cyan]==================================================[/bold cyan]")

    # 1. 重构索引
    idx_svc = IndexService(ws, config=ws_config)
    idx_output = idx_svc.run(domains=None)
    for gen_f in idx_output.generated_files:
        ok_icon = "✅" if unicode_output else "[OK]"
        console.print(f"[green]{ok_icon} 已生成索引:[/green] {gen_f}")

    if idx_output.errors:
        err_icon = "🔴" if unicode_output else "[ERR]"
        for err in idx_output.errors:
            console.print(f"[red]{err_icon} 索引错误: {err}[/red]")

    # 2. 健康检查
    chk_svc = CheckService(ws, config=ws_config)
    chk_output = chk_svc.run(scope="workspace")

    console.print("─" * 50)
    console.print(
        f"  规范健康自检汇总: 🔴 错误 {chk_output.error_count} | 🟡 警告 {chk_output.warning_count} | 🟢 提示 {chk_output.info_count}"
    )

    if chk_output.error_count == 0 and not idx_output.errors:
        ok_icon = "✅" if unicode_output else "[OK]"
        console.print(f"[bold green]{ok_icon} Obsidian 规范知识库与索引已成功同步且 100% 健康！[/bold green]")
        raise SystemExit(0)
    else:
        warn_icon = "⚠️" if unicode_output else "[WARN]"
        console.print(f"[bold yellow]{warn_icon} 同步已完成，但存在部分需要整改的规范项。[/bold yellow]")
        raise SystemExit(1 if chk_output.error_count > 0 else 0)


def _resolve_project_root_for_spec(
    ctx: click.Context,
    workspace: str | None,
    project_id: str | None,
    project_root: Path | None,
) -> tuple[Path, Path]:
    if project_root is None and not project_id:
        raise SpecVaultError("必须指定 --project-root 或 --project-id")
    ws = _resolve_workspace(workspace, ctx) if (workspace is not None or project_id) else None
    resolved_root = project_root.absolute() if project_root is not None else None
    if project_id:
        from auto_pm.application.core.project_service import ProjectService

        assert ws is not None
        proj = ProjectService(str(ws)).get_project(project_id)
        if proj is None:
            raise SpecVaultError(f"工程不存在：{project_id}")
        from_id = Path(proj.path).absolute()
        if resolved_root is not None and resolved_root.resolve() != from_id.resolve():
            raise SpecVaultError("--project-root 与 --project-id 指向的工程目录不一致")
        resolved_root = from_id
    assert resolved_root is not None
    return (ws or resolved_root), resolved_root


def _emit_spec_error(error: SpecVaultError, as_json: bool) -> None:
    if as_json:
        click.echo(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False))
        raise SystemExit(1)
    raise click.ClickException(str(error)) from error


@spec_group.command(name="adopt")
@click.option("--workspace", "-w", default=None, type=CallerPath(file_okay=False), help="工作空间根目录")
@click.option("--project-id", required=True, help="目标工程编号")
@click.option("--candidate-dir", required=True, help="经过核验的候选规范包目录")
@click.option("--expected-manifest-sha256", required=True, help="独立可信回执中的清单 SHA-256")
@click.option("--approval-ref", required=True, help="显式人工审批/工单引用")
@click.option("--actor", required=True, help="执行采用操作的主办身份")
@click.option("--reason", default="explicit_candidate_adoption", show_default=True, help="采用原因说明")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 输出采用结果")
@click.pass_context
def cmd_adopt_spec(
    ctx: click.Context,
    workspace: str | None,
    project_id: str,
    candidate_dir: str,
    expected_manifest_sha256: str,
    approval_ref: str,
    actor: str,
    reason: str,
    as_json: bool,
) -> None:
    """明确采用已校验的候选规范包并写入工程不可变快照与台账。"""
    from auto_pm.application.core.spec_adoption_service import adopt_candidate

    ws = _resolve_workspace(workspace, ctx)
    try:
        receipt = adopt_candidate(
            ws,
            project_id,
            Path(anchor_to_caller(candidate_dir)),
            expected_manifest_sha256,
            approval_ref=approval_ref,
            actor=actor,
            reason=reason,
        )
    except SpecVaultError as exc:
        _emit_spec_error(exc, as_json)
        return
    if as_json:
        click.echo(json.dumps(receipt, ensure_ascii=False))
    else:
        click.echo(
            f"已采用规范 {receipt['spec_id']}@{receipt['version']} "
            f"（SHA-256: {receipt['document_sha256']}，审批: {receipt['approval_ref']}）"
        )


@spec_group.command(name="read-pinned")
@click.option("--workspace", "-w", default=None, type=CallerPath(file_okay=False), help="工作空间根目录")
@click.option("--project-id", default=None, help="目标工程编号")
@click.option("--project-root", default=None, type=CallerPath(file_okay=False, path_type=Path), help="目标工程根目录")
@click.option("--spec-id", required=True, help="规范编号")
@click.option("--version", "expected_version", required=True, help="工单绑定的预期版本")
@click.option("--expected-sha256", default=None, help="可选：工单绑定的预期原文 SHA-256")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 输出回读结果与全文")
@click.pass_context
def cmd_read_pinned_spec(
    ctx: click.Context,
    workspace: str | None,
    project_id: str | None,
    project_root: Path | None,
    spec_id: str,
    expected_version: str,
    expected_sha256: str | None,
    as_json: bool,
) -> None:
    """按工程固定快照或精确活体版本只读回读历史批准规范，禁止串读新版。"""
    from auto_pm.application.core.spec_adoption_service import read_pinned_specification

    try:
        ws, root = _resolve_project_root_for_spec(ctx, workspace, project_id, project_root)
        doc = read_pinned_specification(
            root,
            spec_id,
            expected_version,
            expected_sha256,
            workspace=ws,
        )
    except SpecVaultError as exc:
        _emit_spec_error(exc, as_json)
        return
    if as_json:
        click.echo(json.dumps({"ok": True, **doc}, ensure_ascii=False))
    else:
        click.echo(f"{doc['spec_id']}@{doc['version']}  来源: {doc['source']}  SHA-256: {doc['document_sha256']}")
        click.echo(doc["text"], nl=False)


@spec_group.command(name="rollback")
@click.option("--workspace", "-w", default=None, type=CallerPath(file_okay=False), help="工作空间根目录")
@click.option("--project-id", default=None, help="目标工程编号")
@click.option("--project-root", default=None, type=CallerPath(file_okay=False, path_type=Path), help="目标工程根目录")
@click.option("--spec-id", required=True, help="规范编号")
@click.option("--to-version", required=True, help="目标回退版本号")
@click.option("--reason", required=True, help="回退原因")
@click.option("--approval-ref", required=True, help="显式人工审批/工单引用")
@click.option("--actor", required=True, help="执行回退操作的主办身份")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 输出回退结果")
@click.pass_context
def cmd_rollback_spec(
    ctx: click.Context,
    workspace: str | None,
    project_id: str | None,
    project_root: Path | None,
    spec_id: str,
    to_version: str,
    reason: str,
    approval_ref: str,
    actor: str,
    as_json: bool,
) -> None:
    """将工程激活规范受控回退至已固定的历史版本并追加审计留痕。"""
    from auto_pm.application.core.spec_adoption_service import rollback_adoption

    try:
        _, root = _resolve_project_root_for_spec(ctx, workspace, project_id, project_root)
        receipt = rollback_adoption(
            root,
            spec_id,
            to_version,
            reason=reason,
            approval_ref=approval_ref,
            actor=actor,
        )
    except SpecVaultError as exc:
        _emit_spec_error(exc, as_json)
        return
    if as_json:
        click.echo(json.dumps(receipt, ensure_ascii=False))
    else:
        click.echo(
            f"已回退规范 {receipt['spec_id']}：{receipt['from_version']} -> {receipt['to_version']} "
            f"（审批: {receipt['approval_ref']}）"
        )


@spec_group.command(name="adoption-status")
@click.option("--workspace", "-w", default=None, type=CallerPath(file_okay=False), help="工作空间根目录")
@click.option("--project-id", default=None, help="目标工程编号")
@click.option("--project-root", default=None, type=CallerPath(file_okay=False, path_type=Path), help="目标工程根目录")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 输出工程采用台账与快照核验状态")
@click.pass_context
def cmd_adoption_status(
    ctx: click.Context,
    workspace: str | None,
    project_id: str | None,
    project_root: Path | None,
    as_json: bool,
) -> None:
    """只读查看工程级规范采用台账与本地不可变快照完整性状态。"""
    from auto_pm.application.core.spec_adoption_service import get_adoption_status

    try:
        _, root = _resolve_project_root_for_spec(ctx, workspace, project_id, project_root)
        status = get_adoption_status(root)
    except SpecVaultError as exc:
        _emit_spec_error(exc, as_json)
        return
    if as_json:
        click.echo(json.dumps({"ok": True, **status}, ensure_ascii=False))
    else:
        if not status["exists"]:
            click.echo("工程尚未建立规范采用台账")
            return
        click.echo(
            f"工程 {status['project_id']}（域 {status['declared_domain']}）"
            f"：核验={'通过' if status['verified'] else '未通过'}，历史记录 {status['history_count']} 条"
        )
        for sid, info in status["active_bindings"].items():
            click.echo(f"  - {sid}@{info['version']} [{info['snapshot_status']}]")
