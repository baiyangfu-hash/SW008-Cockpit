"""Release CLI (D-146, card 1): ``release status`` and ``release deploy <commit> --check-only``.  Read-only; the real deploy comes in a later card.

退出码：0 可以部署／状态已打印／部署完成；1 用法错误；2 没部署、指针没动：预检没通过（有失败或没法核实的项），或真部署停在切换之前
（建账、构建中途停了，照信息重跑同一条命令接着做）；3 部署中途失败，指针已回退（账目保持打开，重试要新的用户确认引用）；
4 指针动过：部署失败且没能自动回退，或已切换但收口没完成（按诊断续办或回退）。
真部署（``--no-check-only``）每次都要 ``--confirm-ref user-confirmation:<用户那条消息的时间或编号>``；没有它永远拒绝，没有默认同意。
``--card-file`` 不填时，驾驶舱按本次发布号现场生成入账卡 ``.auto-pm/release-candidates/<发布号>/release_card.md``（CHG-SCPT-2026-709）。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import click

from auto_pm.app_context import AppContext
from auto_pm.application.core import release_deploy_check as check
from auto_pm.application.core import release_ops as ops
from auto_pm.application.core import release_wiring as wiring
from auto_pm.application.core.github_integration import github_enabled
from auto_pm.application.core.memory_gate_arming import arm_for_heavy_job
from auto_pm.application.core.paths import WorkspacePaths
from auto_pm.application.core.release_deploy import DeployError
from auto_pm.application.core.release_ledger import LedgerError
from auto_pm.application.core.release_trial_service import ReleaseTrialError, ReleaseTrialService
from auto_pm.application.core.update_check_service import (
    OFFICIAL_RELEASES_INDEX_URL,
    PORTABLE_ZIP_NAME,
    check_for_updates,
)
from auto_pm.contracts.user_evidence import user_evidence_problem
from auto_pm.ui.cli.approval_pin import refuse_agent_approval
from auto_pm.ui.cli.caller_path import CallerPath, check_workspace_selection
from auto_pm.ui.cli.runtime_identity_guard import (
    require_runtime_identity_for_workspace,
    warn_runtime_identity,
)


def _root(ctx: click.Context) -> Path:
    app_ctx: AppContext = ctx.obj
    return Path(app_ctx.control_root or app_ctx.workspace_root or os.getcwd())


def _read_only_root(ctx: click.Context) -> Path:
    root_ctx = ctx.find_root()
    app_ctx = root_ctx.obj if isinstance(root_ctx.obj, AppContext) else None
    if app_ctx is not None and app_ctx.paths.stale_install_preference:
        app_ctx = None  # Never promote implicit discovery to an explicit workspace/control root.
    workspace_arg = str(
        (app_ctx.workspace_root if app_ctx is not None else None)
        or root_ctx.params.get("workspace")
        or ""
    )
    control_arg = str(
        (app_ctx.control_root if app_ctx is not None else None)
        or root_ctx.params.get("control_root")
        or ""
    )
    resolved = WorkspacePaths.resolve(workspace_arg, control_arg)
    check_workspace_selection(ctx, resolved)
    return resolved.control_root


@click.group(name="release")
def release_group() -> None:
    """发版：状态与部署前预检（只读）。"""


@release_group.command(name="status")
@click.option("--json", "as_json", is_flag=True, help="机器可读输出")
@click.pass_context
def release_status(ctx: click.Context, as_json: bool) -> None:
    """配置的有效版本与上一版、已装发布、发布记录是否互相一致、最近一次部署回执。"""

    info = check.status(_root(ctx))
    if as_json:
        click.echo(json.dumps(info, ensure_ascii=False, indent=2))
        return
    for slot, pointer in info["pointers"].items():
        click.echo(f"{slot}: {pointer['release_id'] or '读不出'}（{pointer['updated_at'] or '无时间'}）")
    click.echo(f"已装发布 {len(info['installed_releases'])} 个；发布记录一致性：{info['consistency']['status']}")
    for failure in info["consistency"]["failures"][:5]:
        click.echo(f"  ✗ {failure}")
    click.echo(f"最近部署回执：{info['last_receipt'] or '没有'}")


@release_group.command(name="deploy")
@click.argument("commit")
@click.option("--check-only/--no-check-only", default=True, help="只做预检，什么都不写（默认）；真部署写 --no-check-only")
@click.option("--gate-verdict", type=CallerPath(path_type=Path, dir_okay=False), help="这个提交的全量门禁判决 JSON")
@click.option("--audit-signoff", type=CallerPath(path_type=Path, dir_okay=False), help="独立审计的放行记录")
@click.option("--confirm-ref", default="", help="真部署必填：user-confirmation:<用户那条消息的时间或编号>；没有它不批准、不部署")
@click.option("--approver", default="", help="真部署必填：写进变更单和 Decision 的批准人")
@click.option("--card-file", type=CallerPath(path_type=Path, dir_okay=False), help="真部署可选：建账和切换后卡预检用的实施卡；不填就按本次发布号现场生成入账卡")
@click.option("--drill-script", type=CallerPath(path_type=Path, dir_okay=False), help="真部署必填：事件链演练脚本（本机文件）")
@click.option("--json", "as_json", is_flag=True, help="机器可读输出")
@click.pass_context
def release_deploy(
    ctx: click.Context, commit: str, check_only: bool, gate_verdict: Path | None, audit_signoff: Path | None,
    confirm_ref: str, approver: str, card_file: Path | None, drill_script: Path | None, as_json: bool,
) -> None:
    """部署预检。加 --no-check-only 才部署。已核实的回退候选或切换后未收口的发布可沿原发布单续办。"""

    if not check_only:
        missing = [flag for flag, value in (("--confirm-ref", confirm_ref), ("--approver", approver), ("--drill-script", drill_script)) if not value]
        if missing:
            raise click.ClickException("真部署还缺：" + "、".join(missing))
        # K6: the same check every approval uses (8 characters or more, not written by an agent), first and before anything is
        # built: a weaker reference used to pass this door and be refused later by ``change transition`` mid-bookkeeping.
        if problem := user_evidence_problem(confirm_ref.strip()):
            raise click.ClickException(f"--confirm-ref 不被接受：{problem}；没有用户原话不批准、不部署")
        require_runtime_identity_for_workspace(ctx)  # a real deploy writes the ledger and the pointers: the runtime identity must be clean first
        arm_for_heavy_job("deploy-gate")  # D-168: armed = the memory gate MAY freeze this process tree while it builds and checks; D-174: the adapter disarms before the pointers move; never raises
    report = check.preflight(_root(ctx), commit, gate_verdict=gate_verdict, audit_signoff=audit_signoff)
    if as_json and check_only:
        click.echo(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        for line in report.render():
            click.echo(line)
    if not report.ok:
        ctx.exit(2)
    if check_only:
        ctx.exit(0)
    assert drill_script is not None  # narrowed by the missing-options check above
    try:
        result = wiring.real_deploy(_root(ctx), report, approver=approver, confirm_ref=confirm_ref, card_file=card_file, drill_script=drill_script)
    except LedgerError as error:  # a malformed confirmation reference stops before the books are touched
        raise click.ClickException(str(error)) from error
    except DeployError as error:
        click.echo(f"部署没有完成：{error}")
        # CHG-SCPT-2026-709: 4 only when the pointers may have moved; a stop before the switch is 2 (nothing deployed).
        ctx.exit(3 if error.rolled_back else 4 if error.pointers_moved else 2)
    click.echo(f"已部署 {result.release_id}，变更单 {result.change_id} 已完成，回执 {result.receipt}")
    click.echo(f"回退命令：main.py release rollback {result.backup}")


@release_group.command(name="ship")
@click.argument("commit")
@click.option("--check-only/--no-check-only", default=True, help="只看（默认）：下载门禁判决、找审计签字、跑预检，不动发布和指针；真发版写 --no-check-only")
@click.option("--confirm-ref", default="", help="真发版必填：user-confirmation:<用户那条消息的时间或编号，或看板点击记录>")
@click.option("--approver", default="", help="真发版必填：写进变更单和 Decision 的批准人")
@click.option("--json", "as_json", is_flag=True, help="机器可读输出（看板发版页用，格式见接口约定）")
@click.pass_context
def release_ship(ctx: click.Context, commit: str, check_only: bool, confirm_ref: str, approver: str, as_json: bool) -> None:
    """一条命令发版（CHG-SCPT-2026-706）：自动下载这个提交的云端门禁判决、找审计签字、用仓库里的演练脚本跑预检；
    --no-check-only 时再走 release deploy 同一套建账（入账卡现场生成）、切换、自检、失败自动回退。
    退出码和 release deploy 同一条规则（CHG-SCPT-2026-709）：0 能发或已发；2 没部署、指针没动（预检没过，或停在切换之前）；
    3 失败已回退；4 指针动过（没能回退，或已切换但收口没完成）。"""

    from auto_pm.application.core import release_ship as ship_mod

    if not check_only:
        missing = [flag for flag, value in (("--confirm-ref", confirm_ref), ("--approver", approver)) if not value]
        if missing:
            raise click.ClickException("真发版还缺：" + "、".join(missing))
        if problem := user_evidence_problem(confirm_ref.strip()):
            raise click.ClickException(f"--confirm-ref 不被接受：{problem}；没有用户原话或看板点击记录不批准、不发版")
        require_runtime_identity_for_workspace(ctx)
        arm_for_heavy_job("deploy-gate")
    root = _root(ctx)
    report = ship_mod.ship(
        root,
        commit,
        github=ship_mod.GhCli(root) if github_enabled(root) else None,
        confirm_ref="" if check_only else confirm_ref.strip(),
        approver=approver,
    )
    data = report.to_dict()
    if as_json:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        click.echo(f"发版：提交 {report.commit[:12] or '?'} → {report.release_id or '?'}（现役 {report.active_release or '?'}）")
        click.echo(f"  门禁：{report.gate['state']} {report.gate.get('run_url', '')} {report.gate['detail']}")
        click.echo(f"  审计签字：{report.audit['state']} {report.audit['detail']}")
        for item in data["preflight"]["checks"]:
            click.echo(f"  [{'PASS' if item['ok'] else 'FAIL'}] {item['name']}：{item['detail']}")
        for change in report.changes:
            click.echo(f"  改动：#{change['pr']} {change['title']}")
        click.echo(f"  能切换：{'是' if report.can_switch else '否'}")
        if report.result:
            click.echo(f"  结果：{report.result['message']}")
    if report.result is None:
        ctx.exit(0 if report.can_switch else 2)
    if report.result["ok"]:
        ctx.exit(0)
    if not report.deployed:
        ctx.exit(2)
    # CHG-SCPT-2026-709: a result without the flag (an older deploy) counts as moved, so it is never reported as "nothing happened"
    ctx.exit(3 if report.result["rolled_back"] else 4 if report.result.get("pointers_moved", True) else 2)


@release_group.command(name="rollback")
@click.argument("backup_dir", type=CallerPath(path_type=Path, exists=True, file_okay=False))
@click.option(
    "--approval-evidence-ref",
    default="",
    help="agent 会话必填：用户原话所在的位置，写成 user-confirmation:<用户消息的时间或编号>；用户本人在自己的终端运行不用填",
)
@click.option("--json", "as_json", is_flag=True, help="机器可读输出")
@click.pass_context
def release_rollback(ctx: click.Context, backup_dir: Path, approval_evidence_ref: str, as_json: bool) -> None:
    """用切换前的指针备份把有效版本退回去：先核对备份校验和，只还原指针，不动数据库、不回滚已装发布。"""

    # K6: going back to another release is the user's call.  This is the first check and it reads only the environment and the
    # given reference (no ledger, no identity, no PIN), so once the user has said so the rollback runs at once.
    refuse_agent_approval("退回发布版本（release rollback）", approval_evidence_ref)
    warn_runtime_identity(ctx, wiring.IDENTITY_PROJECT)  # the runtime may be exactly what is broken: warn, never refuse
    try:
        result = ops.rollback(_root(ctx), backup_dir, wiring.cockpit_identity)
    except ops.ReleaseOpsError as error:
        raise click.ClickException(str(error)) from error
    if as_json:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        click.echo(f"已回退，有效版本 {result['active']}")


@release_group.command(name="trial")
@click.option("--dest-parent", type=CallerPath(path_type=Path, file_okay=False), help="副本放在哪个目录下（默认系统临时目录；不能在工作区里面）")
@click.option("--json", "as_json", is_flag=True, help="机器可读输出")
@click.pass_context
def release_trial(ctx: click.Context, dest_parent: Path | None, as_json: bool) -> None:
    """把生效发布拷一份到工作区外的临时目录，用来复现问题；不动 releases/、不写账本，副本用完请自行删除（D-05）。"""

    try:
        copy = ReleaseTrialService(_root(ctx)).make_copy(dest_parent)
    except ReleaseTrialError as error:
        raise click.ClickException(str(error)) from error
    if as_json:
        click.echo(json.dumps(copy.to_dict(), ensure_ascii=False, indent=2))
        return
    click.echo(f"已拷出发布 {copy.release_id}（{copy.files} 个文件）到 {copy.destination}")
    click.echo(f"试用：{copy.run_hint}")
    click.echo("用完请自己删除这个目录；它不在工作区里，不会被提交。")


@release_group.command(name="check-update")
@click.option("--json", "as_json", is_flag=True, help="机器可读 JSON 输出")
@click.pass_context
def release_check_update(ctx: click.Context, as_json: bool) -> None:
    """只读检查官方 GitHub Release 最新正式版（零 gh 依赖、不自动下载或覆盖程序、尊重手动离线模式）。"""

    result = check_for_updates(_read_only_root(ctx))
    if as_json:
        click.echo(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
        return
    click.echo(f"当前版本：v{result.current_version}")
    click.echo(result.message)
    if result.release_url:
        click.echo(f"官方发布页：{result.release_url}")
    elif result.status == "unavailable":
        click.echo(f"手动下载入口（官方 Releases 页）：{OFFICIAL_RELEASES_INDEX_URL}")
    if result.zip_sha256:
        click.echo(f"{PORTABLE_ZIP_NAME} SHA-256：{result.zip_sha256}")
    if result.notes_summary:
        click.echo("发布说明摘要：")
        click.echo(result.notes_summary)
