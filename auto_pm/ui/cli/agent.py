"""AI 登记表命令（CHG-SCPT-2026-712）：内置五个以外的 AI 由用户本人在本机登记，登记后马上能开工位、声明身份、开分支。

* ``agent register <名字>``：只限用户本人（带任何 agent 标记都拒）；分支前缀固定是 ``<名字>/``；
* ``agent unregister <名字>``：只限用户本人；这个名字还有工位或有效占位就拒；
* ``agent list``：只读，列内置的和登记的（``--all`` 连已注销的一起列）。

登记表在本机账本里（``R/.auto-pm/continuity.db``），每台电脑各登记一次；只在控制根跑。

退出码：0 成功；1 被安全检查拒绝（说明里写了原因和下一步）；2 用法或账本出错。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import click

from auto_pm.app_context import AppContext
from auto_pm.application.core.agent_registry import (
    VIA,
    AgentRegistration,
    AgentRegistryError,
    AgentRegistryRefusedError,
    AgentRegistryService,
    user_only_refusal,
)
from auto_pm.application.core.agent_worktree_service import BUILTIN_ROSTER
from auto_pm.application.core.lease_handover_service import agent_markers
from auto_pm.ui.cli.caller_path import CallerPath
from auto_pm.ui.cli.runtime_identity_guard import check_workspace_runtime


def _root(ctx: click.Context) -> str:
    app_ctx: AppContext = ctx.find_root().obj
    return app_ctx.control_root or app_ctx.workspace_root or os.getcwd()


def _fail(error: AgentRegistryError) -> None:
    refused = isinstance(error, AgentRegistryRefusedError)
    click.echo(f"{'拒绝' if refused else '错误'} {error}", err=True)
    raise SystemExit(1 if refused else 2)


def _shown(item: AgentRegistration) -> str:
    line = f"{item.name}  分支前缀 {item.branch_prefix}  登记：{item.registered_by}，{item.registered_at}（{item.source_ref}）"
    if not item.active:
        line += f"  已注销：{item.retired_by}，{item.retired_at}"
    return line


@click.group(name="agent")
def agent_group() -> None:
    """AI 登记表：内置五个以外的 AI 由用户本人登记（只在控制根；登记、注销只限用户本人）"""


@agent_group.command("register")
@click.argument("name")
@click.option("--via", type=click.Choice(VIA), default="terminal", show_default=True, help="从哪里登记的（看板按钮传 board）")
@click.pass_context
def agent_register(ctx: click.Context, name: str, via: str) -> None:
    """登记一个新 AI：名字小写字母开头、2～20 位小写字母和数字，分支前缀自动是 <名字>/（只限用户本人）"""

    if agent_markers(os.environ):  # 只限用户本人：带任何 agent 标记一律拒（命令层先拦一道，服务层再拦一道）
        _fail(AgentRegistryRefusedError(user_only_refusal("登记新 AI")))
    check_workspace_runtime(ctx)
    try:
        done = AgentRegistryService(_root(ctx)).register(name, via=via)
    except AgentRegistryError as error:
        _fail(error)
        return
    click.echo(f"已登记 {done.name}：分支前缀 {done.branch_prefix}，登记人 {done.registered_by}，{done.registered_at}")
    click.echo(
        f"这个 AI 现在可以：用 AUTO_PM_AGENT={done.name}（Windows 用 pm-as-agent.ps1 {done.name}）运行驾驶舱命令，"
        f"main.py worktree open {done.name} <卡号> 开工位，分支名 {done.branch_prefix}<卡号>"
    )


@agent_group.command("unregister")
@click.argument("name")
@click.pass_context
def agent_unregister(ctx: click.Context, name: str) -> None:
    """注销一个登记的 AI：还有工位或有效占位就拒；登记记录留着（只限用户本人）"""

    if agent_markers(os.environ):  # 只限用户本人：带任何 agent 标记一律拒（命令层先拦一道，服务层再拦一道）
        _fail(AgentRegistryRefusedError(user_only_refusal("注销 AI")))
    check_workspace_runtime(ctx)
    try:
        done = AgentRegistryService(_root(ctx)).unregister(name)
    except AgentRegistryError as error:
        _fail(error)
        return
    click.echo(f"已注销 {done.name}（{done.retired_by}，{done.retired_at}）；以后带这个名字的 AI 会被拒，登记记录留着")


@agent_group.command("list")
@click.option("--json", "as_json", is_flag=True, help="机器可读输出")
@click.option("--all", "include_retired", is_flag=True, help="连已注销的一起列")
@click.pass_context
def agent_list(ctx: click.Context, as_json: bool, include_retired: bool) -> None:
    """列出名册：内置的五个和本机登记的 AI（只读）"""

    # 只读：运行身份有冲突只在 stderr 提醒，不拦（看板只解析 stdout）
    check_workspace_runtime(ctx, read_only=True)
    try:
        registered = AgentRegistryService(_root(ctx)).list(include_retired=include_retired)
    except AgentRegistryError as error:
        _fail(error)
        return
    if as_json:
        click.echo(
            json.dumps(
                {
                    "builtin": [{"name": name, "branch_prefix": prefix} for name, prefix in BUILTIN_ROSTER.items()],
                    "registered": [item.as_json() for item in registered],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    click.echo("内置：" + "、".join(f"{name}（{prefix}）" for name, prefix in BUILTIN_ROSTER.items()))
    if not registered:
        click.echo("登记的：还没有（用户本人在看板“工作树与分支”页点“登记新 AI”，或运行 main.py agent register <名字>）")
        return
    click.echo(f"登记的：{len(registered)} 个")
    for item in registered:
        click.echo("  " + _shown(item))


@agent_group.command("credential")
@click.argument("provider")
@click.option("--output", type=CallerPath(path_type=Path), required=True, help="工程外的新私密文件")
@click.pass_context
def credential(ctx: click.Context, provider: str, output: Path) -> None:
    """本人为本机 Agent 签发或轮换访问凭据。口令只在交互式终端输入。"""
    from auto_pm.application.core.desk_access import DeskCredentialStore
    from auto_pm.application.core.studio_state_service import require_owner_session

    try:
        require_owner_session()
        pin = click.prompt("工作室负责人口令", hide_input=True)
        DeskCredentialStore(_root(ctx)).issue_to_file(provider, pin=pin, destination=output)
    except (RuntimeError, OSError, ValueError) as error:
        raise click.ClickException(str(error)) from error
    click.echo(json.dumps({"provider": provider, "issued": True, "credential_environment": "AUTO_PM_DESK_CREDENTIAL_FILE"}))


@agent_group.command("desk")
@click.argument("action", type=click.Choice(("orient", "claim", "submit")))
@click.option("--project-id", required=True)
@click.option("--request-id", required=True)
@click.pass_context
def desk(ctx: click.Context, action: str, project_id: str, request_id: str) -> None:
    """查询原单、领取隔离工位或交独立品控。成功或拒绝都以 JSON 返回。"""
    from auto_pm.application.core.agent_desk import AgentDeskService
    from auto_pm.ui.cli.runtime_identity_guard import require_runtime_identity

    try:
        if action != "orient":
            require_runtime_identity(ctx, project_id)
        result = AgentDeskService(_root(ctx)).act(action, project_id=project_id, request_id=request_id)
    except (RuntimeError, OSError, ValueError, click.ClickException) as error:
        click.echo(json.dumps({"schema_version": "agent-desk.v1", "action": action, "ok": False,
                               "reason": str(error)}, ensure_ascii=False))
        ctx.exit(1)
    click.echo(json.dumps({"ok": True, **result}, ensure_ascii=False))


@agent_group.command("onboard")
@click.option("--project-id", default="", help="已登记项目编号（多项目工作区必须显式指定）")
@click.option("--expect-identity", default="", help="驾驶舱窗口交接的项目绑定身份摘要")
@click.option("--personal-handoff", is_flag=True, help="要求使用原个人登记")
@click.option("--team-handoff", is_flag=True, help="要求使用原团队名册")
@click.option("--json", "as_json", is_flag=True, help="机器可读 JSON 输出")
@click.pass_context
def onboard(
    ctx: click.Context,
    project_id: str,
    expect_identity: str,
    personal_handoff: bool,
    team_handoff: bool,
    as_json: bool,
) -> None:
    """单项目只读入门体检：零落盘、不扫描兄弟项目、不联网、输出阶段与岗位角色引导。"""
    from auto_pm.application.core.agent_onboard_service import (
        SCHEMA_VERSION,
        AgentOnboardError,
        AgentOnboardService,
    )

    root_ctx = ctx.find_root()
    app_ctx = root_ctx.obj if isinstance(root_ctx.obj, AppContext) else None
    workspace_root = str(
        (app_ctx.workspace_root if app_ctx is not None else None)
        or root_ctx.params.get("workspace")
        or os.getcwd()
    )
    control_root = str(
        (app_ctx.control_root if app_ctx is not None else None)
        or root_ctx.params.get("control_root")
        or workspace_root
    )
    try:
        result = AgentOnboardService(workspace_root, control_root=control_root).onboard(
            project_id=project_id,
            expect_identity=expect_identity,
            personal_handoff=personal_handoff,
            team_handoff=team_handoff,
        )
    except (AgentOnboardError, OSError, ValueError) as error:
        if as_json:
            failure = {"schema_version": SCHEMA_VERSION, "ok": False, "reason": str(error)}
            if isinstance(error, AgentOnboardError) and error.reason_code:
                failure["reason_code"] = error.reason_code
            click.echo(json.dumps(failure, ensure_ascii=False))
        else:
            click.echo(f"拒绝：{error}", err=True)
        ctx.exit(1)
    if as_json:
        click.echo(json.dumps({"ok": result["zero_orders"] is not None, **result}, ensure_ascii=False, indent=2))
        if result["zero_orders"] is None:
            ctx.exit(1)
        return
    project = result["project"]
    role = result["role"]
    click.echo(f"项目：{project['project_id']}（{project['name']}）  技术栈：{project['stack']}")
    click.echo(f"阶段：{result['stage']}  下一步：{result['next_action']}")
    click.echo(f"岗位角色：{role['role_id']}（依据：{role['selection_basis']}；执行栈参考：{role['stack_execution_role']}）")
    for check in result["checks"]:
        click.echo(f"  [{check['status']}] {check['label']}：{check['summary']}")
    for spec in result["specifications"]["applicable"]:
        click.echo(f"  {spec['spec_id']} {spec['version']} · {spec['status']}")
    if result["specifications"]["missing"]:
        click.echo("  缺项 " + "、".join(result["specifications"]["missing"]))
    for mission in result["resume_pointers"]["missions"]:
        click.echo(f"  原工单 {mission['request_id'] or mission['mission_id']} · {mission['state']} · {mission['workstation_status']} · {mission['resume_action']}")
        if mission["checkpoint_id"]:
            click.echo(f"  原 Run {mission['run_id']} · 断点 {mission['checkpoint_id']}")
        for spec in mission["approved_specifications"]:
            click.echo(f"  原卡规范 {spec['spec_id']} {spec['version']} · {mission['specification_verification']}")
    for spec in result["handoff_specifications"]["applicable"]:
        click.echo(f"  交接规范 {spec['spec_id']} {spec['version']} · {spec['status']}")
    if result["suggested_docs"]:
        click.echo("建议优先阅读：" + "、".join(result["suggested_docs"]))
    if result["zero_orders"] is None:
        ctx.exit(1)


@agent_group.command("clarify")
@click.option("--project-id", default="", help="已登记项目编号（多项目工作区必须显式指定）")
@click.option("--expect-identity", default="", help="驾驶舱窗口交接的项目与个人账本绑定身份摘要")
@click.option("--personal-handoff", is_flag=True, help="要求使用原个人登记")
@click.option("--team-handoff", is_flag=True, help="要求使用原团队名册")
@click.option("--objective", default="", help="负责人提出的需求目标原文")
@click.option("--acceptance", "acceptance_criteria", multiple=True, help="可机判验收标准（可重复）")
@click.option("--scope", "scope_paths", multiple=True, help="拟修改项目内相对路径（可重复）")
@click.option("--json", "as_json", is_flag=True, help="机器可读 JSON 输出")
@click.pass_context
def clarify(
    ctx: click.Context,
    project_id: str,
    expect_identity: str,
    personal_handoff: bool,
    team_handoff: bool,
    objective: str,
    acceptance_criteria: tuple[str, ...],
    scope_paths: tuple[str, ...],
    as_json: bool,
) -> None:
    """只读需求澄清闸门：提交待批范围卡前校验需求清晰度与项目内范围边界，零写盘。"""
    from auto_pm.application.core.agent_onboard_service import (
        CLARIFY_SCHEMA_VERSION,
        AgentOnboardError,
        AgentOnboardService,
    )
    from auto_pm.application.core.project_specification import specification_summary

    root_ctx = ctx.find_root()
    app_ctx = root_ctx.obj if isinstance(root_ctx.obj, AppContext) else None
    workspace_root = str(
        (app_ctx.workspace_root if app_ctx is not None else None)
        or root_ctx.params.get("workspace")
        or os.getcwd()
    )
    control_root = str(
        (app_ctx.control_root if app_ctx is not None else None)
        or root_ctx.params.get("control_root")
        or workspace_root
    )
    try:
        result = AgentOnboardService(workspace_root, control_root=control_root).clarify(
            project_id=project_id,
            expect_identity=expect_identity,
            personal_handoff=personal_handoff,
            team_handoff=team_handoff,
            objective=objective,
            acceptance_criteria=acceptance_criteria,
            scope_paths=scope_paths,
        )
    except (AgentOnboardError, OSError, ValueError) as error:
        if as_json:
            failure = {"schema_version": CLARIFY_SCHEMA_VERSION, "ok": False, "reason": str(error)}
            if isinstance(error, AgentOnboardError) and error.reason_code:
                failure["reason_code"] = error.reason_code
            click.echo(json.dumps(failure, ensure_ascii=False))
        else:
            click.echo(f"拒绝：{error}", err=True)
        ctx.exit(1)
    if as_json:
        click.echo(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
        return
    click.echo(f"阶段：{result['stage']}  下一步：{result['next_action']}")
    specs = result["specifications"]
    click.echo(specification_summary(specs))
    for item in specs["applicable"]:
        click.echo(f"  {item['spec_id']} {item['version']} · {item['status']}")
    if specs["missing"]:
        click.echo("  缺项 " + "、".join(specs["missing"]))
    for question in result["questions"]:
        click.echo(f"  - {question}")
