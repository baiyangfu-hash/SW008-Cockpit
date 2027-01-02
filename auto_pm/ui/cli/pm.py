"""Compact PM cold-start commands."""

from __future__ import annotations

import hmac
import json
import os
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, TypeVar, cast

import click
from click.core import ParameterSource
from pydantic import ValidationError

from auto_pm import __version__
from auto_pm.app_context import AppContext
from auto_pm.application.core.acceptance_runner import refusal_reason
from auto_pm.application.core.agent_worktree_service import caller_agent
from auto_pm.application.core.boss_today_service import (
    BossTodayError,
    BossTodayService,
    format_boss_today_text,
)
from auto_pm.application.core.claim_service import ClaimService, claim_overlap
from auto_pm.application.core.control_root_sync import (
    ControlRootSyncService,
    OwnerLookup,
    live_run_owner_lookup,
)
from auto_pm.application.core.pm_facade_service import PmFacadeError, PmFacadeService
from auto_pm.application.core.pm_intake_service import PmIntakeError, PmIntakeService
from auto_pm.application.core.pm_resume_service import PmResumeError, PmResumeService
from auto_pm.application.core.station_presence import orient_lines
from auto_pm.application.core.work_registry_service import WorkRegistryService
from auto_pm.application.core.workspace_context_service import (
    WorkspaceContextError,
    WorkspaceContextService,
)
from auto_pm.application.core.worktree_policy_service import (
    WorktreePolicyError,
    WorktreePolicyService,
)
from auto_pm.contracts.acceptance_command import command_hints
from auto_pm.contracts.continuity_query import QueriedAction
from auto_pm.contracts.continuity_resume import ContinuityResume, validate_query_resume
from auto_pm.contracts.execution_adapter import ExecutionAdapterKind
from auto_pm.contracts.intake import (
    NOTE_ACTOR_NO_MARKER,
    NOTE_ACTOR_UNKNOWN,
    ChangeAction,
    Disposition,
    IntakeClassification,
    IntakeKind,
    IntakeStatus,
    NoteStatus,
    TriageTicket,
    UrgentCriterion,
    note_actor_label,
)
from auto_pm.contracts.plan_checklist import (
    SAFETY_CIRCUIT_CHOICES,
    PlanChecklist,
    parse_acceptance_check,
)
from auto_pm.contracts.pm_facade import PlanningExecutionGrant, PlanningScopeCard, PmIntent
from auto_pm.domain.change.constants import DOMAINS
from auto_pm.domain.change.decision_service import DecisionError, DecisionService
from auto_pm.infrastructure import memory_gate_status
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError
from auto_pm.infrastructure.personal_workspace import (
    is_plain_personal_workspace,
    personal_state_root,
)
from auto_pm.infrastructure.state_backup import read_state_backup_status
from auto_pm.ui.agent_handoff import installed_cli_argv
from auto_pm.ui.cli.approval_pin import (
    approval_pin_enforced,
    read_approval_pin,
    refuse_agent_approval,
)
from auto_pm.ui.cli.caller_path import CallerPath, caller_cwd_default
from auto_pm.ui.cli.runtime_identity_guard import (
    project_of_mission,
    project_of_planning_request,
    require_runtime_identity,
)

_F = TypeVar("_F", bound=Callable[..., Any])
_KIND_CHOICES = tuple(item.value.lower() for item in IntakeKind)
_ACTION_CHOICES = tuple(item.value.lower() for item in ChangeAction)


def _plain_error(error: BaseException) -> str:
    """Say a refused input in plain words (TD-SW008-571).

    A pydantic ``ValidationError`` (raised directly, or wrapped by a service error) is shown as one
    ``--option: reason`` line per field, without the model name, the echoed input or the pydantic URL;
    every other error keeps its own text.  Only ``pm inbox add`` uses it: there every field is a command option.
    """

    cause: BaseException | None = error
    while cause is not None and not isinstance(cause, ValidationError):
        cause = cause.__cause__
    if cause is None:
        return str(error)
    lines = []
    for item in cause.errors(include_url=False, include_input=False):
        location = [str(part) for part in item.get("loc", ())]
        field = "--" + location[0].replace("_", "-") if location else "参数组合"
        if len(location) > 1:
            field += "（" + ".".join(location[1:]) + "）"
        message = str(item.get("msg", "")).removeprefix("Value error, ")
        lines.append(f"  {field}: {message}")
    return "参数不合格，命令没有执行：\n" + "\n".join(lines)


@click.group(name="pm")
def pm_group() -> None:
    """面向用户的 PM 门面：计划、确认、执行、恢复与验收。"""


@pm_group.command(name="catalog")
@click.argument("path", nargs=-1)
@click.pass_context
def catalog_pm(ctx: click.Context, path: tuple[str, ...]) -> None:
    """输出当前构建的命令与参数目录（JSON），不执行被查询的命令。

    例如：auto-pm pm catalog pm plan。列出语法不代表当前状态允许执行；
    项目状态与下一步请查询 pm orient --json。
    """
    def children(parent: click.Context) -> list[tuple[str, click.Command]]:
        if not isinstance(parent.command, click.Group):
            return []
        commands = []
        for name in parent.command.list_commands(parent):
            child = parent.command.get_command(parent, name)
            if child is not None and not child.hidden:
                commands.append((name, child))
        return commands

    def describe(current: click.Context, parts: tuple[str, ...]) -> Iterator[dict[str, Any]]:
        command = current.command
        if parts:
            yield {
                "path": parts,
                "description": command.help or "",
                "deprecated": command.deprecated,
                "parameters": [
                    {
                        "name": param.name,
                        "kind": "option" if isinstance(param, click.Option) else "argument",
                        "flags": param.opts + param.secondary_opts if isinstance(param, click.Option) else [],
                        "required": param.required,
                        "repeatable": param.multiple or param.nargs == -1,
                        "nargs": param.nargs,
                        "takes_value": not (isinstance(param, click.Option) and param.is_flag),
                        "type": param.type.name,
                        "choices": [str(x) for x in param.type.choices] if isinstance(param.type, click.Choice) else [],
                        "help": param.help if isinstance(param, click.Option) else "",
                    }
                    for param in command.params
                    if not (isinstance(param, click.Option) and param.hidden)
                ],
            }
        for name, child in children(current):
            yield from describe(click.Context(child, info_name=name, parent=current), (*parts, name))

    selected = ctx.find_root()
    for segment in path:
        child = dict(children(selected)).get(segment)
        if child is None:
            raise click.ClickException(f"目录没有这个命令路径: {' '.join(path)}")
        selected = click.Context(child, info_name=segment, parent=selected)
    click.echo(json.dumps({
        "schema_version": "cli-syntax-catalog.v1",
        "state_query": ["pm", "orient", "--json"],
        "commands": list(describe(selected, path)),
    }, ensure_ascii=False, indent=2))


def _facade(ctx: click.Context) -> PmFacadeService:
    app_ctx: AppContext = ctx.find_root().obj
    return PmFacadeService(
        app_ctx.control_root,
        execution_root=app_ctx.workspace_root,
    )


def _control_root_path(ctx: click.Context) -> str:
    """The root the Facade writes to; the approval PIN is looked up in the same root (audit 72, high-2)."""

    app_ctx: AppContext = ctx.find_root().obj
    return str(app_ctx.control_root)


def _live_run_owners(root: str, project_id: str) -> OwnerLookup | None:
    """Who holds an uncommitted control-root file, from the ledger's live Runs; None when there is no ledger or project to ask.

    Read-only: it never creates ``continuity.db`` (a fresh clone has none until the first ``_ensure_continuity_store``).
    """

    if not project_id:
        return None
    try:
        store = ContinuityStore(root)
        return live_run_owner_lookup(store, project_id) if store.ledger_exists() else None
    except Exception:  # noqa: BLE001 - a hint must never stop the command it decorates
        return None


_CLAIM_LIST_HINT = (
    "沿用本次 CLI 入口、工作区和控制根参数，将 `pm` 及其后全部参数换为 `claim list` 联网核对占位。"
    "离线用 `claim list --no-fetch`，仅查本机缓存，结果可能过期，不能据此认定无人占位。"
)


def _claims_notice(root: str, scope_paths: tuple[str, ...], *, echo: bool = True) -> list[dict[str, object]]:
    """Other parties' active claims from the last fetch (no network here), and the ones that overlap this project's scope (D-39).

    Hints go to stderr like the control-root notice; a clone with no claims or no Git answer says nothing and never fails.
    The view is this clone's last fetch, so every line says so and points to ``claim list``, which fetches: a claim
    released or reclaimed since then must not read as held here while ``claim list`` calls it free (TD-SW008-578).
    """

    try:
        service = ClaimService(root)
        active = [claim for claim in service.all_claims(fetch=False) if not claim.free]
    except Exception:  # noqa: BLE001 - a hint must never stop the command it decorates
        return []
    result: list[dict[str, object]] = []
    for claim in active:
        clash = claim_overlap(scope_paths, claim.paths) if scope_paths else ()
        result.append({**claim.as_json(), "overlaps_scope": list(clash)})
        if not echo:
            continue
        text = f"本机上次抓到的占位里，有人领着 {claim.label()}（到期 {claim.expires_at}），要改：{'、'.join(claim.paths)}"
        if clash:
            click.echo(f"⚠️ [领卡占位] {text}——和本项目范围重叠：{'、'.join(clash)}。开工前先和对方确认。", err=True)
        else:
            click.echo(f"ℹ️ [领卡占位] {text}", err=True)
    if echo and active:
        click.echo(
            f"ℹ️ [领卡占位] 以上是本机上次抓取的记录（这条提示不联网），之后可能已放下或被收回。{_CLAIM_LIST_HINT}",
            err=True,
        )
    return result


