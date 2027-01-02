"""``continuity backup`` / ``verify-backup`` / ``restore-backup`` / ``list-backups``: the ledger's spare copy."""

from __future__ import annotations

import json
from pathlib import Path

import click

from auto_pm.app_context import AppContext
from auto_pm.application.core.paths import WorkspacePaths
from auto_pm.infrastructure.continuity_backup import (
    IN_PLACE_RESTORE_UNAVAILABLE,
    ContinuityBackupService,
    LedgerReport,
    manifest_path,
    verify_backup_file,
)
from auto_pm.infrastructure.continuity_store import ContinuityStoreError
from auto_pm.infrastructure.isolated_backup import inspect_backup_copy
from auto_pm.ui.cli.caller_path import CallerPath, anchor_to_caller, check_workspace_selection


def _service(ctx: click.Context) -> ContinuityBackupService:
    app_ctx: AppContext = ctx.find_root().obj
    try:
        return ContinuityBackupService(Path(app_ctx.control_root).resolve())
    except ContinuityStoreError as error:
        raise click.ClickException(str(error)) from error


def _shown(service: ContinuityBackupService, path: Path) -> str:
    try:
        return path.resolve().relative_to(service.workspace_root).as_posix()
    except ValueError:
        return str(path)


def _summary(report: LedgerReport) -> str:
    head = report.head_event_id or "（无事件）"
    integrity = "ok" if report.integrity == "ok" else "失败"
    return f"{report.events} 条事件，链头 {head}，完整性 {integrity}"


def _emit_report(ctx: click.Context, service: ContinuityBackupService, report: LedgerReport, *, as_json: bool, title: str) -> None:
    if as_json:
        payload = report.as_dict()
        payload["path"] = _shown(service, report.path)
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    elif report.ok:
        click.echo(f"{title}：{_summary(report)}，链完整，0 处断裂")
    else:
        click.echo(f"{title}未通过：{_summary(report)}", err=True)
        for finding in report.findings:
            click.echo(f"  - {finding}", err=True)
    if not report.ok:
        ctx.exit(1)


@click.command(name="backup")
@click.option("--keep", type=click.IntRange(min=1), default=None, help="只保留最近 N 份备份（不填则一份都不删）。")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 输出结果。")
@click.pass_context
def backup_command(ctx: click.Context, keep: int | None, as_json: bool) -> None:
    """Take an online, self-verified copy of .auto-pm/continuity.db; the live ledger is only read."""

    service = _service(ctx)
    try:
        path, report = service.backup(keep=keep)
    except ContinuityStoreError as error:
        raise click.ClickException(str(error)) from error
    if as_json:
        payload = report.as_dict()
        payload["path"] = _shown(service, path)
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    click.echo(f"备份完成：{_summary(report)}")
    click.echo(f"文件：{_shown(service, path)}")


@click.command(name="verify-backup")
@click.argument("backup_file", required=False, type=CallerPath(path_type=Path))
@click.option("--json", "as_json", is_flag=True, help="以 JSON 输出结果。")
@click.pass_context
def verify_backup_command(ctx: click.Context, backup_file: Path | None, as_json: bool) -> None:
    """Verify a backup file (or, without an argument, the live ledger): integrity and the whole event chain."""

    service = _service(ctx)
    try:
        if backup_file is None:
            report = service.verify_live()
            title = "账本校验"
        else:
            report = verify_backup_file(backup_file)
            title = "备份校验"
    except ContinuityStoreError as error:
        raise click.ClickException(str(error)) from error
    _emit_report(ctx, service, report, as_json=as_json, title=title)


@click.command(name="restore-backup")
@click.argument("backup_file", type=CallerPath(path_type=Path))
@click.option("--yes", is_flag=True, help="兼容旧命令。原地恢复已停用。")
@click.option("--approval-evidence-ref", default="", help="兼容旧命令的审批引用。原地恢复已停用。")
def restore_backup_command(backup_file: Path, yes: bool, approval_evidence_ref: str) -> None:
    """原地恢复已停用。可使用 verify-backup 核验指定副本。"""
    raise click.ClickException(IN_PLACE_RESTORE_UNAVAILABLE)


@click.command(name="inspect-backup-copy")
@click.argument("backup_file")
@click.option("--sha256", required=True, help="封存时记录的文件 SHA-256。")
@click.option("--output-dir", required=True, help="工程外尚不存在的新目录。")
@click.option("--json", "as_json", is_flag=True, help="输出结构化核验结果。")
@click.pass_context
def inspect_copy_command(ctx: click.Context, backup_file: str, sha256: str, output_dir: str, as_json: bool) -> None:
    """在独立目录复制并核验指定的封存备份。"""
    root = ctx.find_root()
    paths = WorkspacePaths.resolve(root.params.get("workspace") or "", root.params.get("control_root") or "")
    check_workspace_selection(ctx, paths)
    source = Path(anchor_to_caller(backup_file))
    target = Path(anchor_to_caller(output_dir))
    try:
        report = inspect_backup_copy(source, target, sha256, workspace=paths.workspace_root,
                                     control_root=paths.control_root)
    except ContinuityStoreError as error:
        raise click.ClickException(str(error)) from error
    limits = "来源未知，是否为原工程最新备份未知。给定摘要只核对所选文件内容。"
    if as_json:
        click.echo(json.dumps({**report.as_dict(), "source_file": str(source.absolute()),
                               "origin": "unknown", "freshness": "unknown", "message": limits}, ensure_ascii=False))
    else:
        click.echo(f"独立副本：{report.path}\n{_summary(report)}，事件链核验通过。\nSHA-256：{report.sha256}\n{limits}")


@click.command(name="list-backups")
@click.pass_context
def list_backups_command(ctx: click.Context) -> None:
    """List the backups taken by ``continuity backup``, newest last."""

    service = _service(ctx)
    backups = service.list_backups()
    if not backups:
        click.echo("还没有备份。")
        return
    for path in backups:
        detail = ""
        manifest = manifest_path(path)
        if manifest.is_file():
            try:
                recorded = json.loads(manifest.read_text(encoding="utf-8"))
                detail = f"  {recorded.get('events')} 条事件，链头 {recorded.get('head_event_id') or '（无）'}"
            except (json.JSONDecodeError, UnicodeDecodeError):
                detail = "  （清单无法读取）"
        click.echo(f"{_shown(service, path)}{detail}")


BACKUP_COMMANDS = (backup_command, verify_backup_command, restore_backup_command, inspect_copy_command, list_backups_command)
