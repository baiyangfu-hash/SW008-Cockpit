"""Run, checkpoint, lease, and handoff orchestration for continuity v2."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath

from auto_pm.application.core.candidate_merge_back_service import (
    CandidateMergeBackError,
    CandidateMergeBackService,
)
from auto_pm.application.core.docs_checkpoint import DocsQualityReceipt
from auto_pm.application.core.evidence_collection_service import (
    EvidenceCollection,
    EvidenceCollectionError,
    EvidenceCollectionService,
    PlcQualityReceipt,
    PythonQualityReceipt,
    quality_failure_summary,
    write_quality_failure_report,
)
from auto_pm.contracts.continuity import (
    CheckpointItem,
    HandoffV2,
    LeaseHoldReceipt,
    LeaseItem,
    LeaseRenewalReceipt,
    RunItem,
    RunState,
    WorkItem,
    WorkState,
)
from auto_pm.contracts.decision_package import (
    DecisionPackageDTO,
    RuntimeDecisionAction,
    RuntimeDecisionCapability,
    RuntimeDecisionOutcome,
    is_canonical_decision_id,
    is_canonical_runtime_change_id,
)
from auto_pm.contracts.execution_adapter import (
    ExecutionDispatchReceipt,
    ExecutionFailure,
    ExecutionStartEvidence,
)
from auto_pm.domain.change.decision_service import DecisionError, DecisionService
from auto_pm.infrastructure.continuity_store import (
    ContinuityStore,
    ContinuityStoreError,
    LegacyTerminalLeaseEvidence,
    RunNotFoundError,
)
from auto_pm.infrastructure.control_root_guard import (
    ControlRootGuardError,
    authority_path_parts,
    authority_paths_covered,
    governed_worktree_snapshot,
)
from auto_pm.infrastructure.personal_planning import planning_record_path


class ContinuityExecutionError(RuntimeError):
    """Raised when execution continuity would become ambiguous or unsafe."""


class StartedRunLookupError(ContinuityExecutionError):
    """A started-run lookup found nothing it may trust; ``kind`` says why so callers never match on the message text.

    ``NO_SUCH_OPERATION`` / ``NO_SUCH_RUN``: the id is not in the ledger.  ``NOT_ACTIVE``: the Run exists but is not RUNNING or
    VERIFYING (``run_state`` and ``run_id`` say which).  ``RECORD_MISMATCH``: the start record is missing, duplicated, or belongs
    to someone else.
    """

    NO_SUCH_OPERATION = "NO_SUCH_OPERATION"
    NO_SUCH_RUN = "NO_SUCH_RUN"
    NOT_ACTIVE = "NOT_ACTIVE"
    RECORD_MISMATCH = "RECORD_MISMATCH"

    def __init__(self, kind: str, message: str, *, run_id: str = "", run_state: str = "") -> None:
        super().__init__(message)
        self.kind = kind
        self.run_id = run_id
        self.run_state = run_state


_AUTO_CHECKPOINT_SCHEMAS = {
    "c03": "checkpoint-evidence.v1",
    "generic": "checkpoint-evidence.v2",
    "plc": "checkpoint-evidence.v3",
    "docs": "checkpoint-evidence.v4",
}

_RUN_TRANSITIONS = {
    RunState.READY: {
        RunState.RUNNING,
        RunState.BLOCKED,
        RunState.FAILED,
        RunState.CANCELLED,
    },
    RunState.RUNNING: {RunState.BLOCKED, RunState.PENDING, RunState.VERIFYING, RunState.FAILED},
    RunState.BLOCKED: {RunState.RUNNING, RunState.CANCELLED},
    RunState.PENDING: {RunState.BLOCKED, RunState.FAILED, RunState.CANCELLED},
    RunState.VERIFYING: {RunState.RUNNING, RunState.SUCCEEDED, RunState.FAILED},
    RunState.SUCCEEDED: set(),
    RunState.FAILED: set(),
    RunState.CANCELLED: set(),
}


def _worktree_is_the_control_root(worktree: Path, root: Path) -> bool:
    """A Run's edits must never land in the control root itself (AGENTS.md WS-001); only an isolated station may carry a Run.

    A module-level function so the test suite, whose throw-away repositories use their own root as the station, can switch it off
    in one place (``tests/conftest.py``); ``test_run_start_control_root_guard.py`` runs it for real.
    """

    return worktree.resolve() == root.resolve()


# The administrative recoveries whose recovery Run the store binds to the control-root main worktree (``continuity_store``:
# ``settle_expired_run``, the terminal-lease fence/compensation and reconcile, the legacy fence, the blocked-Work adjudication).
# Only a Run authorised for one of these may use the control root itself as its worktree (see ``start_run``).
RECOVERY_RUN_ACTIONS = frozenset(
    {
        RuntimeDecisionAction.SETTLE_EXPIRED_RUN,
        RuntimeDecisionAction.FENCE_TERMINAL_LEASE,
        RuntimeDecisionAction.RECONCILE_TERMINAL_LEASE,
        RuntimeDecisionAction.FENCE_LEGACY_TERMINAL_LEASE,
        RuntimeDecisionAction.ADJUDICATE_BLOCKED_WORK,
    }
)

# The ledger event that records an action as done on its target; a target that has it is not open any more.
_RECOVERY_DONE_EVENT = {
    RuntimeDecisionAction.FENCE_TERMINAL_LEASE: "RUN_TERMINAL_LEASE_FENCED",
    RuntimeDecisionAction.RECONCILE_TERMINAL_LEASE: "RUN_TERMINAL_LEASE_RECONCILED",
    RuntimeDecisionAction.FENCE_LEGACY_TERMINAL_LEASE: "RUN_LEGACY_LEASE_FENCED",
}
_TERMINAL_RUN_STATES = frozenset({RunState.SUCCEEDED, RunState.FAILED, RunState.CANCELLED})

CONTROL_ROOT_RUN_REFUSAL = (
    "Run 的工作树不能是控制根本身（AGENTS.md WS-001：控制根只跑驾驶舱命令、不写业务代码）。"
    "请用 git worktree add 在 .auto-pm/worktrees/<agent> 下开隔离工位，再用 --worktree 指向它。"
    "唯一例外：恢复/行政结算类 Run（过期 Run 结算、租约补偿与对账），其 Work 须绑定带 runtime_capability 的恢复 Decision，"
    "并用 --recovery-change <该 Decision 的恢复 CHG 编号> 声明"
)


class ContinuityExecutionService:
    """Maintain one recoverable execution chain without using adapter state as truth."""

    def __init__(
        self,
        workspace_root: str | Path,
        store: ContinuityStore | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._root = Path(workspace_root).resolve()
        self._now = now or (lambda: datetime.now(UTC))
        self._store = store or ContinuityStore(self._root)

    def replay_run_start(
        self,
        *,
        run_id: str,
        work_id: str,
        executor_id: str,
        adapter: str,
        owned_paths: list[str],
        declared_dirty_paths: list[str],
        worktree_path: str,
        lease_token: str,
        lease_seconds: int,
        idempotency_key: str,
    ) -> RunItem | None:
        """Replay prior CLI start intent before sampling mutable Git facts."""

        if not all(
            isinstance(value, str) and value and value == value.strip()
            for value in (run_id, work_id, executor_id, adapter)
        ):
            raise ContinuityExecutionError(
                "Run 身份、Work、executor 与 adapter 必须是 canonical 非空文本"
            )
        if (
            not isinstance(lease_token, str)
            or lease_token != lease_token.strip()
            or not lease_token
            or any(not character.isprintable() for character in lease_token)
        ):
            raise ContinuityExecutionError("lease_token 必须是非空 canonical 可打印文本")
        if type(lease_seconds) is not int or not 60 <= lease_seconds <= 86_400:
            raise ContinuityExecutionError("lease_seconds 必须在 60 到 86400 之间")
        if (
            not isinstance(idempotency_key, str)
            or idempotency_key != idempotency_key.strip()
            or not 1 <= len(idempotency_key) <= 255
            or any(not character.isprintable() for character in idempotency_key)
        ):
            raise ContinuityExecutionError(
                "idempotency_key 必须是 1 到 255 个 canonical 可打印字符"
            )
        owned = self._normalize_paths(owned_paths)
        declared = self._normalize_paths(declared_dirty_paths, allow_empty=True)
        if not authority_paths_covered(declared, owned):
            raise ContinuityExecutionError("declared_dirty_paths 超出 owned_paths")
        try:
            return self._store.run_creation_intent_replay(
                run_id=run_id,
                work_id=work_id,
                executor_id=executor_id,
                adapter=adapter,
                owned_paths=owned,
                declared_dirty_paths=declared,
                worktree_path=worktree_path,
                lease_token=lease_token,
                lease_seconds=lease_seconds,
                idempotency_key=idempotency_key,
            )
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error

    def _reject_control_root_drift(
        self, worktree: Path, owned: tuple[str, ...], git_head: str, work_id: str = ""
    ) -> None:
        """An isolated Run must start from what the control root holds, or its closure could never merge back."""

        merge_back = CandidateMergeBackService(self._root)
        if not merge_back.is_isolated_path(worktree):
            return
        try:
            drift = merge_back.control_root_drift(owned, git_head)
        except CandidateMergeBackError as error:
            raise ContinuityExecutionError(str(error)) from error
        if drift:
            raise ContinuityExecutionError(
                "控制根里范围内的文件与本 Run 起点不一致（多半是上一单收口并回、还没提交；只比对本 Run 声明要改的文件）："
                + "、".join(self._label_drift(path, work_id) for path in drift)
                + "；请先把它们提交，再从新的提交建隔离工作树，否则收口时无法并回。"
                "括号里是账本上认领该文件的 Run；没有认领的多半是上一单收口遗留或被提交钩子拦下的，问用户后再提交或还原，不要自己删"
            )

    def _label_drift(self, path: str, work_id: str) -> str:
        """``path`` with the live Run that claims it (D-46: the refusal must say whose file blocks), best effort."""

        try:
            for work in self._store.list_works(self._store.get_work(work_id).subject_project_id):
                for run in self._store.list_runs(work.work_id):
                    if authority_paths_covered((path,), run.owned_paths):
                        return f"{path}（{run.run_id}／{run.executor_id} 认领）"
        except Exception:  # noqa: BLE001 - the label is extra; the refusal itself must still be raised
            pass
        return f"{path}（没有 Run 认领）"

    def start_run(
        self,
        *,
        run_id: str,
        work_id: str,
        executor_id: str,
        adapter: str,
        owned_paths: list[str],
        declared_dirty_paths: list[str],
        observed_dirty_paths: list[str],
        git_head: str,
        worktree_path: str,
        lease_token: str,
        lease_seconds: int,
        idempotency_key: str,
        one_holder_per_project: bool = False,
        recovery_change_id: str = "",
    ) -> RunItem:
        if not all(
            isinstance(value, str) and value and value == value.strip()
            for value in (run_id, work_id, executor_id, adapter, git_head)
        ):
            raise ContinuityExecutionError(
                "Run 身份、Work、executor、adapter 与 Git HEAD 必须是 canonical 非空文本"
            )
        if (
            not isinstance(lease_token, str)
            or lease_token != lease_token.strip()
            or not lease_token
            or any(not character.isprintable() for character in lease_token)
        ):
            raise ContinuityExecutionError("lease_token 必须是非空 canonical 可打印文本")
        if type(lease_seconds) is not int or not 60 <= lease_seconds <= 86_400:
            raise ContinuityExecutionError("lease_seconds 必须在 60 到 86400 之间")
        if (
            not isinstance(idempotency_key, str)
            or idempotency_key != idempotency_key.strip()
            or not 1 <= len(idempotency_key) <= 255
            or any(not character.isprintable() for character in idempotency_key)
        ):
            raise ContinuityExecutionError(
                "idempotency_key 必须是 1 到 255 个 canonical 可打印字符"
            )
        owned = self._normalize_paths(owned_paths)
        declared = self._normalize_paths(declared_dirty_paths, allow_empty=True)
        observed = self._normalize_paths(observed_dirty_paths, allow_empty=True)
        if not authority_paths_covered(observed, declared):
            raise ContinuityExecutionError("存在未声明的 dirty path")
        try:
            replay = self._store.run_creation_replay(
                run_id=run_id,
                work_id=work_id,
                executor_id=executor_id,
                adapter=adapter,
                owned_paths=owned,
                declared_dirty_paths=declared,
                observed_dirty_paths=observed,
                git_head=git_head,
                worktree_path=worktree_path,
                lease_token=lease_token,
                lease_seconds=lease_seconds,
                idempotency_key=idempotency_key,
            )
            if replay is not None:
                return replay
            if lease_seconds > 3_600:
                raise ContinuityExecutionError("新 Run lease_seconds 必须在 60 到 3600 之间")
            now = self._utc_now()
            governed_worktree, actual_head, actual_dirty = governed_worktree_snapshot(
                self._root,
                worktree_path,
                allow_external_linked=True,
            )
            if _worktree_is_the_control_root(governed_worktree, self._root):
                refusal = self._control_root_run_refusal(work_id, owned, recovery_change_id)
                if refusal:
                    raise ContinuityExecutionError(refusal)
            if actual_head != git_head:
                raise ContinuityExecutionError(
                    f"Run git_head 与受管 worktree 当前 HEAD 不一致：--git-head 给的是 {git_head}，工位现在是 {actual_head}。"
                    "处理：把 --git-head 改成工位当前的提交号（在工位里运行 git rev-parse HEAD）再开工"
                )
            # Closure writes back only the files the Run declares dirty (merge_back refuses per file), so only those can be
            # blocked by what another thread left uncommitted in the control root.  Checking the whole owned scope refused
            # runs over files they would never touch (D-46, real_run1.log).
            self._reject_control_root_drift(governed_worktree, declared, git_head, work_id)
            actual_observed = tuple(
                path for path in actual_dirty if authority_paths_covered((path,), owned)
            )
            requested_dirty_keys = {authority_path_parts(path) for path in observed}
            actual_dirty_keys = {authority_path_parts(path) for path in actual_observed}
            if requested_dirty_keys != actual_dirty_keys:
                raise ContinuityExecutionError("Run observed_dirty_paths 与受管 worktree 不一致")
            work = self._store.get_work(work_id)
            if work.state.value not in {"READY", "IN_PROGRESS"}:
                raise ContinuityExecutionError("只有 READY/IN_PROGRESS Work 可以创建 Run")
            self._reject_existing_active_run(work_id, run_id)
            if not authority_paths_covered(owned, work.scope_paths):
                raise ContinuityExecutionError("owned_paths 超出 Work scope")
            if not authority_paths_covered(declared, owned):
                raise ContinuityExecutionError("declared_dirty_paths 超出 owned_paths")
            values = {
                "run_id": run_id,
                "work_id": work_id,
                "state": RunState.READY.value,
                "executor_id": executor_id,
                "adapter": adapter,
                "owned_paths_json": json.dumps(owned, ensure_ascii=False),
                "declared_dirty_paths_json": json.dumps(declared, ensure_ascii=False),
                "git_head": git_head,
                "worktree_path": str(governed_worktree),
                "version": 1,
                "created_at": now.isoformat(),
                "updated_at": now.isoformat(),
            }
            lease = {
                "run_id": run_id,
                "owner_id": executor_id,
                "lease_token": lease_token,
                "expires_at": (now + timedelta(seconds=lease_seconds)).isoformat(),
                "version": 1,
                "updated_at": now.isoformat(),
            }
            return self._store.create_run(
                values,
                lease,
                actual_observed,
                lease_seconds,
                idempotency_key,
                one_holder_per_project=one_holder_per_project,
            )
        except (ContinuityStoreError, ControlRootGuardError) as error:
            raise ContinuityExecutionError(str(error)) from error

    def renew_lease(
        self,
        run_id: str,
        owner_id: str,
        lease_token: str,
        lease_seconds: int,
        idempotency_key: str,
        *,
        expected_version: int | None = None,
    ) -> LeaseRenewalReceipt:
        if type(lease_seconds) is not int or not 60 <= lease_seconds <= 86_400:
            raise ContinuityExecutionError("lease_seconds 必须在 60 到 86400 之间")
        try:
            lease = self._store.renew_lease(
                run_id,
                owner_id,
                lease_token,
                lease_seconds,
                idempotency_key,
                expected_version=expected_version,
            )
            return LeaseRenewalReceipt(
                run_id=lease.run_id,
                owner_id=lease.owner_id,
                expires_at=lease.expires_at,
                version=lease.version,
                updated_at=lease.updated_at,
            )
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error

    def now_utc(self) -> datetime:
        return self._utc_now()

    def current_lease(self, run_id: str) -> LeaseItem:
        try:
            return self._store.get_lease(run_id)
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error

    def extend_lease_hold(
        self, run_id: str, extra_seconds: int, evidence_ref: str, idempotency_key: str
    ) -> LeaseHoldReceipt:
        try:
            result = self._store.extend_lease_hold(run_id, extra_seconds, evidence_ref, idempotency_key)
            return LeaseHoldReceipt(run_id=str(result["run_id"]), hold_end=str(result["hold_end"]))
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error

    def lease_hold_status(self, run_id: str) -> dict[str, object]:
        try:
            return self._store.lease_hold_status(run_id)
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error

    def checkpoint(
        self,
        *,
        checkpoint_id: str,
        run_id: str,
        owner_id: str,
        lease_token: str,
        summary: str,
        git_head: str,
        dirty_paths: list[str],
        evidence: list[str],
        idempotency_key: str,
        expected_epoch: int | None = None,
    ) -> CheckpointItem:
        now = self._utc_now()
        try:
            run = self._store.get_run(run_id)
            lease = self._store.get_lease(run_id)
            self._require_active_lease(lease, owner_id, lease_token, now)
            if run.git_head != git_head:
                raise ContinuityExecutionError("Git baseline drift")
            dirty = self._normalize_paths(dirty_paths, allow_empty=True)
            if not authority_paths_covered(dirty, run.owned_paths):
                raise ContinuityExecutionError("Checkpoint 包含超出 owned_paths 的 dirty path")
            clean_evidence = tuple(item.strip() for item in evidence if item.strip())
            if not summary.strip() or not clean_evidence:
                raise ContinuityExecutionError("Checkpoint 必须包含摘要和 evidence")
            values = {
                "checkpoint_id": checkpoint_id,
                "run_id": run_id,
                "summary": summary,
                "git_head": git_head,
                "dirty_paths_json": json.dumps(dirty, ensure_ascii=False),
                "evidence_json": json.dumps(clean_evidence, ensure_ascii=False),
                "created_at": now.isoformat(),
            }
            return self._store.create_checkpoint(
                values, idempotency_key, now.isoformat(), owner_id=owner_id, lease_token=lease_token, expected_epoch=expected_epoch
            )
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error

    def append_verified_checkpoint(
        self,
        *,
        checkpoint_id: str,
        run_id: str,
        owner_id: str,
        lease_token: str,
        project_root: str | Path,
        profile: str = "c03",
    ) -> CheckpointItem:
        """Append one system-generated, content-bound checkpoint for a Run.

        No caller-supplied result document, summary, dirty path, Git baseline,
        or evidence is accepted.  The service derives all of those values from
        fresh Run-scoped Git evidence and the real C02 Python quality receipt.
        Existing identities replay only when their canonical stored payload is
        still intact and proves the current evidence.
        """

        now = self._utc_now()
        try:
            run = self._store.get_run(run_id)
            lease = self._store.get_lease(run_id)
            self._require_active_lease(lease, owner_id, lease_token, now)
            existing = self._existing_checkpoint(checkpoint_id)
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error

        collector = EvidenceCollectionService(self._root)
        summary = self._auto_checkpoint_summary(run)
        try:
            if profile == "c03":
                collector.validate_c03_checkpoint_project_root(run, project_root)
            elif profile == "generic":
                collector.validate_generic_checkpoint_project_root(run, project_root)
            elif profile == "plc":
                collector.validate_plc_checkpoint_project_root(run, project_root)
            elif profile == "docs":
                collector.validate_docs_checkpoint_project_root(run, project_root)
            else:
                raise EvidenceCollectionError(f"未知自动 Checkpoint profile: {profile}")
        except EvidenceCollectionError as error:
            raise ContinuityExecutionError(
                f"自动 Checkpoint {profile} profile 无法验证: {error}"
            ) from error
        if existing is not None:
            try:
                collection = collector.collect(run)
            except EvidenceCollectionError as error:
                raise ContinuityExecutionError(
                    f"自动 Checkpoint 无法复核当前 evidence: {error}"
                ) from error
            dirty_paths = self._checkpoint_dirty_paths(collection)
            if (
                existing.run_id != run.run_id
                or existing.summary != summary
                or existing.git_head != run.git_head
                or existing.dirty_paths != tuple(dirty_paths)
                or len(existing.evidence) != 1
                or not collector.checkpoint_evidence_is_current(
                    existing.evidence[0], collection, run, project_root
                )
                or json.loads(existing.evidence[0]).get("schema_version")
                != _AUTO_CHECKPOINT_SCHEMAS[profile]
            ):
                raise ContinuityExecutionError(
                    "Checkpoint identity 已存在，但自动证据或当前 Run 内容不一致"
                )
            replay = self.checkpoint(
                checkpoint_id=checkpoint_id,
                run_id=run_id,
                owner_id=owner_id,
                lease_token=lease_token,
                summary=summary,
                git_head=collection.git_head,
                dirty_paths=dirty_paths,
                evidence=list(existing.evidence),
                idempotency_key=self._auto_checkpoint_idempotency_key(
                    run, checkpoint_id, collection.content_hash, profile
                ),
            )
            return self._require_matching_c03_checkpoint(
                replay,
                checkpoint_id=checkpoint_id,
                run_id=run_id,
                summary=summary,
                collection=collection,
                evidence=existing.evidence[0],
            )

        try:
            receipt: PythonQualityReceipt | PlcQualityReceipt | DocsQualityReceipt
            if profile == "plc":
                receipt = collector.run_plc_checkpoint_quality_gates(run, project_root)
            elif profile == "docs":
                receipt = collector.run_docs_checkpoint_quality_gates(run, project_root)
            elif profile == "c03":
                receipt = collector.run_c03_checkpoint_quality_gates(run, project_root)
            else:
                receipt = collector.run_generic_checkpoint_quality_gates(run, project_root)
            domain = {"plc": "PLC", "docs": "文档"}.get(profile, "Python")
            if receipt.status != "PASS":
                report = write_quality_failure_report(
                    receipt, planning_record_path(self._root, ".auto-pm", "reports", "quality-failures")
                )
                where = f"\n完整收据：{report}" if report is not None else "\n（收据未能落盘）"
                raise ContinuityExecutionError(
                    f"自动 Checkpoint 要求 {domain} 质量收据为 PASS；失败项：\n"
                    f"{quality_failure_summary(receipt)}{where}"
                )
            if (
                profile == "c03"
                and isinstance(receipt, PythonQualityReceipt)
                and not collector.c03_checkpoint_receipt_matches_profile(receipt)
            ):
                raise ContinuityExecutionError(
                    "自动 Checkpoint 要求固定 C03 pytest profile 与收据 hash"
                )
            if isinstance(receipt, PlcQualityReceipt):
                receipt_is_current = collector.plc_quality_receipt_is_current(
                    run, project_root, receipt
                )
            elif isinstance(receipt, DocsQualityReceipt):
                receipt_is_current = collector.docs_quality_receipt_is_current(
                    run, project_root, receipt
                )
            else:
                receipt_is_current = collector.quality_receipt_is_current(
                    run, project_root, receipt
                )
            if not receipt_is_current:
                raise ContinuityExecutionError(f"自动 Checkpoint 的 {domain} 质量收据已失效")
            collection = collector.collect(run)
            evidence = collector.build_checkpoint_evidence(collection, receipt)
        except EvidenceCollectionError as error:
            raise ContinuityExecutionError(
                f"自动 Checkpoint evidence 或质量门无法验证: {error}"
            ) from error

        checkpoint = self.checkpoint(
            checkpoint_id=checkpoint_id,
            run_id=run_id,
            owner_id=owner_id,
            lease_token=lease_token,
            summary=summary,
            git_head=collection.git_head,
            dirty_paths=self._checkpoint_dirty_paths(collection),
            evidence=[evidence],
            idempotency_key=self._auto_checkpoint_idempotency_key(
                run, checkpoint_id, collection.content_hash, profile
            ),
        )
        return self._require_matching_c03_checkpoint(
            checkpoint,
            checkpoint_id=checkpoint_id,
            run_id=run_id,
            summary=summary,
            collection=collection,
            evidence=evidence,
        )

    def _existing_checkpoint(self, checkpoint_id: str) -> CheckpointItem | None:
        """Load an existing identity without conflating corruption with absence."""

        try:
            return self._store.get_checkpoint(checkpoint_id)
        except ContinuityStoreError as error:
            if str(error).startswith("Checkpoint 不存在:"):
                return None
            raise

    @classmethod
    def checkpoint_dirty_paths(cls, collection: EvidenceCollection) -> list[str]:
        """Public view of the exact path set an automatic Checkpoint would record."""

        return cls._checkpoint_dirty_paths(collection)

    @staticmethod
    def _checkpoint_dirty_paths(collection: EvidenceCollection) -> list[str]:
        """Derive the immutable checkpoint path set from all Git dirty classes."""

        return sorted(
            {
                *collection.staged_paths,
                *collection.unstaged_paths,
                *collection.untracked_paths,
            }
        )

    @staticmethod
    def _auto_checkpoint_summary(run: RunItem) -> str:
        """Return a fixed, non-user-controlled summary suitable for replay checks."""

        return f"System-generated content-bound checkpoint for Run {run.run_id}"

    @staticmethod
    def _c03_checkpoint_idempotency_key(
        run: RunItem, checkpoint_id: str, collection_hash: str
    ) -> str:
        """Derive C03's immutable idempotency identity after fresh collection.

        A caller cannot select this key.  Its stable C03 schema identity, Run,
        checkpoint id, and exact collection content hash make replay possible
        only for the same persisted C03 checkpoint evidence.
        """

        payload = {
            "schema_version": "c03-auto-checkpoint-key.v1",
            "run_id": run.run_id,
            "checkpoint_id": checkpoint_id,
            "collection_hash": collection_hash,
        }
        canonical = json.dumps(
            payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
        return "c03-auto-checkpoint:" + hashlib.sha256(
            canonical.encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _auto_checkpoint_idempotency_key(
        run: RunItem, checkpoint_id: str, collection_hash: str, profile: str
    ) -> str:
        if profile == "c03":
            return ContinuityExecutionService._c03_checkpoint_idempotency_key(
                run, checkpoint_id, collection_hash
            )
        if profile == "plc":
            plc_payload = {
                "schema_version": "plc-auto-checkpoint-key.v1",
                "run_id": run.run_id,
                "checkpoint_id": checkpoint_id,
                "collection_hash": collection_hash,
            }
            plc_canonical = json.dumps(
                plc_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            )
            return "plc-auto-checkpoint:" + hashlib.sha256(plc_canonical.encode("utf-8")).hexdigest()
        payload = {
            "schema_version": "generic-auto-checkpoint-key.v1",
            "run_id": run.run_id,
            "checkpoint_id": checkpoint_id,
            "collection_hash": collection_hash,
        }
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return "generic-auto-checkpoint:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @classmethod
    def _require_matching_c03_checkpoint(
        cls,
        checkpoint: CheckpointItem,
        *,
        checkpoint_id: str,
        run_id: str,
        summary: str,
        collection: EvidenceCollection,
        evidence: str,
    ) -> CheckpointItem:
        """Fail closed if Store replay does not return C03's exact constructed CP.

        The generic Store owns its idempotency index and can only return a
        checkpoint object through its public API.  C03 therefore treats every
        return as untrusted until all immutable fields derived above match the
        current content-bound construction exactly.
        """

        if (
            checkpoint.checkpoint_id != checkpoint_id
            or checkpoint.run_id != run_id
            or checkpoint.summary != summary
            or checkpoint.git_head != collection.git_head
            or checkpoint.dirty_paths != tuple(cls._checkpoint_dirty_paths(collection))
            or checkpoint.evidence != (evidence,)
        ):
            raise ContinuityExecutionError(
                "持久化 Checkpoint 与 C03 自动构造的 identity 或 evidence 不一致"
            )
        return checkpoint

    def create_handoff(
        self,
        *,
        handoff_id: str,
        checkpoint_id: str,
        from_owner: str,
        to_owner: str,
        lease_token: str,
        idempotency_key: str,
    ) -> HandoffV2:
        if not handoff_id.strip() or not to_owner.strip() or from_owner == to_owner:
            raise ContinuityExecutionError("Handoff 身份与不同的接收 owner 均为必填")
        try:
            return self._store.create_handoff(
                handoff_id=handoff_id,
                checkpoint_id=checkpoint_id,
                from_owner=from_owner,
                to_owner=to_owner,
                lease_token=lease_token,
                idempotency_key=idempotency_key,
            )
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error

    def accept_handoff(
        self,
        *,
        handoff_id: str,
        receiver_id: str,
        new_lease_token: str,
        lease_seconds: int,
        idempotency_key: str,
    ) -> LeaseItem:
        """Atomically transfer the Run lease to the named handoff receiver."""
        if type(lease_seconds) is not int or not 60 <= lease_seconds <= 86_400:
            raise ContinuityExecutionError("lease_seconds 必须在 60 到 86400 之间")
        if not new_lease_token.strip():
            raise ContinuityExecutionError("new_lease_token 不能为空")
        try:
            return self._store.transfer_lease(
                handoff_id,
                receiver_id,
                new_lease_token,
                lease_seconds,
                idempotency_key,
            )
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error

    def create_checkpoint_bound_handoff(
        self,
        *,
        checkpoint_id: str,
        from_owner: str,
        to_owner: str,
        lease_token: str,
        new_lease_token: str,
        lease_seconds: int,
        idempotency_key: str,
    ) -> tuple[HandoffV2, LeaseItem]:
        """Create and accept one deterministic v2 handoff from a Checkpoint.

        The durable handoff snapshot is created by the Store from the referenced
        Checkpoint, so its Work scope, Git baseline and worktree are never
        caller-provided.  The previous lease token is consumed only by the
        creation call and is not returned or persisted in the Handoff payload.
        """

        if not checkpoint_id.strip() or not idempotency_key.strip():
            raise ContinuityExecutionError("Checkpoint 与幂等键均为必填")
        digest = hashlib.sha256(
            f"{checkpoint_id}\x00{to_owner}".encode()
        ).hexdigest()[:24].upper()
        handoff = self.create_handoff(
            handoff_id=f"HO-{digest}",
            checkpoint_id=checkpoint_id,
            from_owner=from_owner,
            to_owner=to_owner,
            lease_token=lease_token,
            idempotency_key=f"{idempotency_key}:create",
        )
        lease = self.accept_handoff(
            handoff_id=handoff.handoff_id,
            receiver_id=to_owner,
            new_lease_token=new_lease_token,
            lease_seconds=lease_seconds,
            idempotency_key=f"{idempotency_key}:accept",
        )
        return handoff, lease

    def load_legacy_handoff(self, path: str | Path) -> dict[str, object]:
        """Read legacy v1 evidence without importing it into mutable continuity state."""
        candidate = Path(path).resolve()
        try:
            candidate.relative_to(self._root)
        except ValueError as error:
            raise ContinuityExecutionError("legacy handoff 必须位于工作空间内") from error
        try:
            payload = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ContinuityExecutionError("legacy handoff 无法读取") from error
        if payload.get("schema_version") != "handoff.v1":
            raise ContinuityExecutionError("未知 handoff schema")
        return {"compatibility": "READ_ONLY", "payload": payload}

    def transition_run(
        self,
        run_id: str,
        new_state: RunState,
        owner_id: str,
        lease_token: str,
        idempotency_key: str,
        *,
        failure: ExecutionFailure | None = None,
        expected_epoch: int | None = None,
    ) -> RunItem:
        try:
            run = self._store.get_run(run_id)
            lease = self._store.get_lease(run_id)
            self._require_active_lease(lease, owner_id, lease_token, self._utc_now())
            if new_state not in _RUN_TRANSITIONS[run.state]:
                raise ContinuityExecutionError(f"非法 Run 状态迁移: {run.state} -> {new_state}")
            failure_states = {RunState.BLOCKED, RunState.PENDING, RunState.FAILED}
            if failure is not None and new_state not in failure_states:
                raise ContinuityExecutionError("结构化失败原因只能绑定 BLOCKED/PENDING/FAILED")
            return self._store.transition_run(
                run_id,
                run.version,
                new_state.value,
                idempotency_key,
                self._utc_now().isoformat(),
                owner_id=owner_id,
                lease_token=lease_token,
                expected_epoch=expected_epoch,
                failure=failure,
            )
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error

    def abandon_verifying_run(
        self,
        run_id: str,
        owner_id: str,
        lease_token: str,
        idempotency_key: str,
        *,
        expected_epoch: int | None = None,
    ) -> RunItem:
        """D-41：持有者放弃一个验证没过的 Run（VERIFYING -> CANCELLED），释放租约。

        只对 VERIFYING 开放，且必须持有该 Run 的有效租约；RUNNING 仍只能记失败，普通迁移图
        （``transition_run``）保持不变，不会因此多出取消边。
        """

        try:
            run = self._store.get_run(run_id)
            lease = self._store.get_lease(run_id)
            self._require_active_lease(lease, owner_id, lease_token, self._utc_now())
            if run.state is not RunState.VERIFYING:
                raise ContinuityExecutionError(
                    f"只有验证中（VERIFYING）的 Run 才能放弃，当前是 {run.state.value}；"
                    "干到一半的 Run 只能记为失败"
                )
            return self._store.transition_run(
                run_id,
                run.version,
                RunState.CANCELLED.value,
                idempotency_key,
                self._utc_now().isoformat(),
                owner_id=owner_id,
                lease_token=lease_token,
                expected_epoch=expected_epoch,
                abandon=True,
            )
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error

    def record_start_evidence(
        self,
        *,
        run_id: str,
        owner_id: str,
        lease_token: str,
        evidence: ExecutionStartEvidence,
        idempotency_key: str,
    ) -> RunItem:
        """Atomically persist trusted evidence and move exactly READY -> RUNNING."""

        now = self._utc_now()
        try:
            run = self._store.get_run(run_id)
            lease = self._store.get_lease(run_id)
            self._require_active_lease(lease, owner_id, lease_token, now)
            if run.executor_id != owner_id:
                raise ContinuityExecutionError("启动证据 owner 与 Run executor 不一致")
            return self._store.record_run_started(
                run_id=run_id,
                expected_version=run.version,
                owner_id=owner_id,
                lease_token=lease_token,
                evidence=evidence,
                idempotency_key=idempotency_key,
            )
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error

    def resolve_started_run(
        self, operation_id: str
    ) -> tuple[ExecutionDispatchReceipt, RunItem, ExecutionStartEvidence]:
        """Reconcile one durable operation with its only trusted started Run."""

        try:
            intent = self._store.get_execution_intent(operation_id)
            if intent is None:
                raise StartedRunLookupError(
                    StartedRunLookupError.NO_SUCH_OPERATION, "ExecutionIntent 不存在"
                )
            receipt = intent.receipt
            run = self._store.get_run(receipt.run_id)
            if run.work_id != receipt.work_id or run.executor_id != receipt.owner_id:
                raise StartedRunLookupError(
                    StartedRunLookupError.RECORD_MISMATCH, "ExecutionIntent 与活动 Run 身份不一致"
                )
            if run.state not in {RunState.RUNNING, RunState.VERIFYING}:
                raise StartedRunLookupError(
                    StartedRunLookupError.NOT_ACTIVE,
                    "ExecutionIntent 与活动 Run 身份不一致",  # the historical text, kept for callers that print it
                    run_id=run.run_id,
                    run_state=run.state.value,
                )
            owner_id, evidence = self._store.get_run_started_evidence(receipt.run_id)
            if owner_id != receipt.owner_id:
                raise StartedRunLookupError(
                    StartedRunLookupError.RECORD_MISMATCH, "RUN_STARTED owner 与派发回执不一致"
                )
            return receipt, run, evidence
        except RunNotFoundError as error:
            raise StartedRunLookupError(StartedRunLookupError.NO_SUCH_RUN, str(error)) from error
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error

    def resolve_started_run_by_run_id(self, run_id: str) -> tuple[RunItem, ExecutionStartEvidence]:
        """Same trusted lookup as :meth:`resolve_started_run`, for a caller that knows the Run but not the operation id.

        Only an active (RUNNING / VERIFYING) Run with exactly one RUN_STARTED record qualifies; anything else is refused.
        """

        try:
            run = self._store.get_run(run_id)
            if run.state not in {RunState.RUNNING, RunState.VERIFYING}:
                raise StartedRunLookupError(
                    StartedRunLookupError.NOT_ACTIVE,
                    f"Run 当前是 {run.state.value}，不是 RUNNING/VERIFYING，没有可核对的执行进程",
                    run_id=run.run_id,
                    run_state=run.state.value,
                )
            owner_id, evidence = self._store.get_run_started_evidence(run_id)
            if owner_id != run.executor_id:
                raise StartedRunLookupError(
                    StartedRunLookupError.RECORD_MISMATCH, "RUN_STARTED owner 与 Run 的执行者不一致"
                )
            return run, evidence
        except RunNotFoundError as error:
            raise StartedRunLookupError(StartedRunLookupError.NO_SUCH_RUN, str(error)) from error
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error

    def revoke_unstarted_run(
        self,
        *,
        target_run_id: str,
        recovery_run_id: str,
        recovery_owner_id: str,
        recovery_lease_token: str,
        decision_id: str,
        reason: str,
        idempotency_key: str,
    ) -> RunItem:
        """Revoke one live Run only through a distinct, authorized recovery chain."""

        try:
            target = self._store.get_run(target_run_id)
            recovery = self._store.get_run(recovery_run_id)
            target_work = self._store.get_work(target.work_id)
            recovery_work = self._store.get_work(recovery.work_id)
            target_lease = self._store.get_lease(target_run_id)
            decision = DecisionService(self._root).get_decision(decision_id)
        except (ContinuityStoreError, DecisionError) as error:
            raise ContinuityExecutionError(str(error)) from error
        capability = decision.runtime_capability
        if (
            decision.decision_conclusion != "approved"
            or decision.conditions
            or capability is None
            or RuntimeDecisionAction.REVOKE_UNSTARTED_RUN
            not in capability.allowed_runtime_actions
            or target_run_id not in capability.target_run_ids
            or RuntimeDecisionOutcome.CANCELLED not in capability.allowed_outcomes
        ):
            raise ContinuityExecutionError("Decision 未提供有效的无条件未启动 Run 撤销 capability")
        if (
            target_work.subject_project_id != recovery_work.subject_project_id
            or decision.project_id != target_work.subject_project_id
            or recovery_work.authorization_ref != decision_id
            or target_work.read_only
            or recovery_work.read_only
            or not is_canonical_decision_id(target_work.authorization_ref)
        ):
            raise ContinuityExecutionError("目标/恢复 Work 与撤销 Decision 项目事实不一致")
        try:
            return self._store.revoke_unstarted_run(
                target_run_id=target_run_id,
                expected_target_version=target.version,
                expected_target_lease_version=target_lease.version,
                recovery_run_id=recovery_run_id,
                recovery_work_id=recovery.work_id,
                recovery_owner_id=recovery_owner_id,
                recovery_lease_token=recovery_lease_token,
                decision_id=decision_id,
                reason=reason,
                idempotency_key=idempotency_key,
            )
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error

    def settle_expired_run(
        self,
        *,
        target_run_id: str,
        recovery_run_id: str,
        recovery_owner_id: str,
        recovery_lease_token: str,
        decision_id: str,
        outcome: RunState,
        reason: str,
        idempotency_key: str,
    ) -> RunItem:
        """Close an abandoned Run under a separate live recovery authority chain."""

        normalized_reason = reason.strip()
        required = (
            target_run_id,
            recovery_run_id,
            recovery_owner_id,
            recovery_lease_token,
            decision_id,
            idempotency_key,
        )
        if not all(value.strip() for value in required):
            raise ContinuityExecutionError("结算身份、Decision、恢复 lease 与幂等键均不能为空")
        if (
            reason != normalized_reason
            or not normalized_reason
            or len(normalized_reason) > 1000
            or any(not character.isprintable() for character in normalized_reason)
        ):
            raise ContinuityExecutionError("结算原因必须为 1 到 1000 个字符")
        normalized_key = idempotency_key.strip()
        if (
            idempotency_key != normalized_key
            or len(normalized_key) > 255
            or any(not character.isprintable() for character in normalized_key)
        ):
            raise ContinuityExecutionError("idempotency_key 必须为 1 到 255 个可打印字符")
        if recovery_lease_token in normalized_reason:
            raise ContinuityExecutionError("结算原因不得包含恢复 lease token")
        if target_run_id == recovery_run_id:
            raise ContinuityExecutionError("目标 Run 与恢复 Run 必须不同")
        if outcome is not RunState.CANCELLED:
            raise ContinuityExecutionError("过期 Run 只能前向结算为 CANCELLED")

        try:
            replay = self._store.expired_run_settlement_replay(
                target_run_id=target_run_id,
                recovery_run_id=recovery_run_id,
                recovery_owner_id=recovery_owner_id,
                recovery_lease_token=recovery_lease_token,
                decision_id=decision_id,
                outcome=outcome.value,
                reason=normalized_reason,
                idempotency_key=idempotency_key,
            )
            if replay is not None:
                return replay
            runtime_target_path = self._store.runtime_target_path()
            decisions = DecisionService(self._root)
            decision, decision_sha256 = decisions.get_decision_with_sha256(decision_id)
            capability = decision.runtime_capability
            if decision.decision_conclusion != "approved" or decision.conditions:
                raise ContinuityExecutionError("运行态 Decision 必须是无条件 approved")
            if capability is None:
                raise ContinuityExecutionError("Decision 未声明 runtime_capability")
            if RuntimeDecisionAction.SETTLE_EXPIRED_RUN not in capability.allowed_runtime_actions:
                raise ContinuityExecutionError("Decision 未授权 settle_expired_run")
            if target_run_id not in capability.target_run_ids:
                raise ContinuityExecutionError("Decision 未授权目标 Run")
            authorized_outcome = RuntimeDecisionOutcome(outcome.value)
            if authorized_outcome not in capability.allowed_outcomes:
                raise ContinuityExecutionError("Decision 未授权目标结算状态")

            target = self._store.get_run(target_run_id)
            recovery = self._store.get_run(recovery_run_id)
            target_work = self._store.get_work(target.work_id)
            recovery_work = self._store.get_work(recovery.work_id)

            if target.work_id == recovery.work_id:
                raise ContinuityExecutionError("目标 Run 与恢复 Run 必须属于独立 Work")
            if target_work.read_only or not is_canonical_decision_id(target_work.authorization_ref):
                raise ContinuityExecutionError("目标 Work 必须绑定 canonical immutable Decision")
            target_decision_id = target_work.authorization_ref
            target_decision, target_decision_sha256 = decisions.get_decision_with_sha256(
                target_decision_id
            )
            if not is_canonical_decision_id(recovery_work.authorization_ref):
                raise ContinuityExecutionError("恢复 Work 必须绑定 canonical immutable Decision")
            if recovery_work.authorization_ref != decision_id:
                raise ContinuityExecutionError("恢复 Work 未绑定指定 Decision")
            if target_decision_id == decision_id:
                raise ContinuityExecutionError("恢复 Decision 不得复用目标 Work 的授权链")
            if target_decision.change_id == decision.change_id:
                raise ContinuityExecutionError("恢复 CHG 必须独立于目标 Work 的原 CHG")
            if target_work.subject_project_id != recovery_work.subject_project_id:
                raise ContinuityExecutionError("目标 Run 与恢复 Work 不属于同一项目")
            if decision.project_id != recovery_work.subject_project_id:
                raise ContinuityExecutionError("Decision 项目与恢复 Work 不一致")
            if target_decision.project_id != target_work.subject_project_id:
                raise ContinuityExecutionError("目标 Decision 项目与目标 Work 不一致")
            target_approved = self._normalize_paths(target_decision.approved_files)
            if not authority_paths_covered(target_work.scope_paths, target_approved):
                raise ContinuityExecutionError("目标 Work scope 超出原 Decision approved_files")

            now = self._utc_now()
            target_lease = self._store.get_lease(target_run_id)
            recovery_lease = self._store.get_lease(recovery_run_id)
            if target.state in {RunState.SUCCEEDED, RunState.FAILED, RunState.CANCELLED}:
                raise ContinuityExecutionError("目标 Run 已处于终态")
            if self._lease_expiry(target_lease, "目标 Run lease") > now:
                raise ContinuityExecutionError("目标 Run lease 尚未过期")
            if recovery.state is not RunState.RUNNING:
                raise ContinuityExecutionError("恢复 Run 必须处于 RUNNING")
            self._require_active_lease(
                recovery_lease,
                recovery_owner_id,
                recovery_lease_token,
                now,
            )
            if recovery_work.read_only or recovery_work.state is not WorkState.IN_PROGRESS:
                raise ContinuityExecutionError("恢复 Work 必须是 IN_PROGRESS 写入型 Work")
            approved = self._normalize_paths(decision.approved_files)
            recovery_scope = self._normalize_paths(list(recovery_work.scope_paths))
            recovery_owned = self._normalize_paths(list(recovery.owned_paths))
            runtime_target = (runtime_target_path,)
            if not authority_paths_covered(runtime_target, approved):
                raise ContinuityExecutionError("Decision 未覆盖 canonical continuity.db")
            if not authority_paths_covered(recovery_scope, approved):
                raise ContinuityExecutionError("恢复 Work scope 超出 Decision approved_files")
            if not authority_paths_covered(runtime_target, recovery_scope):
                raise ContinuityExecutionError("恢复 Work scope 未覆盖 canonical continuity.db")
            if not authority_paths_covered(runtime_target, recovery_owned):
                raise ContinuityExecutionError(
                    "恢复 Run owned_paths 未覆盖 canonical continuity.db"
                )

            return self._store.settle_expired_run(
                target_run_id=target_run_id,
                expected_target_state=target.state.value,
                expected_target_version=target.version,
                expected_target_lease_version=target_lease.version,
                expected_target_work_id=target_work.work_id,
                expected_target_work_version=target_work.version,
                expected_target_work_scope_hash=self._store.authority_paths_hash(
                    target_work.scope_paths
                ),
                recovery_run_id=recovery_run_id,
                expected_recovery_run_version=recovery.version,
                recovery_work_id=recovery_work.work_id,
                expected_recovery_work_version=recovery_work.version,
                expected_recovery_work_scope_hash=self._store.authority_paths_hash(
                    recovery_work.scope_paths
                ),
                expected_recovery_owned_paths_hash=self._store.authority_paths_hash(
                    recovery.owned_paths
                ),
                expected_recovery_git_head=recovery.git_head,
                recovery_owner_id=recovery_owner_id,
                recovery_lease_token=recovery_lease_token,
                expected_recovery_lease_version=recovery_lease.version,
                target_decision_id=target_decision_id,
                target_decision_sha256=target_decision_sha256,
                target_change_id=target_decision.change_id,
                decision_id=decision_id,
                decision_sha256=decision_sha256,
                decision_change_id=decision.change_id,
                decision_project_id=decision.project_id,
                decision_approved_paths=approved,
                runtime_target_path=runtime_target_path,
                outcome=outcome.value,
                reason=normalized_reason,
                idempotency_key=idempotency_key,
            )
        except (ContinuityStoreError, DecisionError) as error:
            raise ContinuityExecutionError(str(error)) from error

    def fence_terminal_lease(
        self,
        *,
        target_run_id: str,
        expected_settlement_event_id: str,
        expected_target_lease_version: int,
        recovery_run_id: str,
        recovery_owner_id: str,
        recovery_lease_token: str,
        decision_id: str,
        reason: str,
        idempotency_key: str,
    ) -> RunItem:
        """Fence a legacy settlement's unreleased lease under separate recovery authority."""

        try:
            replay = self._store.terminal_lease_fence_replay(
                target_run_id=target_run_id,
                expected_settlement_event_id=expected_settlement_event_id,
                expected_target_lease_version=expected_target_lease_version,
                recovery_run_id=recovery_run_id,
                recovery_owner_id=recovery_owner_id,
                recovery_lease_token=recovery_lease_token,
                decision_id=decision_id,
                reason=reason,
                idempotency_key=idempotency_key,
            )
            if replay is not None:
                return replay
            decisions = DecisionService(self._root)
            decision, decision_sha256 = decisions.get_decision_with_sha256(decision_id)
            capability = decision.runtime_capability
            if (
                decision.decision_conclusion != "approved"
                or decision.conditions
                or capability is None
                or capability.allowed_runtime_actions
                != (RuntimeDecisionAction.FENCE_TERMINAL_LEASE,)
                or capability.target_run_ids != (target_run_id,)
                or capability.allowed_outcomes != (RuntimeDecisionOutcome.CANCELLED,)
            ):
                raise ContinuityExecutionError(
                    "补偿 Decision capability 必须精确绑定 fence_terminal_lease/目标/CANCELLED"
                )
            target = self._store.get_run(target_run_id)
            target_lease = self._store.get_lease(target_run_id)
            recovery = self._store.get_run(recovery_run_id)
            recovery_lease = self._store.get_lease(recovery_run_id)
            if target.state is not RunState.CANCELLED:
                raise ContinuityExecutionError("补偿目标必须为 CANCELLED")
            if target_lease.version != expected_target_lease_version:
                raise ContinuityExecutionError("目标旧 lease version CAS 冲突")
            if recovery.state is not RunState.RUNNING:
                raise ContinuityExecutionError("恢复 Run 必须为 RUNNING")
            self._require_active_lease(
                recovery_lease, recovery_owner_id, recovery_lease_token, self._utc_now()
            )
            if recovery_lease_token in reason:
                raise ContinuityExecutionError("补偿原因不得包含恢复 lease token")
            return self._store.fence_terminal_lease(
                target_run_id=target_run_id,
                expected_target_run_version=target.version,
                expected_target_lease_version=expected_target_lease_version,
                expected_settlement_event_id=expected_settlement_event_id,
                recovery_run_id=recovery_run_id,
                expected_recovery_run_version=recovery.version,
                expected_recovery_work_version=self._store.get_work(recovery.work_id).version,
                expected_recovery_lease_version=recovery_lease.version,
                expected_recovery_git_head=recovery.git_head,
                recovery_owner_id=recovery_owner_id,
                recovery_lease_token=recovery_lease_token,
                decision_id=decision_id,
                decision_sha256=decision_sha256,
                reason=reason,
                idempotency_key=idempotency_key,
            )
        except (ContinuityStoreError, DecisionError) as error:
            raise ContinuityExecutionError(str(error)) from error

    def reconcile_terminal_lease(
        self,
        *,
        target_run_id: str,
        expected_terminal_event_id: str,
        expected_target_lease_version: int,
        recovery_run_id: str,
        recovery_owner_id: str,
        recovery_lease_token: str,
        decision_id: str,
        reason: str,
        idempotency_key: str,
    ) -> RunItem:
        """Release a lease omitted by a verified legacy v2 terminal transition."""

        try:
            replay = self._store.terminal_lease_reconciliation_replay(
                target_run_id=target_run_id,
                expected_terminal_event_id=expected_terminal_event_id,
                expected_target_lease_version=expected_target_lease_version,
                recovery_run_id=recovery_run_id,
                recovery_owner_id=recovery_owner_id,
                recovery_lease_token=recovery_lease_token,
                decision_id=decision_id,
                reason=reason,
                idempotency_key=idempotency_key,
            )
            if replay is not None:
                return replay
            decisions = DecisionService(self._root)
            decision, decision_sha256 = decisions.get_decision_with_sha256(decision_id)
            capability = decision.runtime_capability
            if (
                decision.decision_conclusion != "approved"
                or decision.conditions
                or capability is None
                or capability.allowed_runtime_actions
                != (RuntimeDecisionAction.RECONCILE_TERMINAL_LEASE,)
                or capability.target_run_ids != (target_run_id,)
                or capability.allowed_outcomes != (RuntimeDecisionOutcome.RELEASED,)
            ):
                raise ContinuityExecutionError(
                    "补偿 Decision capability 必须精确绑定 "
                    "reconcile_terminal_lease/目标/RELEASED"
                )
            target = self._store.get_run(target_run_id)
            target_lease = self._store.get_lease(target_run_id)
            target_work = self._store.get_work(target.work_id)
            target_decision, target_decision_sha256 = decisions.get_decision_with_sha256(
                target_work.authorization_ref
            )
            recovery = self._store.get_run(recovery_run_id)
            recovery_lease = self._store.get_lease(recovery_run_id)
            recovery_work = self._store.get_work(recovery.work_id)
            if target.state not in {RunState.SUCCEEDED, RunState.FAILED, RunState.CANCELLED}:
                raise ContinuityExecutionError("补偿目标必须已经处于 Run 终态")
            if target_lease.version != expected_target_lease_version:
                raise ContinuityExecutionError("目标旧 lease version CAS 冲突")
            if recovery.state is not RunState.RUNNING:
                raise ContinuityExecutionError("恢复 Run 必须为 RUNNING")
            self._require_active_lease(
                recovery_lease, recovery_owner_id, recovery_lease_token, self._utc_now()
            )
            if recovery_lease_token in reason:
                raise ContinuityExecutionError("补偿原因不得包含恢复 lease token")
            return self._store.reconcile_terminal_lease(
                target_run_id=target_run_id,
                expected_target_state=target.state.value,
                expected_target_run_version=target.version,
                expected_target_lease_version=expected_target_lease_version,
                expected_terminal_event_id=expected_terminal_event_id,
                target_decision_id=target_decision.decision_id,
                target_decision_sha256=target_decision_sha256,
                target_change_id=target_decision.change_id,
                recovery_run_id=recovery_run_id,
                expected_recovery_run_version=recovery.version,
                expected_recovery_work_version=recovery_work.version,
                expected_recovery_lease_version=recovery_lease.version,
                expected_recovery_git_head=recovery.git_head,
                recovery_owner_id=recovery_owner_id,
                recovery_lease_token=recovery_lease_token,
                decision_id=decision_id,
                decision_sha256=decision_sha256,
                reason=reason,
                idempotency_key=idempotency_key,
            )
        except (ContinuityStoreError, DecisionError) as error:
            raise ContinuityExecutionError(str(error)) from error

    def legacy_terminal_lease_evidence(self, run_id: str) -> LegacyTerminalLeaseEvidence:
        """Read-only facts a Decision must bind before fencing one legacy terminal lease."""

        try:
            evidence = self._store.legacy_terminal_lease_evidence(run_id)
            original_ref = self._store.get_work(evidence.work_id).authorization_ref
            issues = (
                self._store.decision_git_binding_issues(original_ref)
                if is_canonical_decision_id(original_ref)
                else ()
            )
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error
        if issues:
            evidence = dataclasses.replace(evidence, blockers=evidence.blockers + issues)
        return evidence

    def fence_legacy_terminal_lease(
        self,
        *,
        target_run_id: str,
        expected_run_state: str,
        expected_run_version: int,
        expected_lease_version: int,
        expected_terminal_evidence_kind: str,
        expected_event_set_sha256: str,
        expected_checkpoint_set_sha256: str,
        recovery_run_id: str,
        recovery_owner_id: str,
        recovery_lease_token: str,
        decision_id: str,
        reason: str,
        idempotency_key: str,
    ) -> RunItem:
        """Invalidate one expired legacy terminal lease token; Run history is never rewritten."""

        normalized_reason = reason.strip()
        if not all(
            value.strip()
            for value in (
                target_run_id,
                expected_run_state,
                expected_terminal_evidence_kind,
                expected_event_set_sha256,
                expected_checkpoint_set_sha256,
                recovery_run_id,
                recovery_owner_id,
                recovery_lease_token,
                decision_id,
                idempotency_key,
            )
        ):
            raise ContinuityExecutionError("围栏目标、绑定摘要、恢复 lease、Decision 与幂等键均不能为空")
        if (
            reason != normalized_reason
            or not normalized_reason
            or len(normalized_reason) > 1000
            or any(not character.isprintable() for character in normalized_reason)
        ):
            raise ContinuityExecutionError("围栏原因必须为 1 到 1000 个字符")
        if recovery_lease_token in normalized_reason:
            raise ContinuityExecutionError("围栏原因不得包含恢复 lease token")
        try:
            runtime_target_path = self._store.runtime_target_path()
            decisions = DecisionService(self._root)
            decision, decision_sha256 = decisions.get_decision_with_sha256(decision_id)
            capability = decision.runtime_capability
            if decision.decision_conclusion != "approved" or decision.conditions:
                raise ContinuityExecutionError("运行态 Decision 必须是无条件 approved")
            if (
                capability is None
                or capability.allowed_runtime_actions
                != (RuntimeDecisionAction.FENCE_LEGACY_TERMINAL_LEASE,)
                or target_run_id not in capability.target_run_ids
                or RuntimeDecisionOutcome.CANCELLED not in capability.allowed_outcomes
            ):
                raise ContinuityExecutionError(
                    "Decision 未精确授权 fence_legacy_terminal_lease/目标 Run"
                )
            target = self._store.get_run(target_run_id)
            target_work = self._store.get_work(target.work_id)
            recovery = self._store.get_run(recovery_run_id)
            recovery_lease = self._store.get_lease(recovery_run_id)
            recovery_work = self._store.get_work(recovery.work_id)
            if target_work.read_only or not is_canonical_decision_id(target_work.authorization_ref):
                raise ContinuityExecutionError("目标 Work 必须绑定 canonical immutable Decision")
            original, original_sha256 = decisions.get_decision_with_sha256(
                target_work.authorization_ref
            )
            if target_work.authorization_ref == decision_id:
                raise ContinuityExecutionError("围栏 Decision 不得复用目标 Work 的原授权链")
            if original.change_id == decision.change_id:
                raise ContinuityExecutionError("围栏 CHG 必须独立于目标 Work 的原 CHG")
            if target_work.subject_project_id != recovery_work.subject_project_id:
                raise ContinuityExecutionError("围栏目标与恢复 Work 不属于同一项目")
            if decision.project_id != recovery_work.subject_project_id:
                raise ContinuityExecutionError("Decision 项目与恢复 Work 不一致")
            if recovery_work.authorization_ref != decision_id:
                raise ContinuityExecutionError("恢复 Work 未绑定指定 Decision")
            approved = self._normalize_paths(decision.approved_files)
            if not authority_paths_covered((runtime_target_path,), approved):
                raise ContinuityExecutionError("Decision 未覆盖 canonical continuity.db")
            return self._store.fence_legacy_terminal_lease(
                target_run_id=target_run_id,
                expected_run_state=expected_run_state,
                expected_run_version=expected_run_version,
                expected_lease_version=expected_lease_version,
                expected_terminal_evidence_kind=expected_terminal_evidence_kind,
                expected_event_set_sha256=expected_event_set_sha256,
                expected_checkpoint_set_sha256=expected_checkpoint_set_sha256,
                recovery_run_id=recovery_run_id,
                expected_recovery_run_version=recovery.version,
                expected_recovery_lease_version=recovery_lease.version,
                recovery_work_id=recovery_work.work_id,
                expected_recovery_work_version=recovery_work.version,
                expected_recovery_work_scope_hash=self._store.authority_paths_hash(
                    recovery_work.scope_paths
                ),
                expected_recovery_owned_paths_hash=self._store.authority_paths_hash(
                    recovery.owned_paths
                ),
                recovery_owner_id=recovery_owner_id,
                recovery_lease_token=recovery_lease_token,
                decision_id=decision_id,
                decision_sha256=decision_sha256,
                decision_change_id=decision.change_id,
                decision_project_id=decision.project_id,
                decision_approved_paths=approved,
                runtime_target_path=runtime_target_path,
                reason=normalized_reason,
                idempotency_key=idempotency_key,
                original_decision_id=target_work.authorization_ref,
                original_decision_sha256=original_sha256,
            )
        except (ContinuityStoreError, DecisionError) as error:
            raise ContinuityExecutionError(str(error)) from error

    def get_run(self, run_id: str) -> RunItem:
        """Return one Run for CLI-side physical Git verification."""
        try:
            return self._store.get_run(run_id)
        except ContinuityStoreError as error:
            raise ContinuityExecutionError(str(error)) from error

    @staticmethod
    def _require_active_lease(
        lease: LeaseItem, owner_id: str, lease_token: str, now: datetime
    ) -> None:
        expires_at = ContinuityExecutionService._lease_expiry(lease, "lease")
        if lease.owner_id != owner_id or lease.lease_token != lease_token:
            raise ContinuityExecutionError(
                "lease ownership 不匹配（租约可能已被移交或回收，你持有的口令已失效）："
                f"Run {lease.run_id} 当前持有者 {lease.owner_id}，租约到 {ContinuityStore.local_time_text(lease.expires_at)}（本机时间）"
            )
        if expires_at <= now:
            raise ContinuityExecutionError("lease 已过期")

    @staticmethod
    def _lease_expiry(lease: LeaseItem, label: str) -> datetime:
        try:
            expires_at = datetime.fromisoformat(lease.expires_at)
        except ValueError as error:
            raise ContinuityExecutionError(f"{label} 时间戳非法") from error
        if expires_at.tzinfo is None:
            raise ContinuityExecutionError(f"{label} 时间戳必须包含时区")
        return expires_at.astimezone(UTC)

    def _utc_now(self) -> datetime:
        value = self._now()
        if value.tzinfo is None:
            raise ContinuityExecutionError("now 必须是带时区时间")
        return value.astimezone(UTC)

    def _reject_existing_active_run(self, work_id: str, run_id: str) -> None:
        for candidate in self._store.list_runs(work_id):
            if candidate.run_id == run_id:
                raise ContinuityExecutionError("Run 已存在；精确重放必须使用原 idempotency_key")
            try:
                lease = self._store.get_lease(candidate.run_id)
                holder = (
                    f"：Run {candidate.run_id} 正由 {lease.owner_id} 持有，租约到 "
                    f"{ContinuityStore.local_time_text(lease.expires_at)}（本机时间）；"
                    "请等对方交接（pm handoff），或租约过期后再回收（continuity run reclaim）"
                )
            except ContinuityStoreError:
                holder = f"：Run {candidate.run_id}"
            raise ContinuityExecutionError("Work 已有非终态 Run" + holder)

    def _control_root_run_refusal(self, work_id: str, owned: tuple[str, ...], recovery_change_id: str) -> str:
        """Why a Run may not use the control root as its worktree; empty only for a recovery Run under a recovery Decision.

        The store binds the recovery Run of every administrative settlement to the control-root main worktree, so a recovery Run
        that could only live on an isolated station would deadlock the ledger (an expired Run could never be settled).  The
        exception is narrow and checked here, not trusted from the caller: the Work is a write Work bound to an unconditionally
        approved Decision that carries a recovery ``runtime_capability``, that Decision's CHG is the one the caller names, and
        the Decision, the Work scope and the Run's owned paths all cover the canonical ``continuity.db`` it exists to repair.
        """

        if not recovery_change_id:
            return CONTROL_ROOT_RUN_REFUSAL
        problem = self._control_root_recovery_problem(work_id, owned, recovery_change_id)
        return f"{CONTROL_ROOT_RUN_REFUSAL}。本次恢复 Run 不符合例外条件：{problem}" if problem else ""

    def _control_root_recovery_problem(self, work_id: str, owned: tuple[str, ...], recovery_change_id: str) -> str:
        if not is_canonical_runtime_change_id(recovery_change_id):
            return f"恢复变更单编号 {recovery_change_id!r} 不是规范的 CHG 编号"
        try:
            work = self._store.get_work(work_id)
            target = self._store.runtime_target_path()
        except ContinuityStoreError as error:
            return str(error)
        if work.read_only:
            return "恢复 Work 必须是写入型 Work"
        if not is_canonical_decision_id(work.authorization_ref):
            return "恢复 Work 必须绑定 canonical immutable Decision"
        try:
            decision = DecisionService(self._root).get_decision(work.authorization_ref)
        except DecisionError as error:
            return str(error)
        capability = decision.runtime_capability
        if decision.decision_conclusion != "approved" or decision.conditions:
            return "恢复 Decision 必须是无条件 approved"
        if capability is None or not RECOVERY_RUN_ACTIONS.intersection(capability.allowed_runtime_actions):
            return "恢复 Decision 未声明任何恢复类 runtime_capability"
        if decision.change_id != recovery_change_id:
            return f"恢复 Decision 的 CHG 是 {decision.change_id}，与 --recovery-change {recovery_change_id} 不一致"
        if decision.project_id != work.subject_project_id:
            return "恢复 Decision 与恢复 Work 不属于同一项目"
        try:
            approved = self._normalize_paths(decision.approved_files)
            scope = self._normalize_paths(list(work.scope_paths))
        except ContinuityExecutionError as error:
            return str(error)
        for label, paths in (("Decision approved_files", approved), ("Work scope", scope)):
            if not authority_paths_covered((target,), paths):
                return f"{label} 未覆盖 canonical {target}"
        if set(owned) != {target}:
            return f"控制根上的恢复 Run 的 owned_paths 只能是 {target}（现在是 {', '.join(owned)}）"
        return self._recovery_authority_problem(work, decision, capability)

    def _recovery_authority_problem(
        self, work: WorkItem, decision: DecisionPackageDTO, capability: RuntimeDecisionCapability
    ) -> str:
        """The recovery Decision and every Decision it settles are committed and clean, a named target is still open, and no recovery Run is live.

        An approval is for one recovery, not a standing permission to open Runs in the control root: once every named target has been
        settled (or fenced, or adjudicated) no further recovery Run may start, and one recovery Work has one live Run at a time.
        """

        originals: set[str] = set()
        still_open = False
        try:
            for action in sorted(RECOVERY_RUN_ACTIONS.intersection(capability.allowed_runtime_actions), key=str):
                if action is RuntimeDecisionAction.ADJUDICATE_BLOCKED_WORK:
                    for work_id in capability.target_work_ids:
                        target_work = self._store.get_work(work_id)
                        originals.add(target_work.authorization_ref)
                        still_open = still_open or target_work.state is WorkState.BLOCKED
                    continue
                for run_id in capability.target_run_ids:
                    target_run = self._store.get_run(run_id)
                    originals.add(self._store.get_work(target_run.work_id).authorization_ref)
                    terminal = target_run.state in _TERMINAL_RUN_STATES
                    if action is RuntimeDecisionAction.SETTLE_EXPIRED_RUN:
                        still_open = still_open or not terminal
                    else:
                        done = self._store.aggregate_has_event("run", run_id, _RECOVERY_DONE_EVENT[action])
                        still_open = still_open or (terminal and not done)
            for decision_id in (decision.decision_id, *sorted(originals)):
                if not is_canonical_decision_id(decision_id):
                    return f"Decision {decision_id!r} 不是 canonical Decision"
                issues = self._store.decision_git_binding_issues(decision_id)
                if issues:
                    return issues[0]
            live = self._store.list_runs(work.work_id)
        except ContinuityStoreError as error:
            return str(error)
        if not still_open:
            return "Decision 点名的目标已处理完毕或不处于可恢复状态，不能再为它开恢复 Run"
        if live:
            return f"该恢复 Work 已有未终态 Run {live[0].run_id}；同一恢复 Work 同时只许一个"
        return ""

    @staticmethod
    def _normalize_paths(paths: list[str], *, allow_empty: bool = False) -> tuple[str, ...]:
        result: list[str] = []
        seen: set[tuple[str, ...]] = set()
        for raw in paths:
            text = str(raw).replace("\\", "/")
            raw_segments = text.split("/")
            path = PurePosixPath(text)
            if (
                path.is_absolute()
                or any(part in {".", ".."} for part in raw_segments)
                or str(path) in {"", "."}
                or any(part != part.rstrip(" .") for part in path.parts)
            ):
                raise ContinuityExecutionError(f"非法 path: {raw}")
            normalized = path.as_posix()
            key = authority_path_parts(normalized)
            if key not in seen:
                seen.add(key)
                result.append(normalized)
        if not result and not allow_empty:
            raise ContinuityExecutionError("paths 不能为空")
        return tuple(result)