def _control_root_sync_notice(ctx: click.Context, *, project_id: str = "", scope_paths: tuple[str, ...] = ()) -> None:
    """Tell the user now, in plain words, if the control root does not match ``origin/main`` -- not only at ``run start``.

    Read-only and never fatal: hints go to stderr (stdout stays the command's own output), a Git that cannot answer
    (offline, no origin) becomes one 'not verified' line, and nothing is fetched, synced or changed.
    """

    try:
        root = _control_root_path(ctx)
        owners = _live_run_owners(root, project_id)
        service = ControlRootSyncService(root, owner_of=owners) if owners else ControlRootSyncService(root)
        scope = scope_paths or service.project_scope(project_id)
        report = service.check(scope)
        show_team_claims = personal_state_root(root) is None
    except Exception as error:  # a hint must never stop the command it decorates
        click.echo(f"⚠️ [控制根同步] 未能核对控制根与 origin/main：{error}", err=True)
        return
    for line in report.lines():
        click.echo(f"⚠️ [控制根同步] {line}", err=True)
    if show_team_claims:
        _claims_notice(root, scope)


def _require_control_root(ctx: click.Context) -> None:
    app_ctx: AppContext = ctx.find_root().obj
    WorktreePolicyService(app_ctx.control_root).require_control_root()


def _classification_options(function: _F) -> _F:
    """Add the options that classify a plan request (shared by ``plan`` and ``approve``)."""

    options = (
        click.option(
            "--kind",
            type=click.Choice(_KIND_CHOICES, case_sensitive=False),
            default=None,
            help="分类：iteration 正常迭代 | bug 缺陷 | change 功能变更 | urgent 紧急 | debt 技术债",
        ),
        click.option(
            "--change-action",
            type=click.Choice(_ACTION_CHOICES, case_sensitive=False),
            default=None,
            help="功能变更的动作（仅 --kind change）：add 增加 | modify 修改 | reduce 减少 | freeze 冻结 | remove 移除",
        ),
        click.option("--domain", default="", help="技术领域；缺省时按项目技术栈推断"),
        click.option(
            "--impact-scope", "impact_scope", multiple=True, help="影响范围，可重复；缺省 MODULE"
        ),
        click.option(
            "--inbox-id",
            default="",
            help="把一条已确认的收件箱条目转为本计划；分类（--kind 等）直接取自条目，不用重填",
        ),
    )
    for option in reversed(options):
        function = option(function)
    return function


_PLAN_REQUIRED = "【必填】"
_APPROVE_REQUIRED = "【带全参数批准时必填】"


def _checklist_option_group(required: str) -> Callable[[_F], _F]:
    """The plan poka-yoke fields (计划防呆必填栏) shared by ``plan`` and ``approve``; ``required`` says when they are mandatory (TD-SW008-572)."""

    def decorate(function: _F) -> _F:
        options = (
            click.option("--original-request", default="", help=f"{required}①需求原文：一字不改照抄用户原话"),
            click.option(
                "--safety-circuit",
                default="",
                help=f"{required}④是否涉及安全回路（急停/安全门/光栅/联锁等）：只能填 是 或 否",
            ),
            click.option(
                "--check",
                "checks",
                multiple=True,
                help=f"{required}⑤验收命令，格式“命令 => 退出码”，按 --acceptance 的顺序一条对一条，可重复",
            ),
            click.option("--rollback", default="", help=f"{required}⑦回退办法：出问题时怎么退回去"),
        )
        for option in reversed(options):
            function = option(function)
        return function

    return decorate


def _plan_checklist(
    original_request: str,
    safety_circuit: str,
    checks: tuple[str, ...],
    rollback: str,
    *,
    ctx: click.Context | None = None,
) -> PlanChecklist:
    try:
        parsed = tuple(parse_acceptance_check(raw) for raw in checks)
    except ValueError as error:
        raise click.ClickException(str(error)) from error
    for number, check in enumerate(parsed, start=1):
        # Advice only (the refusals are in ``plan_checklist_problems``): legal commands that are fragile on a Chinese console.
        for hint in command_hints(check.command):
            click.echo(f"⚠️ [验收命令] 第 {number} 条：{hint}", err=True)
        if ctx is not None and check.command.strip():
            # D-30: say now what ``pm verify`` would refuse later (the other platform's quoting, an executable that is not
            # there).  A warning, not a refusal: the plan may be written on a machine other than the one that verifies.
            control_root = getattr(ctx.find_root().obj, "control_root", None)
            if control_root is not None:
                reason = refusal_reason(check.command, cwd=control_root)
                if reason:
                    click.echo(f"⚠️ [验收命令] 第 {number} 条：批准后 `pm verify` 会拒绝执行它（{reason}）；已批准的计划改不了，现在就改", err=True)
    safety = safety_circuit.strip()
    return PlanChecklist(
        original_request=original_request,
        safety_circuit=safety if safety in SAFETY_CIRCUIT_CHOICES else "",
        acceptance_checks=parsed,
        rollback=rollback,
    )


def _enum_or_none(enum_type: Any, value: str | None) -> Any:
    return None if value is None else enum_type(value.upper())


def _resolve_filing(
    ctx: click.Context,
    *,
    project_id: str,
    request_id: str,
    kind: str | None,
    change_action: str | None,
    domain: str,
    impact_scope: tuple[str, ...],
    inbox_id: str,
    from_draft: bool,
    dry_run: bool = False,
) -> tuple[IntakeClassification, str]:
    """Decide how a plan request is filed; a request nothing classifies is refused."""

    app_ctx: AppContext = ctx.find_root().obj
    try:
        _require_control_root(ctx)
        if from_draft:
            project_id = (
                ContinuityStore(app_ctx.control_root).get_planning_draft(request_id).subject_project_id
            )
        require_runtime_identity(ctx, project_id)
        if not dry_run:  # a dry run creates nothing, not even an empty ledger
            _ensure_continuity_store(ctx)  # after the identity check: a refused caller must not create anything
        classification, item_id = PmIntakeService(app_ctx.workspace_root, control_root=app_ctx.control_root).plan_classification(
            project_id,
            request_id=request_id,
            kind=_enum_or_none(IntakeKind, kind),
            change_action=_enum_or_none(ChangeAction, change_action),
            domain=domain,
            impact_scope=impact_scope,
            inbox_id=inbox_id,
        )
    except (PmIntakeError, ContinuityStoreError, ValueError, WorktreePolicyError) as error:
        raise click.ClickException(str(error)) from error
    if classification is None:
        raise click.ClickException(
            "新需求必须分类：请给出 --kind（iteration|bug|change|urgent|debt）或 --inbox-id"
        )
    return classification, item_id


def _dry_run_plan(
    ctx: click.Context,
    *,
    project_id: str,
    request_id: str,
    objective: str,
    acceptance: tuple[str, ...],
    scope_paths: tuple[str, ...],
    risks: tuple[str, ...],
    non_goals: tuple[str, ...],
    adapter: str | None,
    approved_model: str,
    allowed_providers: tuple[str, ...],
    prerequisite_work_ids: tuple[str, ...],
    declared_dirty_paths: tuple[str, ...],
    plan_checklist: PlanChecklist,
    classification: IntakeClassification,
    intake_item_id: str,
) -> None:
    """``pm plan --dry-run``: every check ``plan`` makes before it writes, then a plain-words account of what a real run would do.

    The plan hash is not shown: it contains the CHG number a real run reserves, which a dry run must not take.
    """

    try:
        _require_control_root(ctx)
        found = _facade(ctx).check_planning_request(
            PmIntent(
                subject_project_id=project_id,
                request_id=request_id,
                objective=objective,
                acceptance_criteria=acceptance,
            ),
            scope_paths=scope_paths,
            risks=risks,
            non_goals=non_goals,
            execution_grant=PlanningExecutionGrant(
                adapter=ExecutionAdapterKind(cast(str, adapter)),
                approved_model=approved_model,
                allowed_providers=allowed_providers,
                prerequisite_work_ids=prerequisite_work_ids,
                declared_dirty_paths=declared_dirty_paths,
                plan_checklist=plan_checklist,
            ),
            classification=classification,
            intake_item_id=intake_item_id,
            preview_specs=True,
        )
    except (PmFacadeError, ValueError, WorktreePolicyError) as error:
        raise click.ClickException(str(error)) from error
    filing = found.classification
    payload = {
        "schema_version": "pm-plan-dry-run.v1",
        "dry_run": True,
        "ok": True,
        "project_id": project_id,
        "request_id": request_id,
        "scope_paths": list(found.scope_paths),
        "declared_dirty_paths": list(found.declared_dirty_paths),
        "kind": filing.kind.value if filing is not None else "",
        "domain": filing.domain if filing is not None else "",
        "intake_item_id": found.intake_item_id,
        "would_write": [
            "planning draft in the ledger",
            "a reserved CHG number and its change file under the project's change folder (uncommitted, in the control root)",
            "the scope card, waiting for approval",
        ],
        "note": "dry run: nothing was written; run the same command without --dry-run to file it",
    }
    click.echo(json.dumps(payload, ensure_ascii=False, indent=2))


def _emit_card(ctx: click.Context, action: str, mission_id: str, root_work_id: str = "", evidence_ref: str = "") -> None:
    try:
        _require_control_root(ctx)
        require_runtime_identity(ctx, project_of_mission(ctx, mission_id))
        facade = _facade(ctx)
        if action == "plan":
            card = facade.plan(mission_id)
        elif action == "approve":
            card = facade.approve(mission_id, root_work_id)
        elif action == "confirm-start":
            card = facade.confirm_start(mission_id, approval_evidence_ref=evidence_ref)
        elif action == "execute":
            card = facade.execute(mission_id)
        elif action == "accept":
            card = facade.accept(mission_id)
        else:  # pragma: no cover - static command wiring
            raise RuntimeError(f"unknown PM action: {action}")
    except (PmFacadeError, WorktreePolicyError) as error:
        raise click.ClickException(str(error)) from error
    click.echo(card.model_dump_json(indent=2))


