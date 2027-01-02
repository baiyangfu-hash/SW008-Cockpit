"""PLC-HMI 概念映射：CLI 命令行入口（CLI 主入口（命令路由/参数解析））

像 PLC 的调试终端/工程师站，通过命令行直接操作功能块。
不经过 HMI 画面，直接调用 FB 或 SFB。

--- 原始注释 ---

auto-pm CLI 主入口

统一管理 PLC/Python 多技术栈项目。

Usage:
    auto-pm project list
    auto-pm project create --stack plc --id DJ-2099-901 --name 示例设备
    auto-pm plc init DJ-2099-901
    auto-pm plc check DJ-2099-901
    auto-pm plc check --all
    auto-pm plc repair DJ-2099-901 --rename
"""

from __future__ import annotations

import sys
from typing import Any


def _fix_windows_encoding() -> None:
    """Windows 终端编码修复：强制 stdout/stderr 为 UTF-8

    避免与 pytest capture 机制冲突。
    """
    if sys.platform == "win32":
        try:
            if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
                sys.stdout.reconfigure(encoding="utf-8")
            if sys.stderr is not None and hasattr(sys.stderr, "reconfigure"):
                sys.stderr.reconfigure(encoding="utf-8")
        except (AttributeError, OSError):
            # pytest capture（StringIO 无 reconfigure）或旧 Python，静默跳过
            pass


_fix_windows_encoding()


import click  # noqa: E402
from rich.console import Console  # noqa: E402

from auto_pm import __version__  # noqa: E402
from auto_pm.app_context import AppContext  # noqa: E402
from auto_pm.application.core.agent_registry import use_ledger_roster  # noqa: E402
from auto_pm.application.core.paths import WorkspacePaths  # noqa: E402
from auto_pm.application.core.project_scanner import ProjectIdentityError  # noqa: E402
from auto_pm.infrastructure.continuity_store import (  # noqa: E402
    ContinuityStoreBindingError,
    ContinuityStoreSchemaError,
)
from auto_pm.ui.cli.agent import agent_group  # noqa: E402
from auto_pm.ui.cli.argv_guard import ARGV_EXIT_CODE, broken_argument_message  # noqa: E402
from auto_pm.ui.cli.caller_path import check_workspace_selection  # noqa: E402
from auto_pm.ui.cli.change import change_group  # noqa: E402
from auto_pm.ui.cli.claim import claim_group  # noqa: E402
from auto_pm.ui.cli.clean import clean_cmd  # noqa: E402
from auto_pm.ui.cli.constraint import constraint_group  # noqa: E402
from auto_pm.ui.cli.continuity import continuity_group  # noqa: E402
from auto_pm.ui.cli.continuity_backup import BACKUP_COMMANDS  # noqa: E402
from auto_pm.ui.cli.decision import decision_group  # noqa: E402
from auto_pm.ui.cli.delivery import delivery_group  # noqa: E402
from auto_pm.ui.cli.doc import doc_group  # noqa: E402
from auto_pm.ui.cli.doctor import doctor_command  # noqa: E402
from auto_pm.ui.cli.dogfood import dogfood_group  # noqa: E402
from auto_pm.ui.cli.gate import gate_group  # noqa: E402
from auto_pm.ui.cli.git_hook import git_hook_group  # noqa: E402
from auto_pm.ui.cli.github_issue import github_issue  # noqa: E402
from auto_pm.ui.cli.gui import gui_command  # noqa: E402
from auto_pm.ui.cli.handoff import handoff_group  # noqa: E402
from auto_pm.ui.cli.implementation_card import implementation_card_group  # noqa: E402
from auto_pm.ui.cli.ledger import ledger_group  # noqa: E402
from auto_pm.ui.cli.long_run import long_run_group  # noqa: E402
from auto_pm.ui.cli.plc import plc_group  # noqa: E402
from auto_pm.ui.cli.pm import context_group, pm_group  # noqa: E402
from auto_pm.ui.cli.pr import pr_group  # noqa: E402
from auto_pm.ui.cli.project import project_group  # noqa: E402
from auto_pm.ui.cli.prototype import prototype_cmd  # noqa: E402
from auto_pm.ui.cli.python import python_group  # noqa: E402
from auto_pm.ui.cli.release import release_group  # noqa: E402
from auto_pm.ui.cli.role import role_group  # noqa: E402
from auto_pm.ui.cli.session import pm_session_group  # noqa: E402
from auto_pm.ui.cli.spec import spec_group  # noqa: E402
from auto_pm.ui.cli.state_backup import state_backup_group  # noqa: E402
from auto_pm.ui.cli.studio import studio_group  # noqa: E402
from auto_pm.ui.cli.template import template_group  # noqa: E402
from auto_pm.ui.cli.vartable import vartable_group  # noqa: E402
from auto_pm.ui.cli.workflow import workflow_group  # noqa: E402
from auto_pm.ui.cli.worktree import worktree_group  # noqa: E402

CONTEXT_SETTINGS = dict(help_option_names=["-h", "--help"])

console = Console()


SCHEMA_ERROR_EXIT_CODE = 1


