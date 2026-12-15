"""Provider-neutral front desk for owner-approved, manually claimed engineering work."""

from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from auto_pm.application.core.claim_service import ClaimService, claim_overlap
from auto_pm.application.core.desk_access import (
    DeskAccessError,
    DeskCredentialStore,
    order_run_id,
    validate_work_order,
)
from auto_pm.application.core.execution_adapter_service import ExecutionDispatchService
from auto_pm.application.core.lease_handover_service import LeaseHandoverService
from auto_pm.application.core.pm_facade_service import PmFacadeService
from auto_pm.application.core.role_pack_service import RolePackService
from auto_pm.application.core.workspace_context_service import (
    WorkspaceContextError,
    WorkspaceContextService,
)
from auto_pm.application.core.worktree_policy_service import WorktreePolicyService
from auto_pm.contracts.continuity import DEFAULT_LEASE_SECONDS, WorkState
from auto_pm.contracts.execution_adapter import execution_role_for_stack
from auto_pm.contracts.mission import MissionState
from auto_pm.domain.spec.core.vault import read_agent_spec_documents
from auto_pm.infrastructure import lease_wallet
from auto_pm.infrastructure.control_root_guard import governed_worktree_snapshot
from auto_pm.infrastructure.desk_store import DeskStore
from auto_pm.infrastructure.studio_guard import studio_write