def _planning_scope_card(
    ctx: click.Context,
    *,
    project_id: str,
    request_id: str,
    objective: str,
    acceptance: tuple[str, ...],
    scope_paths: tuple[str, ...],
    risks: tuple[str, ...],
    non_goals: tuple[str, ...],
    adapter: str | None,
    approved_model: str,
    declared_dirty_paths: tuple[str, ...],
    plan_checklist: PlanChecklist,
    classification: IntakeClassification | None = None,
    intake_item_id: str = "",
    preview_only: bool = False,
) -> PlanningScopeCard:
    missing = [
        name
        for name, value in (
            ("--project-id", project_id),
            ("--request-id", request_id),
            ("--objective", objective),
            ("--acceptance", acceptance),
            ("--scope", scope_paths),
            ("--risk", risks),
            ("--non-goal", non_goals),
            ("--adapter", adapter),
            ("--approved-model", approved_model),
        )
        if not value
    ]
    if missing:
        raise click.ClickException(
            "新需求 plan 缺少必填参数: " + ", ".join(missing)
        )
    try:
        _require_control_root(ctx)
        intent = PmIntent(
            subject_project_id=project_id,
            request_id=request_id,
            objective=objective,
            acceptance_criteria=acceptance,
        )
        facade = _facade(ctx)
        build = (
            facade.preview_planning_scope_card if preview_only else facade.create_planning_scope_card
        )
        return build(
                intent,
                scope_paths=scope_paths,
                risks=risks,
                non_goals=non_goals,
                execution_grant=PlanningExecutionGrant(
                    adapter=ExecutionAdapterKind(cast(str, adapter)),
                    approved_model=approved_model,
                    declared_dirty_paths=declared_dirty_paths,
                    plan_checklist=plan_checklist,
                ),
                classification=classification,
                intake_item_id=intake_item_id,
            )
    except (PmFacadeError, ValueError, WorktreePolicyError) as error:
        raise click.ClickException(str(error)) from error


def _submit_scope_card(
    ctx: click.Context,
    *,
    request_id: str,
    project_id: str,
    objective: str,
    acceptance: tuple[str, ...],
    scope_paths: tuple[str, ...],
    risks: tuple[str, ...],
    non_goals: tuple[str, ...],
    adapter: str | None,
    approved_model: str,
    allowed_providers: tuple[str, ...],
    prerequisite_work_ids: tuple[str, ...],
    declared_dirty_paths: tuple[str, ...],
    plan_checklist: PlanChecklist,
    submitted_by: str,
    from_draft: bool,
    classification: IntakeClassification,
    intake_item_id: str,
) -> PlanningScopeCard:
    """Persist the scope card of a draft (creating the draft first unless it already exists)."""
    try:
        _require_control_root(ctx)
        facade = _facade(ctx)
        if not from_draft:
            facade.create_planning_draft(
                PmIntent(
                    subject_project_id=project_id,
                    request_id=request_id,
                    objective=objective,
                    acceptance_criteria=acceptance,
                )
            )
        submitted = facade.submit_planning_scope_card(
            request_id,
            scope_paths=scope_paths,
            risks=risks,
            non_goals=non_goals,
            execution_grant=PlanningExecutionGrant(
                adapter=ExecutionAdapterKind(cast(str, adapter)),
                approved_model=approved_model,
                allowed_providers=allowed_providers,
                prerequisite_work_ids=prerequisite_work_ids,
                declared_dirty_paths=declared_dirty_paths,
                plan_checklist=plan_checklist,
            ),
            submitted_by=submitted_by,
            classification=classification,
            intake_item_id=intake_item_id,
        )
    except (PmFacadeError, ValueError, WorktreePolicyError) as error:
        raise click.ClickException(str(error)) from error
    return submitted.card