class _CliGroup(click.Group):
    """Top-level group that turns a database written by a newer release into one readable line.

    The store already refuses to touch such a database; without this the refusal reached the terminal as a raw
    Python traceback (TD-SW008-161).
    """

    def main(self, *args: Any, **kwargs: Any) -> Any:
        """Never let click expand wildcards in the arguments on Windows (F20).

        click globs every argument itself on Windows, so ``--scope 目录/**`` turned into a list of file names and
        failed with "unexpected extra arguments".  Neither cmd.exe nor PowerShell expands wildcards, and the Work scope
        rule (``dir/**``) wants the pattern text as typed.
        """

        kwargs.setdefault("windows_expand_args", False)
        given = args[0] if args and args[0] is not None else kwargs.get("args")
        problem = broken_argument_message(list(given) if given is not None else sys.argv[1:])
        if problem is not None:  # D-133: refuse at the door, before any command touches a file
            click.echo(f"错误：{problem}", err=True)
            raise SystemExit(ARGV_EXIT_CODE)
        return super().main(*args, **kwargs)

    def resolve_command(
        self, ctx: click.Context, args: list[str]
    ) -> tuple[str | None, click.Command | None, list[str]]:
        name, command, remaining = super().resolve_command(ctx, args)
        # These commands must avoid creating an AppContext or opening a live ledger,
        # including on the first launch.
        # This group has no value options. Click accepts an option terminator
        # between the group and its subcommand (continuity -- restore-backup).
        subcommand = remaining[1:2] if remaining[:1] == ["--"] else remaining[:1]
        # Other commands, including project show, can write workspace state.
        ctx.meta["workspace_list_only"] = command is project_group and subcommand == ["list"]
        ctx.meta["workspace_json"] = "--json" in remaining or "--json-output" in remaining
        if (
            (command is continuity_group and subcommand in (
                ["restore-backup"], ["inspect-backup-copy"], [github_issue.name],
            ))
            or (command is studio_group and subcommand == ["preview-hooks"])
            or (command is agent_group and subcommand in (["onboard"], ["clarify"]))
            # Neither spec nor vault has value options. An option terminator is legal at either level.
            or (command is spec_group and [arg for arg in remaining if arg != "--"][:2] == ["vault", "read"])
            or (command is release_group and subcommand == ["check-update"])
        ):
            ctx.meta["skip_app_context"] = True
        return name, command, remaining

    def invoke(self, ctx: click.Context) -> object:
        try:
            return super().invoke(ctx)
        except ProjectIdentityError as error:
            raise click.ClickException(str(error)) from error
        except ContinuityStoreBindingError as error:
            click.echo(f"错误：{error}", err=True)
            ctx.exit(1)
        except ContinuityStoreSchemaError as error:
            click.echo(f"错误：{error}。数据库没有被改动；请换用支持这个 schema 的更新版本 auto-pm。", err=True)
            ctx.exit(SCHEMA_ERROR_EXIT_CODE)


@click.version_option(version=__version__, package_name="auto_pm", message="auto-pm, version %(version)s")
@click.group(cls=_CliGroup, context_settings=CONTEXT_SETTINGS)
@click.option(
    "--workspace",
    "-w",
    envvar="AUTO_PM_WORKSPACE",
    default=None,
    help="工作空间根目录（默认: 当前目录）",
)
@click.option(
    "--control-root",
    envvar="AUTO_PM_CONTROL_ROOT",
    default=None,
    help="PM 控制面根目录（默认与 --workspace 相同；候选执行时必须显式指定）",
)
@click.pass_context
def cli(ctx: click.Context, workspace: str | None, control_root: str | None) -> None:
    """auto-pm - 自动化项目管理工具

    统一 CLI 管理 PLC/Python 多技术栈项目。
    """
    if ctx.meta.get("skip_app_context"):
        return
    if isinstance(ctx.obj, AppContext):
        app_ctx = ctx.obj
        # A previously discovered fallback is not an explicit selection.
        inherited = "" if app_ctx.paths.stale_install_preference else app_ctx.workspace_root
        app_ctx.paths = WorkspacePaths.resolve(workspace or inherited, control_root or "")
    else:
        app_ctx = AppContext(workspace or "", control_root or "")
        ctx.obj = app_ctx
    check_workspace_selection(ctx, app_ctx.paths)
    # CHG-SCPT-2026-712: the AIs the user registered in this control root's ledger are on the roster (read lazily).
    use_ledger_roster(app_ctx.control_root)


# 挂载子命令组
cli.add_command(studio_group)
cli.add_command(project_group)
cli.add_command(change_group)
cli.add_command(delivery_group)
cli.add_command(doc_group)
cli.add_command(plc_group)
cli.add_command(python_group)
cli.add_command(spec_group)
cli.add_command(template_group)
cli.add_command(vartable_group)
cli.add_command(gui_command)
cli.add_command(handoff_group)
cli.add_command(implementation_card_group)
cli.add_command(decision_group)
cli.add_command(git_hook_group)
cli.add_command(pm_group)
pm_group.add_command(state_backup_group)
cli.add_command(context_group)
cli.add_command(pm_session_group)
cli.add_command(ledger_group)
cli.add_command(constraint_group)
cli.add_command(continuity_group)
continuity_group.add_command(github_issue)
for _backup_command in BACKUP_COMMANDS:
    continuity_group.add_command(_backup_command)
cli.add_command(workflow_group)
cli.add_command(prototype_cmd)
cli.add_command(doctor_command)
cli.add_command(dogfood_group)
cli.add_command(clean_cmd)
cli.add_command(worktree_group)
cli.add_command(claim_group)
cli.add_command(release_group)
cli.add_command(long_run_group)
cli.add_command(gate_group)
cli.add_command(pr_group)
cli.add_command(role_group)
cli.add_command(agent_group)


if __name__ == "__main__":
    _fix_windows_encoding()
    cli()
