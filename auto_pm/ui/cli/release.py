"""Release inspection, preflight, deployment and rollback commands.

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
from typing import Any

import click

from auto_pm.app_context import AppContext
from auto_pm.application.core import release_deploy_check as check
from auto_pm.application.core import release_ops as ops
from auto_pm.application.core import release_wiring as wiring
from auto_pm.application.core.github_integration import DISABLED, github_enabled
from auto_pm.application.core.memory_gate_arming import arm_for_heavy_job
from auto_pm.application.core.release_deploy import DeployError
from auto_pm.application.core.release_ledger import LedgerError
from auto_pm.application.core.release_trial_service import ReleaseTrialError, ReleaseTrialService
from auto_pm.contracts.user_evidence import user_evidence_problem
from auto_pm.ui.cli.approval_pin import refuse_agent_approval
from auto_pm.ui.cli.caller_path import CallerPath
from auto_pm.ui.cli.runtime_identity_guard import (
    require_runtime_identity_for_workspace,
    warn_runtime_identity,
)


def _root(ctx: click.Context) -> Path:
    app_ctx: AppContext = ctx.obj
    return Path(app_ctx.control_root or app_ctx.workspace_root or os.getcwd())


@click.group(name="release")
def release_group() -> None:
    """查看发布状态、预检、部署或回退。"""


@release_group.command(name="status")
@click.option("--json", "as_json", is_flag=True, help="机器可读输出")
@click.option("--probe", is_flag=True, help="运行所选受信控制根中与 HEAD 一致的 main.py，以新进程核对真实加载版本。")
@click.pass_context
def release_status(ctx: click.Context, as_json: bool, probe: bool) -> None:
    """查看配置指针、实际加载版本、发布回执和待续办候选。"""
    info = check.status(_root(ctx), probe=probe)
    if as_json:
        click.echo(json.dumps(info, ensure_ascii=False, indent=2))
        return
    click.echo(f"配置的当前版本 {info['configured_active'] or '读不出'}，上一版本 {info['configured_previous'] or '读不出'}")
    click.echo(info["runtime_identity"]["message"])
    if not info["runtime_identity"]["launcher_present"]:
        click.echo("所选控制根缺少 main.py 启动器。")
    click.echo(f"已登记发布 {len(info['installed_releases'])} 个；发布记录一致性：{info['consistency']['status']}")
    for failure in info["consistency"]["failures"][:5]:
        click.echo(f"  ✗ {failure}")
    click.echo(f"最近部署回执：{info['last_receipt'] or '没有'}")
    for history in info["historical_receipts"]:
        click.echo(f"历史回执 {history['release_id']}：{history['receipt']}（原状态标识一致，历史检查点未核实）")
    for candidate in info["candidates"]:
        click.echo(f"{candidate['release_id']} [{candidate['phase']}] 原回退目标 {candidate['rollback_target'] or '未核实'}")
        if candidate["backup"]:
            label = "原备份" if candidate["backup_exists"] else "预留备份路径（尚未建立）"
            click.echo(f"  {label}：{candidate['backup']}")
        if candidate["rollback_command"]:
            click.echo(f"  回退命令（需用户确认）：{candidate['rollback_command']}")
        if candidate["receipt"]:
            click.echo(f"  回执：{candidate['receipt']}")
        if candidate.get("detail"):
            click.echo(f"  {candidate['detail']}")
        click.echo(f"  {candidate['next_step']}")
    click.echo(f"下一步：{info['next_step']}")


def _release_observation(root: Path, release_id: str) -> dict[str, Any]:
    info = check.status(root)
    return {
        "configured_active": info["configured_active"], "configured_previous": info["configured_previous"],
        "effective_release": info["effective_release"], "runtime_identity": info["runtime_identity"],
        "candidate": next((item for item in info["candidates"] if item["release_id"] == release_id), None),
    }


def _print_observation(info: dict[str, Any], next_step: str) -> None:
    click.echo(f"配置的当前版本 {info['configured_active'] or '未核实'}，上一版本 {info['configured_previous'] or '未核实'}")
    click.echo(info["runtime_identity"]["message"])
    if candidate := info["candidate"]:
        click.echo(f"候选状态 {candidate['phase']}，原回退目标 {candidate['rollback_target'] or '未核实'}")
    click.echo(f"下一步：{next_step}")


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
    root = _root(ctx)
    report = check.preflight(root, commit, gate_verdict=gate_verdict, audit_signoff=audit_signoff)
    data = report.to_dict()
    exit_code = 0 if report.ok else 2
    if not as_json:
        for line in report.render():
            click.echo(line)
    next_step = ("核对本次批准、演练脚本及变更范围后，再决定是否部署。"
                 if report.ok else "核对未通过的预检项及缺失的证据，再重跑本次预检。")
    if report.ok and not check_only:
        assert drill_script is not None
        try:
            result = wiring.real_deploy(root, report, approver=approver, confirm_ref=confirm_ref, card_file=card_file, drill_script=drill_script)
        except LedgerError as error:
            raise click.ClickException(str(error)) from error
        except DeployError as error:
            exit_code = 3 if error.rolled_back else 4 if error.pointers_moved else 2
            data["result"] = {"ok": False, "message": str(error), "rolled_back": error.rolled_back, "pointers_moved": error.pointers_moved}
            next_step = "核对原发布状态、指针、备份及收口证据，运行 auto-pm release status --json 后按候选提示处理。"
        else:
            data["result"] = {"ok": True, "release_id": result.release_id, "change_id": result.change_id,
                              "receipt": str(result.receipt), "backup": str(result.backup),
                              "message": f"已部署 {result.release_id}，变更单 {result.change_id} 已完成，回执 {result.receipt}"}
            next_step = "保存原部署回执，核对启动版本。"
        if not as_json:
            click.echo(data["result"]["message"])
        data["ok"] = data["result"]["ok"]
    data["release_state"] = _release_observation(root, report.release_id)
    data["next_step"] = next_step
    if as_json:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        _print_observation(data["release_state"], next_step)
    ctx.exit(exit_code)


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

    root = _root(ctx)
    if not github_enabled(root):
        if as_json:
            click.echo(json.dumps({"ok": False, "gate": {"state": "disabled", "next_step": DISABLED},
                                   "next_step": DISABLED}, ensure_ascii=False))
        else:
            click.echo(DISABLED, err=True)
        ctx.exit(2)
    if not check_only:
        missing = [flag for flag, value in (("--confirm-ref", confirm_ref), ("--approver", approver)) if not value]
        if missing:
            raise click.ClickException("真发版还缺：" + "、".join(missing))
        if problem := user_evidence_problem(confirm_ref.strip()):
            raise click.ClickException(f"--confirm-ref 不被接受：{problem}；没有用户原话或看板点击记录不批准、不发版")
        require_runtime_identity_for_workspace(ctx)
        arm_for_heavy_job("deploy-gate")
    report = ship_mod.ship(
        root, commit, github=ship_mod.GhCli(root), confirm_ref="" if check_only else confirm_ref.strip(), approver=approver,
    )
    data = report.to_dict()
    data["release_state"] = _release_observation(root, report.release_id)
    candidate = data["release_state"]["candidate"]
    if report.gate["state"] != "pass":
        next_step = report.gate.get("next_step") or "核对本次提交的云端判决后重跑发版预检。"
    elif report.audit["state"] != "present":
        next_step = f"补齐本次候选的独立审计签字 {report.audit.get('path', '')}，再重跑预检。"
    elif candidate:
        next_step = candidate["next_step"]
    elif report.result and not report.result.get("ok"):
        next_step = "运行 auto-pm release status --json 核对本次部署的指针和原始备份。"
    else:
        next_step = ("经用户确认后可按本次预检部署。" if report.can_switch else "核对未通过的预检项后重跑。")
    data["next_step"] = next_step
    if as_json:
        click.echo(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        click.echo(f"发版：提交 {report.commit[:12] or '?'} → {report.release_id or '?'}（预检时的配置指针 {report.active_release or '?'}）")
        click.echo(f"  门禁：{report.gate['state']} {report.gate.get('run_url', '')} {report.gate['detail']}")
        click.echo(f"  审计签字：{report.audit['state']} {report.audit['detail']}")
        for item in data["preflight"]["checks"]:
            click.echo(f"  [{'PASS' if item['ok'] else 'FAIL'}] {item['name']}：{item['detail']}")
        for change in report.changes:
            click.echo(f"  改动：#{change['pr']} {change['title']}")
        click.echo(f"  能切换：{'是' if report.can_switch else '否'}")
        if report.result:
            click.echo(f"  结果：{report.result['message']}")
        _print_observation(data["release_state"], next_step)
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
        result = wiring.real_rollback(_root(ctx), backup_dir)
    except (DeployError, ops.ReleaseOpsError) as error:
        next_step = "保留原备份，运行 auto-pm release status --json 核对当前双指针及原回退目标。"
        if as_json:
            click.echo(json.dumps({"ok": False, "backup": str(backup_dir), "message": str(error),
                                   "next_step": next_step}, ensure_ascii=False, indent=2))
            ctx.exit(1)
        raise click.ClickException(f"{error}。下一步：{next_step}") from error
    result["next_step"] = "保留原备份和候选资料，运行 auto-pm release status --json 核对记录。"
    if as_json:
        click.echo(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        click.echo(f"回退目标 {result['active']}，启动器核实生效版本 {result['identity']['effective_release_id']}")
        click.echo(f"下一步：{result['next_step']}")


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