def _emit_plan_approval(card: PlanningScopeCard, work_state: str) -> None:
    click.echo(
        json.dumps(
            {
                "schema_version": "pm-plan-approval.v1",
                "request_id": card.request_id,
                "subject_project_id": card.subject_project_id,
                "change_id": card.change_id,
                "plan_hash": card.plan_hash,
                "authorization_status": "AUTHORIZED",
                "work_state": work_state,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


@pm_group.command(name="plan")
@click.option("--mission-id", default="", help="兼容旧入口：已有 Mission 编号")
@click.option("--project-id", default="", help="【新需求必填】所属项目 PID")
@click.option("--request-id", default="", help="【必填】用户请求幂等标识（按已存草稿提交时只给它）")
@click.option("--objective", default="", help="【新需求必填】需求目标")
@click.option("--acceptance", multiple=True, help="【新需求必填】验收条件，可重复")
@click.option("--scope", "scope_paths", multiple=True, help="【必填】②可改范围：精确文件范围，可重复")
@click.option("--risk", "risks", multiple=True, help="【必填】⑥明确风险，可重复，不能只写“无”")
@click.option("--non-goal", "non_goals", multiple=True, help="【必填】非目标（这次不做什么），可重复")
@click.option(
    "--adapter",
    type=click.Choice(tuple(item.value for item in ExecutionAdapterKind)),
    default=None,
    help="【必填】执行端",
)
@click.option("--allowed-provider", "allowed_providers", multiple=True, help="允许领取此单的已登记主办，可重复。默认采用手动模式")
@click.option("--requires-work", "prerequisite_work_ids", multiple=True, help="须在领单前完成的同项目 Work，可重复")
@click.option("--approved-model", default="", help="【必填】批准使用的模型")
@click.option(
    "--declared-dirty",
    "declared_dirty_paths",
    multiple=True,
    help="【必填】③本次要改的文件，逐个列出，必须是 --scope 的子集，可重复",
)
@click.option("--submitted-by", default="pm-cli", show_default=True, help="范围卡提交者标识，写入事件链")
@click.option(
    "--dry-run",
    is_flag=True,
    help="只做 plan 落盘前的全部检查并打印会怎样归档，什么都不写（不建草稿、不占 CHG 号、不写变更单）；只用于新需求",
)
@_checklist_option_group(_PLAN_REQUIRED)
@_classification_options
@click.pass_context
def plan_pm(
    ctx: click.Context,
    mission_id: str,
    project_id: str,
    request_id: str,
    objective: str,
    acceptance: tuple[str, ...],
    scope_paths: tuple[str, ...],
    risks: tuple[str, ...],
    non_goals: tuple[str, ...],
    adapter: str | None,
    approved_model: str,
    allowed_providers: tuple[str, ...],
    prerequisite_work_ids: tuple[str, ...],
    declared_dirty_paths: tuple[str, ...],
    submitted_by: str,
    dry_run: bool,
    original_request: str,
    safety_circuit: str,
    checks: tuple[str, ...],
    rollback: str,
    kind: str | None,
    change_action: str | None,
    domain: str,
    impact_scope: tuple[str, ...],
    inbox_id: str,
) -> None:
    """创建/恢复并持久化新需求范围卡，或兼容已有 Mission 调用。

    只给 --request-id（不给 --project-id/--objective/--acceptance）时，为已保存的草稿
    （例如驾驶舱保存的草稿）起草并持久化范围卡。新需求必须分类（--kind 或 --inbox-id）。
    标【必填】的参数缺一个就拒绝并一次列全缺了哪些；带 --mission-id（兼容旧入口）时都不用填。
    """
    if allowed_providers:
        adapter = adapter or "manual"
        approved_model = approved_model or "manual"
    new_values = (
        allowed_providers,
        prerequisite_work_ids,
        project_id,
        request_id,
        objective,
        acceptance,
        scope_paths,
        risks,
        non_goals,
        adapter,
        approved_model,
        declared_dirty_paths,
        kind,
        change_action,
        domain,
        impact_scope,
        inbox_id,
        original_request,
        safety_circuit,
        checks,
        rollback,
    )
    if mission_id:
        if any(new_values):
            raise click.ClickException("--mission-id 不能与新需求参数混用")
        if dry_run:
            raise click.ClickException("--dry-run 只用于新需求，不用于已有 Mission")
        _emit_card(ctx, "plan", mission_id)
        return
    from_draft = bool(request_id) and not any((project_id, objective, acceptance))
    if dry_run and from_draft:
        raise click.ClickException("--dry-run 只用于新需求（要给 --project-id/--objective/--acceptance），不用于按已存草稿提交")
    required = [
        ("--scope", scope_paths),
        ("--risk", risks),
        ("--non-goal", non_goals),
        ("--adapter", adapter),
        ("--approved-model", approved_model),
    ]
    if not from_draft:
        required = [
            ("--project-id", project_id),
            ("--request-id", request_id),
            ("--objective", objective),
            ("--acceptance", acceptance),
            *required,
        ]
    missing = [name for name, value in required if not value]
    if missing:
        raise click.ClickException(
            ("按已保存草稿提交范围卡缺少必填参数: " if from_draft else "新需求 plan 缺少必填参数: ")
            + ", ".join(missing)
        )
    classification, intake_item_id = _resolve_filing(
        ctx,
        project_id=project_id,
        request_id=request_id,
        kind=kind,
        change_action=change_action,
        domain=domain,
        impact_scope=impact_scope,
        inbox_id=inbox_id,
        from_draft=from_draft,
        dry_run=dry_run,
    )
    if dry_run:
        _dry_run_plan(
            ctx,
            project_id=project_id,
            request_id=request_id,
            objective=objective,
            acceptance=acceptance,
            scope_paths=scope_paths,
            risks=risks,
            non_goals=non_goals,
            adapter=adapter,
            approved_model=approved_model,
            allowed_providers=allowed_providers,
            prerequisite_work_ids=prerequisite_work_ids,
            declared_dirty_paths=declared_dirty_paths,
            plan_checklist=_plan_checklist(original_request, safety_circuit, checks, rollback, ctx=ctx),
            classification=classification,
            intake_item_id=intake_item_id,
        )
        return
    card = _submit_scope_card(
        ctx,
        request_id=request_id,
        project_id=project_id,
        objective=objective,
        acceptance=acceptance,
        scope_paths=scope_paths,
        risks=risks,
        non_goals=non_goals,
        adapter=adapter,
        approved_model=approved_model,
        allowed_providers=allowed_providers,
        prerequisite_work_ids=prerequisite_work_ids,
        declared_dirty_paths=declared_dirty_paths,
        plan_checklist=_plan_checklist(original_request, safety_circuit, checks, rollback, ctx=ctx),
        submitted_by=submitted_by,
        from_draft=from_draft,
        classification=classification,
        intake_item_id=intake_item_id,
    )
    click.echo(card.model_dump_json(indent=2))


@pm_group.command(name="drafts")
@click.option("--project-id", required=True, help="项目 PID")
@click.pass_context
def drafts_pm(ctx: click.Context, project_id: str) -> None:
    """列出项目的全部规划草稿（含驾驶舱保存的草稿）及其范围卡阶段。"""
    try:
        if not is_plain_personal_workspace(_control_root_path(ctx)):
            _require_control_root(ctx)
        overview = _facade(ctx).list_planning_drafts(project_id)
    except (PmFacadeError, WorktreePolicyError) as error:
        raise click.ClickException(str(error)) from error
    click.echo(
        json.dumps(
            {
                "schema_version": "pm-planning-drafts.v1",
                "project_id": project_id,
                "drafts": [item.model_dump(mode="json") for item in overview],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


@pm_group.command(name="today")
@click.option("--project-id", "--pid", "project_id", default="", help="只看指定项目 PID（默认查看工作区全部项目）")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 格式输出今日待你拍板与验收汇总")
@click.pass_context
def today_pm(ctx: click.Context, project_id: str, as_json: bool) -> None:
    """老板一屏概览：按优先级汇总待你验收、待你拍板范围、待确认分诊与当前在干任务（只读）。"""
    app_ctx: AppContext = ctx.find_root().obj
    try:
        report = BossTodayService(
            app_ctx.workspace_root,
            control_root=app_ctx.control_root,
        ).report(project_id=project_id)
    except BossTodayError as error:
        raise click.ClickException(str(error)) from error
    if as_json:
        click.echo(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        click.echo(format_boss_today_text(report))


@pm_group.command(name="pending")
@click.option("--project-id", required=True, help="项目 PID")
@click.pass_context
def pending_pm(ctx: click.Context, project_id: str) -> None:
    """列出项目中等待批准的最新范围卡。"""
    try:
        _require_control_root(ctx)
        cards = _facade(ctx).list_pending_planning_scope_cards(project_id)
    except (PmFacadeError, WorktreePolicyError) as error:
        raise click.ClickException(str(error)) from error
    click.echo(
        json.dumps(
            {
                "schema_version": "pm-pending-scope-cards.v1",
                "project_id": project_id,
                "cards": [item.model_dump(mode="json") for item in cards],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


_STATUS_CHOICES = tuple(item.value.lower() for item in IntakeStatus)
_DISPOSITION_CHOICES = tuple(item.value.lower() for item in Disposition)
_CRITERION_CHOICES = tuple(item.value.lower() for item in UrgentCriterion)


@pm_group.group(name="inbox")
def inbox_group() -> None:
    """收件箱：新需求、bug、想法先入箱并附分诊单；入箱不改变当前焦点。"""


def _ensure_continuity_store(ctx: click.Context) -> None:
    """Create the Continuity Store on first use of a writing PM command (D6).

    A fresh clone has no ``.auto-pm/continuity.db`` and ``pm inbox add`` used to refuse with "尚未初始化"
    while offering no command to fix it.  Initialising is idempotent (it only adds what is missing) and,
    like ``pm park`` / ``pm handoff``, runs only after the control-root check.
    """

    app_ctx: AppContext = ctx.find_root().obj
    WorkRegistryService(app_ctx.control_root).initialize(__version__)


def _intake(ctx: click.Context) -> PmIntakeService:
    app_ctx: AppContext = ctx.find_root().obj
    _require_control_root(ctx)
    return PmIntakeService(app_ctx.workspace_root, control_root=app_ctx.control_root)


def _note_actor() -> str:
    """Who the command sees in its environment (D-357); there is no option to state it.

    No agent marker at all is recorded as ``no-agent-marker``, never as "user": an agent that forgot ``AUTO_PM_AGENT``
    looks the same.  A marker that names nobody on the roster is recorded as ``unknown-agent``, not refused.
    """

    caller = caller_agent()
    if not caller:
        return NOTE_ACTOR_NO_MARKER
    return NOTE_ACTOR_UNKNOWN if caller == "?" else caller


def _emit_item(item_json: dict[str, Any], *, created: bool | None = None) -> None:
    payload: dict[str, Any] = {"schema_version": "pm-inbox-item.v1"}
    if created is not None:
        payload["created"] = created
    payload["item"] = item_json
    click.echo(json.dumps(payload, ensure_ascii=False, indent=2))


@inbox_group.command(name="add")
@click.option("--project-id", required=True, help="项目 PID")
@click.option("--request-id", required=True, help="幂等标识；同一标识重放同一内容不会重复入箱")
@click.option("--title", required=True, help="一行标题（至多 120 字）")
@click.option("--kind", required=True, type=click.Choice(_KIND_CHOICES, case_sensitive=False))
@click.option(
    "--change-action",
    type=click.Choice(_ACTION_CHOICES, case_sensitive=False),
    default=None,
    help=f"只用于 --kind change，且这时必填：{'|'.join(_ACTION_CHOICES)}；其他类别不要给",
)
@click.option("--domain", default="", help="技术领域；缺省时按项目技术栈推断")
@click.option("--impact-scope", "impact_scope", multiple=True, help="影响范围，可重复；缺省 MODULE")
@click.option("--original-words", required=True, help="用户原话")
@click.option("--affects", required=True, help="影响了什么（项目、WBS 行、文件、依赖）")
@click.option("--duplicate-check", required=True, help="查重做了什么、结论是什么")
@click.option("--duplicate-of", "duplicate_of", multiple=True, help="与之重复的条目、台账或变更单编号")
@click.option("--evidence", "evidence", multiple=True, help="【必填】可重复。file: 相对所选工程；ledger:/chg:/commit: 核验工程内的记录；cmd: 仅记录命令。")
@click.option(
    "--urgent-criterion",
    type=click.Choice(_CRITERION_CHOICES, case_sensitive=False),
    default=None,
    help="仅 urgent：safety|data_loss|blocks_all|wrong_output",
)
@click.option(
    "--disposition",
    required=True,
    type=click.Choice(_DISPOSITION_CHOICES, case_sensitive=False),
    help="建议处置：interrupt_now|after_current|inbox_wait|reject",
)
@click.option("--rationale", required=True, help="建议的理由")
@click.option("--alternative", "alternatives", multiple=True, help="【必填，至少一个】备选方案，可重复")
@click.option("--cost-risk", required=True, help="成本与风险估计")
@click.option("--ask", "decisions_for_user", multiple=True, help="需要用户决定的点，可重复")
@click.option("--proposed-by", default="pm-cli", show_default=True, help="提出者标识")
@click.option(
    "--from-note",
    "from_note",
    default="",
    help="把这条待整理记录（NOTE-…）转成正式条目：--original-words 必须和记录里的原话逐字相同，一条记录只能转一次",
)
@click.pass_context
def inbox_add(
    ctx: click.Context,
    project_id: str,
    request_id: str,
    title: str,
    kind: str,
    change_action: str | None,
    domain: str,
    impact_scope: tuple[str, ...],
    original_words: str,
    affects: str,
    duplicate_check: str,
    duplicate_of: tuple[str, ...],
    evidence: tuple[str, ...],
    urgent_criterion: str | None,
    disposition: str,
    rationale: str,
    alternatives: tuple[str, ...],
    cost_risk: str,
    decisions_for_user: tuple[str, ...],
    proposed_by: str,
    from_note: str,
) -> None:
    """把一条新事项连同分诊单记入收件箱（状态 PROPOSED，等待用户确认）。"""
    try:
        service = _intake(ctx)
        require_runtime_identity(ctx, project_id)
        service.require_selected_project(project_id)
        missing = [flag for flag, values in (("--evidence", evidence), ("--alternative", alternatives)) if not values]
        if missing:  # said in plain words before anything is created, instead of a raw validation dump
            raise click.ClickException(f"入箱必须带 {'、'.join(missing)}（各至少一个）；--evidence 的写法见 --help")
        if (kind.lower() == IntakeKind.CHANGE.value.lower()) != (change_action is not None):
            raise click.ClickException(
                f"--kind change 必须带 --change-action（{'|'.join(_ACTION_CHOICES)}）"
                if change_action is None
                else f"--change-action 只用于 --kind change；--kind {kind.lower()} 不要给 --change-action"
            )
        _control_root_sync_notice(ctx, project_id=project_id)
        _ensure_continuity_store(ctx)  # first use of a fresh clone (D6); only after the identity check
        classification = service.classify(
            project_id,
            kind=IntakeKind(kind.upper()),
            change_action=_enum_or_none(ChangeAction, change_action),
            domain=domain,
            impact_scope=impact_scope,
        )
        ticket = TriageTicket(
            original_words=original_words,
            affects=affects,
            duplicate_check=duplicate_check,
            duplicate_of=duplicate_of,
            evidence=evidence,
            urgent_criterion=_enum_or_none(UrgentCriterion, urgent_criterion),
            disposition=Disposition(disposition.upper()),
            rationale=rationale,
            alternatives=alternatives,
            cost_risk=cost_risk,
            decisions_for_user=decisions_for_user,
        )
        item, created = service.propose(
            request_id=request_id,
            project_id=project_id,
            title=title,
            classification=classification,
            ticket=ticket,
            proposed_by=proposed_by,
            from_note=from_note,
            triaged_by=_note_actor() if from_note else "",
        )
    except (PmIntakeError, ValueError, WorktreePolicyError) as error:
        raise click.ClickException(_plain_error(error)) from error
    _emit_item(item.model_dump(mode="json"), created=created)


@inbox_group.command(name="note")
@click.option("--project-id", required=True, help="项目 PID")
@click.option("--title", required=True, help="一句话（至多 120 字）")
@click.option("--original-words", required=True, help="原话，照原样记")
@click.option(
    "--kind",
    default=IntakeKind.ITERATION.value.lower(),
    show_default=True,
    type=click.Choice(_KIND_CHOICES, case_sensitive=False),
    help="类别，只是提示；整理成正式条目时重新判",
)
@click.option("--request-id", default="", help="幂等标识；不给就自动生成。同一标识重放同一内容不会重复记")
@click.pass_context
def inbox_note(ctx: click.Context, project_id: str, title: str, original_words: str, kind: str, request_id: str) -> None:
    """记一条待整理记录：只记一句话和原话，不是分诊单；之后由 AI 用 pm inbox add --from-note 整理成正式条目。"""
    try:
        service = _intake(ctx)
        require_runtime_identity(ctx, project_id)
        service.require_selected_project(project_id)
        _control_root_sync_notice(ctx, project_id=project_id)
        note, created = service.note(
            request_id=request_id or f"NOTE-REQ-{uuid.uuid4().hex}",
            project_id=project_id,
            title=title,
            original_words=original_words,
            kind_hint=IntakeKind(kind.upper()),
            recorded_by=_note_actor(),
        )
    except (PmIntakeError, ValueError, WorktreePolicyError) as error:
        raise click.ClickException(_plain_error(error)) from error
    click.echo(
        json.dumps(
            {"schema_version": "pm-inbox-note.v1", "created": created, "note": note.model_dump(mode="json")},
            ensure_ascii=False,
            indent=2,
        )
    )


@inbox_group.command(name="list")
@click.option("--project-id", required=True, help="项目 PID")
@click.option(
    "--status",
    "statuses",
    multiple=True,
    type=click.Choice(_STATUS_CHOICES, case_sensitive=False),
    help="按状态过滤，可重复；缺省列出未处理的（proposed、confirmed）",
)
@click.option("--notes-only", "notes_only", is_flag=True, help="只看待整理记录（items 为空）")
@click.pass_context
def inbox_list(ctx: click.Context, project_id: str, statuses: tuple[str, ...], notes_only: bool) -> None:
    """列出项目的收件箱条目，后面跟着还没整理的待整理记录。"""
    try:
        service = _intake(ctx)
        wanted = tuple(IntakeStatus(item.upper()) for item in statuses)
        items = service.list_items(project_id, wanted) if wanted else service.list_items(project_id)
        if notes_only:
            items = ()
        notes = service.list_notes(project_id, (NoteStatus.RAW,))
    except (PmIntakeError, WorktreePolicyError) as error:
        raise click.ClickException(str(error)) from error
    click.echo(
        json.dumps(
            {
                "schema_version": "pm-inbox.v1",
                "project_id": project_id,
                "items": [item.model_dump(mode="json") for item in items],
                "notes": [note.model_dump(mode="json") for note in notes],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


@inbox_group.command(name="show")
@click.argument("item_id")
@click.pass_context
def inbox_show(ctx: click.Context, item_id: str) -> None:
    """显示一条收件箱条目的完整分诊单与 ticket_hash。"""
    try:
        item = _intake(ctx).get(item_id)
    except (PmIntakeError, WorktreePolicyError) as error:
        raise click.ClickException(str(error)) from error
    _emit_item(item.model_dump(mode="json"))


def _decide_options(function: _F) -> _F:
    options = (
        click.argument("item_id"),
        click.option("--ticket-hash", required=True, help="用户看到并确认的条目内容哈希"),
        click.option("--approver", default="", help="旧单无口令时填写真实人类审批人"),
        click.option(
            "--approval-evidence-ref",
            default="",
            help="旧单无口令时填写原始 user-confirmation 证据引用",
        ),
        click.option("--note", default="", help="一行备注"),
    )
    for option in reversed(options):
        function = option(function)
    return function


@inbox_group.command(name="confirm")
@_decide_options
@click.pass_context
def inbox_confirm(
    ctx: click.Context,
    item_id: str,
    ticket_hash: str,
    approver: str,
    approval_evidence_ref: str,
    note: str,
) -> None:
    """记录用户对该分诊单的确认（须引用 user-confirmation 证据）。"""
    try:
        service = _intake(ctx)
        require_runtime_identity(ctx, service.get(item_id).project_id)
        item = service.confirm(
            item_id,
            ticket_hash=ticket_hash,
            approver=approver,
            approval_evidence_ref=approval_evidence_ref,
            note=note,
            pin=read_approval_pin(ctx.find_root().obj.control_root, summary=f"请核对分诊单 {item_id} 和摘要 {ticket_hash}"),
        )
    except (PmIntakeError, WorktreePolicyError) as error:
        raise click.ClickException(str(error)) from error
    _emit_item(item.model_dump(mode="json"))


@inbox_group.command(name="reject")
@_decide_options
@click.pass_context
def inbox_reject(
    ctx: click.Context,
    item_id: str,
    ticket_hash: str,
    approver: str,
    approval_evidence_ref: str,
    note: str,
) -> None:
    """记录用户对该分诊单的驳回（须引用 user-confirmation 证据）。"""
    try:
        service = _intake(ctx)
        require_runtime_identity(ctx, service.get(item_id).project_id)
        item = service.reject(
            item_id,
            ticket_hash=ticket_hash,
            approver=approver,
            approval_evidence_ref=approval_evidence_ref,
            note=note,
            pin=read_approval_pin(ctx.find_root().obj.control_root, summary=f"请核对分诊单 {item_id} 和摘要 {ticket_hash}"),
        )
    except (PmIntakeError, WorktreePolicyError) as error:
        raise click.ClickException(str(error)) from error
    _emit_item(item.model_dump(mode="json"))


@pm_group.command(name="approve")
@click.option("--mission-id", default="", help="兼容旧入口：已有 Mission 编号")
@click.option(
    "--root-work-id",
    default="",
    help="兼容旧入口；新 Mission 已在创建时绑定内部授权，无需填写。",
)
@click.option("--project-id", default="", help="【带全参数批准时必填】所属项目 PID")
@click.option("--request-id", default="", help="【必填】用户请求幂等标识（只给它和 --plan-hash 时按已保存的范围卡批准）")
@click.option("--objective", default="", help="【带全参数批准时必填】需求目标")
@click.option("--acceptance", multiple=True, help="【带全参数批准时必填】验收条件，可重复")
@click.option("--scope", "scope_paths", multiple=True, help="【带全参数批准时必填】②可改范围：精确文件范围，可重复")
@click.option("--risk", "risks", multiple=True, help="【带全参数批准时必填】⑥明确风险，可重复，不能只写“无”")
@click.option("--non-goal", "non_goals", multiple=True, help="【带全参数批准时必填】非目标（这次不做什么），可重复")
@click.option(
    "--adapter",
    type=click.Choice(tuple(item.value for item in ExecutionAdapterKind)),
    default=None,
    help="【带全参数批准时必填】执行端",
)
@click.option("--approved-model", default="", help="【带全参数批准时必填】批准使用的模型")
@click.option(
    "--declared-dirty",
    "declared_dirty_paths",
    multiple=True,
    help="【带全参数批准时必填】③本次要改的文件，逐个列出，必须是 --scope 的子集，可重复",
)
@click.option("--plan-hash", default="", help="【必填】plan 输出的不可变方案哈希")
@click.option("--approver", default="", help="真实人类审批人（已启用批准口令时由口令决定，可不填）")
@click.option(
    "--approval-evidence-ref",
    default="",
    help="非模型自签的 user-confirmation 证据引用（已启用批准口令时由口令生成，可不填）",
)
@click.option("--owner", default="PM Facade", show_default=True, help="内部 Work owner")
@click.option(
    "--admission-release-ref",
    default="",
    help="项目开着的卡已满 8 张，或新卡和开着的卡要改同一批文件时，用户放行原话的位置",
)
@_checklist_option_group(_APPROVE_REQUIRED)
@_classification_options
@click.pass_context
def approve_pm(
    ctx: click.Context,
    mission_id: str,
    root_work_id: str,
    project_id: str,
    request_id: str,
    objective: str,
    acceptance: tuple[str, ...],
    scope_paths: tuple[str, ...],
    risks: tuple[str, ...],
    non_goals: tuple[str, ...],
    adapter: str | None,
    approved_model: str,
    declared_dirty_paths: tuple[str, ...],
    plan_hash: str,
    approver: str,
    approval_evidence_ref: str,
    owner: str,
    admission_release_ref: str,
    original_request: str,
    safety_circuit: str,
    checks: tuple[str, ...],
    rollback: str,
    kind: str | None,
    change_action: str | None,
    domain: str,
    impact_scope: tuple[str, ...],
    inbox_id: str,
) -> None:
    """批准新需求并内部形成授权链，或兼容已有 Mission 调用。"""
    new_values = (
        project_id,
        request_id,
        objective,
        acceptance,
        scope_paths,
        risks,
        non_goals,
        adapter,
        approved_model,
        declared_dirty_paths,
        original_request,
        safety_circuit,
        checks,
        rollback,
    )
    classified = any((kind, change_action, domain, impact_scope, inbox_id))
    if mission_id:
        if any(new_values) or classified or any((plan_hash, approver, approval_evidence_ref)):
            raise click.ClickException("--mission-id 不能与新需求批准参数混用")
        _emit_card(ctx, "approve", mission_id, root_work_id)
        return
    if root_work_id:
        raise click.ClickException("新需求批准不允许手工传入 --root-work-id")
    # With a committed approver PIN the approver and evidence come from the PIN, so only the hash is required.
    pin_required = approval_pin_enforced(_control_root_path(ctx))
    missing = [
        name
        for name, value in (
            ("--plan-hash", plan_hash),
            ("--approver", approver or pin_required),
            ("--approval-evidence-ref", approval_evidence_ref or pin_required),
        )
        if not value
    ]
    if missing:
        raise click.ClickException("新需求批准缺少必填参数: " + ", ".join(missing))
    by_hash = request_id and not any(
        (
            project_id,
            objective,
            acceptance,
            scope_paths,
            risks,
            non_goals,
            adapter,
            approved_model,
            declared_dirty_paths,
            original_request,
            safety_circuit,
            checks,
            rollback,
        )
    )
    # Refuse a diverged runtime before the user is asked for the PIN.
    if by_hash:
        # The saved card is looked up in the Continuity Store, which a linked worktree must never open.
        try:
            _require_control_root(ctx)
        except WorktreePolicyError as error:
            raise click.ClickException(str(error)) from error
    approving_project = project_of_planning_request(ctx, request_id) if by_hash else project_id
    require_runtime_identity(ctx, approving_project)
    # Before the user types the PIN: a control root out of step with main makes `run start` refuse later (scope = the card's own paths).
    _control_root_sync_notice(ctx, project_id=approving_project, scope_paths=scope_paths)
    if by_hash and pin_required:
        # The user should not type the PIN only to learn the saved card cannot be approved anyway.
        try:
            _facade(ctx).check_pending_planning_scope_card(request_id, expected_plan_hash=plan_hash)
        except PmFacadeError as error:
            raise click.ClickException(str(error)) from error
    approval_pin = read_approval_pin(
        _control_root_path(ctx), summary=f"批准范围卡：请求 {request_id or '(新需求)'}，方案哈希 {plan_hash[:16]}…（确认这就是你看过的那张卡）"
        + (f"；同时放行：{admission_release_ref}" if admission_release_ref else "")
    )
    if by_hash:
        if ctx.get_parameter_source("owner") is ParameterSource.COMMANDLINE:
            raise click.ClickException("按哈希批准已保存范围卡时不支持 --owner")
        if classified:
            raise click.ClickException("按哈希批准已保存范围卡时不支持分类参数；分类在 plan 时已绑定")
        try:
            _require_control_root(ctx)
            short_facade = _facade(ctx)
            result = short_facade.approve_pending_planning_scope_card(
                request_id,
                expected_plan_hash=plan_hash,
                approver=approver,
                approval_evidence_ref=approval_evidence_ref,
                admission_release_ref=admission_release_ref,
                approval_pin=approval_pin,
            )
            approved_card = short_facade.recover_planning_scope_card(result.mission_id)
            approved_work = short_facade.create_planning_work(approved_card)
        except (PmFacadeError, WorktreePolicyError) as error:
            raise click.ClickException(str(error)) from error
        _emit_plan_approval(approved_card, approved_work.state.value)
        return
    try:
        approver, approval_evidence_ref = _facade(ctx).resolve_approval(
            approval_pin=approval_pin,
            approver=approver,
            approval_evidence_ref=approval_evidence_ref,
            purpose="approve-scope",
            subject=plan_hash,
        )
        DecisionService.validate_planning_approval(approver, plan_hash, approval_evidence_ref)
    except (DecisionError, PmFacadeError) as error:
        raise click.ClickException(str(error)) from error
    classification, intake_item_id = _resolve_filing(
        ctx,
        project_id=project_id,
        request_id=request_id,
        kind=kind,
        change_action=change_action,
        domain=domain,
        impact_scope=impact_scope,
        inbox_id=inbox_id,
        from_draft=False,
    )
    checklist = _plan_checklist(original_request, safety_circuit, checks, rollback, ctx=ctx)
    card = _planning_scope_card(
        ctx,
        project_id=project_id,
        request_id=request_id,
        objective=objective,
        acceptance=acceptance,
        scope_paths=scope_paths,
        risks=risks,
        non_goals=non_goals,
        adapter=adapter,
        approved_model=approved_model,
        declared_dirty_paths=declared_dirty_paths,
        plan_checklist=checklist,
        classification=classification,
        intake_item_id=intake_item_id,
        preview_only=True,
    )
    if not hmac.compare_digest(card.plan_hash, plan_hash):
        raise click.ClickException("PlanningScopeCard plan_hash 已过期或内容发生漂移")
    facade = _facade(ctx)
    try:
        facade.approve_planning_scope_card(
            card,
            expected_plan_hash=plan_hash,
            approver=approver,
            approval_evidence_ref=approval_evidence_ref,
            approval_pin=approval_pin,
            admission_release_ref=admission_release_ref,
        )
        admission_release_ref = facade.prove_admission_release(
            card, admission_release_ref, approval_pin=approval_pin
        )
        facade.materialize_planning_mission(
            card, created_by="PM Facade", admission_release_ref=admission_release_ref
        )
        work = facade.create_planning_work(card, owner=owner)
    except PmFacadeError as error:
        raise click.ClickException(str(error)) from error
    _emit_plan_approval(card, work.state.value)


@pm_group.command(name="confirm-start")
@click.option("--mission-id", required=True)
@click.option(
    "--approval-evidence-ref",
    default="",
    help="agent 会话必填：用户原话所在的位置，写成 user-confirmation:<用户消息的时间或编号>；用户本人在自己的终端或看板上点不用填",
)
@click.pass_context
def confirm_start_pm(ctx: click.Context, mission_id: str, approval_evidence_ref: str) -> None:
    """执行用户的唯一开工确认；内部授权编号不会暴露给用户。"""
    # K6 (audit 用户专属命令_拦agent核实_20261115): the user's one start confirmation; an agent session needs the user's words,
    # checked before anything else, so the refusal touches no ledger.
    refuse_agent_approval(f"确认开工（任务 {mission_id}）", approval_evidence_ref)
    _emit_card(ctx, "confirm-start", mission_id, evidence_ref=approval_evidence_ref.strip())


@pm_group.command(name="execute")
@click.option("--request-id", required=True, help="批准范围卡绑定的请求标识")
@click.option(
    "--card-json",
    "card_json",
    required=True,
    help="plan 输出的完整 PlanningScopeCard JSON",
)
@click.option("--plan-hash", required=True, help="批准的不可变范围卡哈希")
@click.option(
    "--lease-token-env",
    required=True,
    metavar="ENV_NAME",
    help="一次性 lease capability 所在环境变量；读取后立即删除",
)
@click.pass_context
def execute_pm(
    ctx: click.Context,
    request_id: str,
    card_json: str,
    plan_hash: str,
    lease_token_env: str,
) -> None:
    """从完整批准卡冷启动并在前台阻塞执行唯一 local Saga。"""

    lease_token = os.environ.pop(lease_token_env, None)
    if lease_token is None:
        raise click.ClickException(f"环境变量不存在: {lease_token_env}")
    try:
        card = PlanningScopeCard.model_validate_json(card_json)
    except ValueError as error:
        raise click.ClickException("--card-json 不是有效的 PlanningScopeCard") from error
    if request_id != card.request_id:
        raise click.ClickException("--request-id 与 PlanningScopeCard 不一致")
    require_runtime_identity(ctx, card.subject_project_id)
    try:
        result = _facade(ctx).execute_planning_foreground(
            card,
            expected_plan_hash=plan_hash,
            lease_token=lease_token,
            lease_token_environment=lease_token_env,
        )
    except PmFacadeError as error:
        raise click.ClickException(str(error)) from error
    click.echo(
        json.dumps(
            {
                "schema_version": "pm-foreground-execution.v1",
                "request_id": request_id,
                "plan_hash": plan_hash,
                "status": result.status,
                "run_state": result.status,
                "receipt": result.model_dump(mode="json"),
            },
            ensure_ascii=False,
            indent=2,
        )
    )


@pm_group.command(name="accept")
@click.option("--mission-id", required=True)
@click.option(
    "--approval-evidence-ref",
    default="",
    help="agent 会话必填：用户原话所在的位置，写成 user-confirmation:<用户消息的时间或编号>；用户本人在自己的终端或看板“确认验收”不用填",
)
@click.pass_context
def accept_pm(ctx: click.Context, mission_id: str, approval_evidence_ref: str) -> None:
    """记录最终用户验收；已启用批准口令时须用户本人在终端输入口令。关闭动作仍受治理门禁约束。"""
    # K6: the final acceptance is the user's; before anything else (and before the PIN prompt) an agent session needs the
    # user's words.  The board's “确认验收” button runs this from a board without agent markers, so it passes unchanged.
    refuse_agent_approval(f"记最终验收（任务 {mission_id}）", approval_evidence_ref)
    try:
        _require_control_root(ctx)
        require_runtime_identity(ctx, project_of_mission(ctx, mission_id))
    except WorktreePolicyError as error:
        raise click.ClickException(str(error)) from error
    approval_pin = read_approval_pin(_control_root_path(ctx), summary=f"最终验收：任务 {mission_id}（确认你已经看过结果）")
    try:
        card = _facade(ctx).accept(
            mission_id, approval_pin=approval_pin, approval_evidence_ref=approval_evidence_ref.strip()
        )
    except (PmFacadeError, WorktreePolicyError) as error:
        raise click.ClickException(str(error)) from error
    click.echo(card.model_dump_json(indent=2))


@pm_group.command(name="workflow")
@click.pass_context
def workflow_compat(ctx: click.Context) -> None:
    """保留历史名称的可发现性，不加载已隔离的旧技能。"""
    click.echo(_facade(ctx).compatibility_notice())


@click.group(name="context")
def context_group() -> None:
    """Platform-neutral, read-only invocation context commands."""


@pm_group.command(name="resume")
@click.argument("project_id", required=False, default="")
@click.option("--control-pid", default="", help="可选的治理控制面项目编号")
@click.option("--work-id", default="", help="显式选择 Work；多活时必须提供")
@click.option("--run-id", default="", help="显式选择 Run；多活时必须提供")
@click.option("--legacy-v1", is_flag=True, help="只读调用旧 pm-resume.v1 兼容路径")
@click.option(
    "--path",
    "start_path",
    type=CallerPath(exists=True, file_okay=False, path_type=str),
    default=None,
    help="自动识别项目时的调用目录（默认：当前目录）",
)
@click.option("--json", "as_json", is_flag=True, help="以 JSON 输出 continuity-resume.v2")
@click.pass_context
def resume_pm(
    ctx: click.Context,
    project_id: str,
    control_pid: str,
    work_id: str,
    run_id: str,
    legacy_v1: bool,
    start_path: str | None,
    as_json: bool,
) -> None:
    """编译新会话必须先消费的权威连续性上下文。"""
    app_ctx: AppContext = ctx.find_root().obj
    if legacy_v1:
        if not project_id:
            try:
                project_id = (
                    WorkspaceContextService(app_ctx.workspace_root)
                    .resolve(start_path=start_path or caller_cwd_default())
                    .subject.project_id
                )
            except WorkspaceContextError as error:
                raise click.ClickException(str(error)) from error
        service = PmResumeService(app_ctx.workspace_root)
        try:
            legacy = service.collect(project_id, control_pid)
        except PmResumeError as error:
            raise click.ClickException(str(error)) from error
        if as_json:
            click.echo(legacy.model_dump_json(indent=2))
            return
        click.echo(f"evidence_id: {legacy.evidence_id}")
        click.echo(f"控制面: {legacy.control_project_id} | Git: {legacy.git_head[:12]}")
        click.echo(f"下一合法动作: {legacy.next_legal_action}")
        return
    if control_pid:
        raise click.ClickException("--control-pid 仅适用于 --legacy-v1；v2 控制面来自 Registry")
    try:
        payload = PmFacadeService(
            app_ctx.control_root,
            execution_root=app_ctx.workspace_root,
        ).resume(
            project_id=project_id,
            invocation_path=start_path,
            work_id=work_id,
            run_id=run_id,
        )
    except PmFacadeError as error:
        raise click.ClickException(str(error)) from error
    _control_root_sync_notice(ctx, project_id=project_id)
    _emit_query(payload, as_json)


def _agent_handoffs(resume: ContinuityResume) -> dict[str, dict[str, Any]]:
    """Fill the saved part of a scope submission; leave every judgement to the agent."""
    if resume.conflicts:
        return {}
    context = resume.context
    command = installed_cli_argv(context.execution_root or context.workspace_root, context.control_root or context.workspace_root)
    handoffs = {}
    for item in resume.planning_workflow:
        if item.next_action != "PREPARE_SCOPE":
            continue
        missing_domain = not item.filing_bound and not PmIntakeService.domain_for_stack(
            context.subject.stack, business_type=context.subject.business_type
        )
        missing_kind = not (item.filing_bound or item.saved_kind)
        required = []
        conditional = []
        for param in plan_pm.params:
            if not isinstance(param, click.Option):
                continue
            flag = param.opts[0]
            if flag in {"--request-id", "--original-request"}:
                continue
            when = ""
            if flag == "--change-action" and missing_kind:
                when = "--kind change"
            elif not (
                _PLAN_REQUIRED in (param.help or "")
                or (flag == "--domain" and missing_domain)
                or (flag == "--kind" and missing_kind)
            ):
                continue
            choices = list(param.type.choices) if isinstance(param.type, click.Choice) else []
            if flag == "--domain":
                choices = list(DOMAINS)
            elif flag == "--safety-circuit":
                choices = sorted(SAFETY_CIRCUIT_CHOICES)
            description = {"flag": flag, "help": param.help or "", "repeatable": param.multiple, "choices": choices}
            if when:
                conditional.append({**description, "when": when})
            else:
                required.append(description)
        handoffs[item.request_id] = {
            "actor": item.actor, "next_action": item.next_action,
            "argv_prefix": [*command, *item.command_help, "--request-id", item.request_id, "--original-request", item.objective],
            "required_inputs": required, "conditional_inputs": conditional,
            "acceptance_criteria": list(item.acceptance_criteria),
            "after_submission": "回到驾驶舱，由本人审阅范围卡。",
        }
    return handoffs


def _emit_query(payload: ContinuityResume, as_json: bool) -> None:
    """Check the answer once more at this consumer (a replaced facade must not slip through), then print it; nothing is printed when the check fails."""
    try:
        checked = validate_query_resume(payload, require_query=True)
    except ValueError as error:
        raise click.ClickException(str(error)) from error
    if as_json:
        result = checked.model_dump(mode="json")
        result["agent_handoffs"] = _agent_handoffs(checked)
        click.echo(json.dumps(result, ensure_ascii=False, indent=2))
        return
    _echo_resume_text(checked)


def _echo_resume_text(payload: ContinuityResume) -> None:
    """Shared text rendering of the versioned query for ``pm resume`` and ``pm orient``."""
    click.echo(f"evidence_id: {payload.evidence_id}")
    click.echo(
        f"subject: {payload.context.subject_project_id} | "
        f"control: {payload.context.control_project_id or '-'} | "
        f"release: {payload.context.release_id or '-'}"
    )
    click.echo(f"work: {payload.work.work_id if payload.work else '-'}")
    click.echo(f"run: {payload.run.run_id if payload.run else '-'}")
    for other in payload.mission_candidates:
        click.echo(f"其他开着的卡: {other.mission_id} [{other.state.value}] {other.title}")
    click.echo(f"下一合法动作: {payload.next_legal_action or '-'}")
    if payload.start_claim_review:
        review = payload.start_claim_review
        click.echo(f"启动待核对: {review.run_id} | {review.reason}")
    if payload.human_proof and payload.human_proof.reason:
        click.echo(f"人工确认: {payload.human_proof.reason}")
    for item in payload.planning_workflow:
        click.echo(
            f"规划: {item.request_id} [{item.actor}: {item.next_action}] "
            f"修订 {item.revision} | {item.plan_hash or '-'}"
        )
        if item.command_help:
            click.echo("同一定位查询加 --json 可取得已填任务号的命令参数和待编制项。")
    for conflict in payload.conflicts:
        click.echo(f"冲突: {conflict}")
    for hint in payload.exit_hints:
        click.echo(f"出口: {hint}")
    for warning in payload.hold_warnings:
        click.echo(f"🔴 {warning}")
    for residue in payload.residue:
        click.echo(
            f"⚠ 陈年残留（不算冲突，但没人收口）: {residue.work_id} [{residue.work_state}]，"
            f"最后一个 Run {residue.last_run_id} [{residue.last_run_state}] 在 {residue.last_run_ended_at} 结束，"
            "之后没有动静；由用户决定取消（D-109）"
        )
    if payload.run is not None and payload.run.state.value == "RUNNING":
        # TD-SW008-074: after a controller restart the ledger still says RUNNING even when the executor process is gone.
        click.echo(
            f"提示: 账上 {payload.run.run_id} 在运行。如果刚重启过主控，想确认执行进程还在不在，"
            f"敲 python main.py pm recover --run-id {payload.run.run_id}（只读，不改账、不结束任何进程）"
        )
    if not payload.intake.is_empty:
        click.echo(
            f"收件箱: 待确认 {payload.intake.awaiting_confirmation} 条 | "
            f"已确认待排 {payload.intake.confirmed_waiting} 条"
        )
        for brief in payload.intake.queue:
            click.echo(
                f"  {brief.item_id} [{brief.kind.value}] {brief.title}"
                f"（{brief.status.value}，建议 {brief.disposition.value}）"
            )
        click.echo("建议顺序和每条的下一步: python main.py pm triage <项目编号>（只读）")
    if not payload.notes.is_empty:
        click.echo(
            f"待整理记录: {payload.notes.waiting} 条，最早一条 {payload.notes.oldest_note_id}"
            f"（{note_actor_label(payload.notes.oldest_recorded_by)} 记于 {payload.notes.oldest_created_at}）；"
            "整理办法：查重、取证后用 pm inbox add … --from-note <NOTE-ID> 转成正式条目"
        )
    for path in payload.read_set:
        click.echo(f"证据: {path}")
    query = payload.query
    if query is not None:
        click.echo(f"查询合同: {query.schema_version} | 能力合同: {query.capabilities.contract_version} | query: {query.evidence_id}")
        click.echo(
            f"挂起: {'支持' if query.capabilities.parking_supported else '不支持'} | "
            f"插队: {'支持' if query.capabilities.preemption_supported else '不支持'}"
            + ("（挂起/拿回用 pm park / pm unpark / pm switch，只听用户的）" if query.capabilities.parking_supported else "")
        )
        if query.requested_action is not None:
            asked = query.requested_action
            click.echo(f"所问动作 {asked.action.value}: {asked.status}（{asked.reason}）")


@pm_group.command(name="orient")
@click.argument("project_id", required=False, default="")
@click.option("--work-id", default="", help="显式选择 Work；多活时必须提供")
@click.option("--run-id", default="", help="显式选择 Run；多活时必须提供")
@click.option(
    "--requested-action",
    type=click.Choice([action.value for action in QueriedAction]),
    default=None,
    help="询问某个动作的能力：PARK、RESUME_PARKED 回答 SUPPORTED（用 pm park / pm unpark / pm switch，只听用户的），PREEMPT 回答 UNSUPPORTED；查询不是执行授权",
)
@click.option(
    "--path",
    "start_path",
    type=CallerPath(exists=True, file_okay=False, path_type=str),
    default=None,
    help="自动识别项目时的调用目录（默认：当前目录）",
)
@click.option("--json", "as_json", is_flag=True, help="以 JSON 输出带 query 块的 continuity-resume.v2")
@click.pass_context
def orient_pm(
    ctx: click.Context,
    project_id: str,
    work_id: str,
    run_id: str,
    requested_action: str | None,
    start_path: str | None,
    as_json: bool,
) -> None:
    """只读定位：与 resume 共用同一份版本化查询，并可询问某个动作的能力。"""
    app_ctx: AppContext = ctx.find_root().obj
    try:
        payload = PmFacadeService(
            app_ctx.control_root,
            execution_root=app_ctx.workspace_root,
        ).orient(
            project_id=project_id,
            invocation_path=start_path,
            work_id=work_id,
            run_id=run_id,
            requested_action=requested_action or "",
        )
    except PmFacadeError as error:
        raise click.ClickException(str(error)) from error
    _control_root_sync_notice(ctx, project_id=project_id)
    _emit_query(payload, as_json)
    _no_ledger_line(ctx, as_json)
    _memory_gate_line(ctx, as_json)
    for presence_line in orient_lines(app_ctx.control_root):  # D-195: read-only; JSON mode keeps stdout pure
        click.echo(presence_line, err=as_json)
    _state_backup_line(ctx, as_json)


@pm_group.command(name="control-root-status")
@click.argument("project_id", required=False, default="")
@click.option("--json", "as_json", is_flag=True, help="以 JSON 输出（stdout 只有 JSON）")
@click.pass_context
def control_root_status(ctx: click.Context, project_id: str, as_json: bool) -> None:
    """只读：控制根在哪个分支、有哪些未提交文件及属主、与 origin/main 差多少（D-44、D-13）。

    不 fetch、不写任何东西；给别的线程和脚本读的机器信号：`on_main` 为 false 说明控制根被切到了别的分支。
    """
    root = _control_root_path(ctx)
    service = ControlRootSyncService(root, owner_of=_live_run_owners(root, project_id))
    scope = service.project_scope(project_id)
    report = service.check(scope)
    if as_json:
        # D-39: other parties' active claims (from the last fetch, no network) ride along so other threads and scripts see them too.
        payload = {**report.as_json(), "claims": _claims_notice(root, scope, echo=False)}
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    lines = report.lines()
    if not lines:
        click.echo("控制根与 origin/main 一致，在 main 上，没有未提交文件。")
    for line in lines:
        click.echo(line)
    _claims_notice(root, scope)


def _memory_gate_line(ctx: click.Context, as_json: bool) -> None:
    """One read-only line about the memory gate (Windows only): running or not, and whether the installed version is the pinned one.

    stdout in text mode, stderr next to the other hints in JSON mode (stdout stays pure JSON).  It never installs anything and never fails the command.
    """

    try:
        app_ctx: AppContext = ctx.find_root().obj
        status = memory_gate_status.read_gate_status(workspace_root=Path(app_ctx.workspace_root))
    except Exception as error:  # a hint must never stop the command it decorates
        click.echo(f"⚠️ [总闸] 状态未核验（{type(error).__name__}）。{memory_gate_status.GATE_REVIEW_HINT}", err=True)
        return
    if status is not None:
        click.echo(status.line(), err=as_json)


def _no_ledger_line(ctx: click.Context, as_json: bool) -> None:
    """One read-only line when this clone has no ledger file (a cloud session or a computer that is not the ledger host).

    Without it the answer above reads "work: -, run: -" as if nothing was open, when really nothing could be looked up.  Same placement rule
    as the other hint lines (stdout in text mode, stderr in JSON mode); it only checks that the file exists and never fails the command.
    """

    try:
        app_ctx: AppContext = ctx.find_root().obj
        missing = not ContinuityStore(app_ctx.control_root).ledger_exists()
        if missing and personal_state_root(app_ctx.control_root) is not None:
            click.echo("此工程还没有本人的本地任务。可以保存第一份草稿。", err=as_json)
            return
    except Exception as error:  # a hint must never stop the command it decorates
        click.echo(f"⚠️ [无账本] 未能检查账本文件：{type(error).__name__}", err=True)
        return
    if missing:
        click.echo(
            "⚠️ [无账本] 这个克隆没有 .auto-pm/continuity.db（云端会话或不是账本主机）：上面的 work/run 只是没查到，不代表没有；"
            f"账本只在账本主机写，这里不要执行 continuity、pm 写命令。{_CLAIM_LIST_HINT}",
            err=as_json,
        )


def _state_backup_line(ctx: click.Context, as_json: bool) -> None:
    """One read-only line about the ledger's off-site backup: when it was last pushed from this computer (a local marker file, no network).

    Same placement rule as the memory gate line (stdout in text mode, stderr in JSON mode); it never pushes anything and never fails the command.
    """

    try:
        app_ctx: AppContext = ctx.find_root().obj
        status = read_state_backup_status(Path(app_ctx.control_root))
    except Exception as error:  # a hint must never stop the command it decorates
        click.echo(f"⚠️ [账本异地备份] 未能读取备份记录：{type(error).__name__}", err=True)
        return
    if status.state != "local_only":
        click.echo(status.line(), err=as_json)


def _emit_context(ctx: click.Context, project_id: str, start_path: str | None) -> None:
    app_ctx: AppContext = ctx.find_root().obj
    try:
        payload = WorkspaceContextService(
            app_ctx.control_root,
            execution_root=app_ctx.workspace_root,
        ).resolve(
            project_id=project_id,
            start_path=start_path,
        )
    except WorkspaceContextError as error:
        raise click.ClickException(str(error)) from error
    click.echo(payload.model_dump_json(indent=2))


@context_group.command(name="resolve")
@click.option("--project-id", default="", help="显式项目编号（优先于目录发现）")
@click.option(
    "--path",
    "start_path",
    type=CallerPath(exists=True, file_okay=False, path_type=str),
    default=caller_cwd_default,
    help="待解析的目录（默认：你敲命令的目录）",
)
@click.pass_context
def resolve_context(ctx: click.Context, project_id: str, start_path: str | None) -> None:
    """输出当前调用的只读项目上下文卡，不写入全局活动项目。"""
    _emit_context(ctx, project_id, start_path)


@pm_group.command(name="context")
@click.option("--project-id", default="", help="显式项目编号（优先于目录发现）")
@click.option(
    "--path",
    "start_path",
    type=CallerPath(exists=True, file_okay=False, path_type=str),
    default=caller_cwd_default,
    help="待解析的目录（默认：你敲命令的目录）",
)
@click.pass_context
def resolve_context_compat(ctx: click.Context, project_id: str, start_path: str | None) -> None:
    """兼容入口；请迁移到 `context resolve`。"""
    _emit_context(ctx, project_id, start_path)


# Agent swap commands (M3-HANDOFF card): kept in their own module, registered here so they appear under `pm`.
from auto_pm.ui.cli.approval_pin import approver_pin_group  # noqa: E402
from auto_pm.ui.cli.pm_handoff import handoff_pm, sign_risk_pm, takeover_pm  # noqa: E402

pm_group.add_command(approver_pin_group)

pm_group.add_command(handoff_pm)
pm_group.add_command(takeover_pm)
pm_group.add_command(sign_risk_pm)

# IDE-agent closing commands (gap 8): quality verification and one-step closure without a temporary script.
from auto_pm.ui.cli.pm_closure import acceptance_scan_pm, close_pm, verify_pm  # noqa: E402

pm_group.add_command(verify_pm)
pm_group.add_command(close_pm)
pm_group.add_command(acceptance_scan_pm)

# Park / unpark / switch commands (TD-071): the user's words, the PIN once it is committed.
from auto_pm.ui.cli.pm_switch import missions_pm, park_pm, switch_pm, unpark_pm  # noqa: E402

pm_group.add_command(missions_pm)
pm_group.add_command(park_pm)
pm_group.add_command(unpark_pm)
pm_group.add_command(switch_pm)

# Read-only restart reconciliation of a started Run's executor process (TD-SW008-074 step 1).
from auto_pm.ui.cli.pm_recover import recover_pm, recover_status_pm  # noqa: E402

pm_group.add_command(recover_status_pm)
pm_group.add_command(recover_pm)

# Read-only triage desk: open cards and inbox items in suggested order (TD-SW008-066, full version).
from auto_pm.ui.cli.pm_triage import triage_pm  # noqa: E402

pm_group.add_command(triage_pm)

# Formal close of an old leftover Work (D-109 layer 2): dry run by default, --apply on the user's word.
from auto_pm.ui.cli.pm_retire import retire_pm  # noqa: E402

pm_group.add_command(retire_pm)