class AgentDeskService:
    def __init__(self, workspace: str | Path):
        self.root = Path(workspace).resolve()
        self.store = DeskStore(self.root)

    def act(self, action: str, *, project_id: str, request_id: str) -> dict[str, Any]:
        if action not in {"orient", "claim", "submit"}:
            raise DeskAccessError("未知的工作台操作")
        if action == "orient":
            return self._order(action, project_id, request_id)
        WorktreePolicyService(self.root).require_control_root()
        with studio_write(self.root, "agent-desk-" + action, DeskAccessError):
            return self._order(action, project_id, request_id)

    def _order(self, action: str, project_id: str, request_id: str) -> dict[str, Any]:
        actor, secret = DeskCredentialStore(self.root).session()
        card, mission, work = self.store.approved_order(project_id, request_id)
        grant = card.execution_grant
        if not grant.allowed_providers or mission.authority.routing.allowed_providers != grant.allowed_providers:
            raise DeskAccessError("此单保留原批准的模型与执行方式，不能按手动工单领取")
        if (mission.authority.routing.prerequisite_work_ids != grant.prerequisite_work_ids
                or mission.authority.scope_paths != card.scope_paths
                or mission.authority.routing.declared_dirty_paths != grant.declared_dirty_paths):
            raise DeskAccessError("工单范围、申报清单或前置 Work 与批准版本不符")
        active = mission.state == MissionState.ACTIVE
        terminal_review = mission.state == MissionState.ACCEPTANCE_PENDING
        run_id = order_run_id(mission.mission_id)
        owner = "manual:" + actor
        operation = "desk:" + mission.mission_id
        runs = self.store.list_runs(work.work_id, include_terminal=True)
        run = runs[0] if runs else None
        if run and (run.run_id != run_id or run.executor_id != owner):
            raise DeskAccessError("该工单已由另一主办或另一运行持有")
        facade = PmFacadeService(self.root, store=self.store)
        station = run if active or mission.state == MissionState.PARKED else None
        checked_card, issue = facade.handoff_evidence(mission, station)
        if issue or checked_card != card:
            raise DeskAccessError(issue or "原审批与当前工单不符")
        validate_work_order(self.store, mission, work, actor, check_dependencies=action != "orient" and not terminal_review)
        docs = read_agent_spec_documents(self.root, card.spec_sources, expected_sha256=card.spec_content_sha256)
        response: dict[str, Any] = {
            "schema_version": "agent-desk.v1", "project_id": project_id, "request_id": request_id,
            "plan_hash": card.plan_hash, "mission_id": mission.mission_id, "work_id": work.work_id,
            "mission_state": mission.state.value, "provider": actor, "objective": mission.objective,
            "scope_paths": card.scope_paths, "declared_dirty_paths": grant.declared_dirty_paths,
            "prerequisite_work_ids": grant.prerequisite_work_ids, "specifications": docs,
            "acceptance_criteria": card.acceptance_criteria,
        }
        if action == "orient":
            response["role"] = self._resolve_role_guidance(project_id, operation)
        if run:
            response.update(run_id=run.run_id, run_state=run.state.value)
        final_actions = {
            MissionState.ACCEPTED: "AWAIT_DELIVERY",
            MissionState.CLOSED: "COMPLETE",
            MissionState.CANCELLED: "CANCELLED",
        }
        if mission.state in final_actions and action == "orient":
            return response | {"next_action": final_actions[mission.state]}
        if action == "orient":
            pending = []
            for dep_id in grant.prerequisite_work_ids:
                dep = self.store.get_work(dep_id)
                if dep.subject_project_id != project_id:
                    raise DeskAccessError("前置 Work 不属于本工程")
                if dep.state.value != "CLOSED":
                    pending.append({"work_id": dep_id, "state": dep.state.value})
            if pending:
                return response | {"next_action": "WAIT_FOR_DEPENDENCIES", "pending_dependencies": pending}
        if terminal_review:
            if action == "claim":
                raise DeskAccessError("工单已交品控，等待本人验收")
            checkpoint = self.store.latest_checkpoint(run.run_id) if run else None
            if checkpoint is None:
                raise DeskAccessError("待签收的工单缺少对应的验证断点")
            return response | {"next_action": "AWAIT_HUMAN_ACCEPTANCE", "checkpoint_id": checkpoint.checkpoint_id}
        if action == "orient":
            if not active:
                return response | {"next_action": "AWAIT_OWNER_FOCUS" if not run else "AWAIT_OWNER_RESUME"}
            if not run:
                return response | {"next_action": "CLAIM"}
        if not active:
            raise DeskAccessError("工单当前不可办理")
        if action == "claim" and not run:
            for other in ClaimService(self.root).all_claims(fetch=False):
                if (not other.free and other.owner != actor and claim_overlap(other.paths, work.scope_paths)):
                    raise DeskAccessError(f"获准范围与其他占位冲突：{other.card}")
            self._claim(mission, work, actor, secret, run_id, operation)
            run = self.store.get_run(run_id)
            _, issue = facade.handoff_evidence(mission, run)
            if issue:
                raise DeskAccessError(issue)
        if run is None:
            raise DeskAccessError("请先领取工单")
        lease = self.store.get_lease(run_id)
        if lease.owner_id != owner or datetime.fromisoformat(lease.expires_at) <= datetime.now(UTC):
            if action == "orient":
                return response | {"next_action": "REVIEW_EXPIRED_LEASE"}
            raise DeskAccessError("租约已到期或已由其他主办持有，请使用原 Run 的恢复流程")
        handover = LeaseHandoverService(self.root)
        record = lease_wallet.find(self.root, run_id)
        token = str(record["lease_token"]) if record and record["owner_id"] == owner else self._initial_token(secret, run_id)
        if not hmac.compare_digest(token, lease.lease_token):
            raise DeskAccessError("本机主办凭据与当前租约不符，请核验原工位")
        if action == "claim" and not record:
            handover.remember(run_id, owner, token)
        if run.state.value == "READY" and action == "claim":
            run = self.store.receive_manual_action(mission, run, owner=owner, token=token, submit=False)
        if run.state.value not in {"READY", "RUNNING", "VERIFYING"}:
            raise DeskAccessError("原 Run 当前不可继续，请先核验其状态")
        response.update(run_id=run_id, run_state=run.state.value, workstation=run.worktree_path,
                        next_action="CLAIM" if run.state.value == "READY" else "SUBMIT")
        if action != "submit":
            return response
        _path, head, dirty = governed_worktree_snapshot(self.root, run.worktree_path, allow_external_linked=True)
        if head != run.git_head or set(dirty) != set(run.declared_dirty_paths):
            raise DeskAccessError("工位基线或实际修改文件与批准的申报清单不一致")
        self.store.receive_manual_action(mission, run, owner=owner, token=token, submit=True)
        outcome, reason = PmFacadeService(self.root).verify_for_acceptance_with_reason(mission.mission_id, lease_token=token)
        if not outcome.verified:
            raise DeskAccessError("独立品控拒绝交件：" + reason)
        return response | {"run_state": "VERIFYING", "mission_state": outcome.mission_state.value,
                           "next_action": "AWAIT_HUMAN_ACCEPTANCE", "checkpoint_id": outcome.checkpoint_id}

    def _resolve_role_guidance(self, project_id: str, operation: str) -> dict[str, Any]:
        """Deterministically resolve read-only role guidance from confirmed intent or registered project stack.

        Role guidance is strictly advisory (``advisory_only=True``): it never overrides ledger
        authorization, scope_paths, declared_dirty_paths, approval, acceptance, or owner identity,
        and never guesses or silently switches roles when the stack or pack is missing.
        """
        role_id = ""
        existing = self.store.get_execution_intent(operation)
        if existing is not None:
            role_id = existing.receipt.role.value
        else:
            try:
                context = WorkspaceContextService(str(self.root)).resolve(
                    project_id=project_id, start_path=self.root
                )
                stack = context.subject.stack
                if not isinstance(stack, str) or not stack.strip():
                    raise ValueError("项目技术栈缺失或无效")
                role_id = execution_role_for_stack(stack, business_type=context.subject.business_type).value
            except (WorkspaceContextError, ValueError) as error:
                return {
                    "status": "unresolved",
                    "role_id": "",
                    "title": "",
                    "kind": "",
                    "source": "none",
                    "skill_path": "",
                    "manifest_path": "",
                    "shared_refs": [],
                    "allowed_commands": [],
                    "gates": [],
                    "receipt_fields": [],
                    "advisory_only": True,
                    "reason": f"无法按已登记工程技术栈确定岗位（{error}）；未猜测或静默换岗。",
                }
        return RolePackService(workspace_root=self.root, allow_bundled=True).describe_role(role_id)

    @staticmethod
    def _initial_token(secret: str, run_id: str) -> str:
        # A crash before the wallet was saved can replay the same private capability.
        return hmac.new(secret.encode("ascii"), ("desk-run:" + run_id).encode("ascii"), hashlib.sha256).hexdigest()

    def _claim(
        self,
        mission: Any,
        work: Any,
        actor: str,
        secret: str,
        run_id: str,
        operation: str,
    ) -> None:
        if not work.scope_paths:
            raise DeskAccessError("缺少工作范围")
        if work.state not in {WorkState.READY, WorkState.IN_PROGRESS}:
            raise DeskAccessError("root Work 不在可执行状态")
        existing = self.store.get_execution_intent(operation)
        if existing and (existing.receipt.owner_id != "manual:" + actor or existing.receipt.run_id != run_id):
            raise DeskAccessError("原工单已被另一主办领取")
        execution_root: Path | None = None
        if existing:
            candidate = Path(existing.receipt.worktree_path)
            if not candidate.is_dir():
                # If interrupted between reserving the intent and allocating its worktree,
                # reconstruct only the originally selected path/branch/HEAD.
                policy = WorktreePolicyService(self.root)
                plan = policy.select(run_id=run_id, allow_branch_creation=True, force_isolation=True)
                if (plan.worktree_path != candidate or plan.branch_name != existing.receipt.branch_name
                        or plan.git_head != existing.receipt.git_head):
                    raise DeskAccessError("原工位基线已变化，需负责人核验")
                policy.materialize(plan)
            execution_root = candidate
        dispatch = (
            ExecutionDispatchService(self.root, execution_root=execution_root)
            if execution_root is not None
            else ExecutionDispatchService(self.root)
        )
        dispatch.prepare(mission=mission, work_id=work.work_id, run_id=run_id, adapter="manual", executor_id=actor,
                         lease_token=self._initial_token(secret, run_id), lease_seconds=DEFAULT_LEASE_SECONDS,
                         idempotency_key=operation, operation_id=operation, force_isolation=True,
                         reconcile_incomplete=bool(existing))
