"""Read a work order by its approved request, and receive one external candidate."""

from __future__ import annotations

from auto_pm.contracts.continuity import RunItem, RunState, WorkItem, WorkState
from auto_pm.contracts.mission import Mission, MissionState
from auto_pm.contracts.pm_facade import PlanningScopeCard
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError


class DeskStore(ContinuityStore):
    def approved_order(self, project_id: str, request_id: str) -> tuple[PlanningScopeCard, Mission, WorkItem]:
        with self._read_connection() as conn:
            row = conn.execute(
                "SELECT b.plan_hash,b.change_id,b.decision_id,d.subject_project_id FROM planning_draft_decision_bindings b "
                "JOIN planning_drafts d ON d.request_id=b.request_id WHERE b.request_id=?", (request_id,),
            ).fetchone()
            if row is None or row["subject_project_id"] != project_id:
                raise ContinuityStoreError("本工程没有这张已批准的工单")
            revision = conn.execute(
                "SELECT * FROM planning_scope_cards WHERE request_id=? ORDER BY revision DESC LIMIT 1", (request_id,)
            ).fetchone()
            if revision is None or revision["plan_hash"] != row["plan_hash"]:
                raise ContinuityStoreError("原范围卡与批准记录版本不一致")
            card = self._submitted_planning_scope_card(conn, revision, latest_revision=revision["revision"]).card
            mission_id = self._planning_mission_id(request_id, row["decision_id"], row["change_id"], row["plan_hash"])
            mission = self._get_mission(conn, mission_id)
            works = conn.execute("SELECT work_id FROM work_items WHERE authorization_ref=? AND subject_project_id=? "
                                 "AND work_id LIKE 'WORK-MSN-%'", (row["decision_id"], project_id)).fetchall()
            if len(works) != 1:
                raise ContinuityStoreError("已批准工单缺少唯一的授权 Work")
            return card, mission, self._get_work(conn, works[0][0])

    def release_unclaimed_focus(self, mission: Mission, *, evidence: str) -> bool:
        """An owner may choose another unstarted order; no Run or checkpoint exists to park."""
        with self._transaction() as conn:
            current = self._get_mission(conn, mission.mission_id)
            if (current.version != mission.version or current.state != MissionState.ACTIVE
                    or not current.root_work_id or not current.authority.routing.allowed_providers):
                raise ContinuityStoreError("原焦点已变化，请刷新")
            if conn.execute("SELECT 1 FROM run_items WHERE work_id=? LIMIT 1", (current.root_work_id,)).fetchone():
                return False
            if self._event_by_key(conn, self._execution_intent_key("desk:" + current.mission_id)):
                raise ContinuityStoreError("原工单的领取尚未收妥，须先沿原单恢复")
            now = self._utc_now().isoformat()
            conn.execute("UPDATE mission_items SET state=?,version=version+1,updated_at=? WHERE mission_id=?",
                         (MissionState.AWAITING_APPROVAL.value, now, current.mission_id))
            self._append_event(conn, current.mission_id, "DESK_FOCUS_RETURNED", {
                "expected_version": current.version, "work_id": current.root_work_id, "evidence": evidence,
            }, f"desk-return-focus:{current.mission_id}:v{current.version}", now, aggregate_type="mission")
            return True

    def receive_manual_action(self, mission: Mission, run: RunItem, *, owner: str, token: str, submit: bool) -> RunItem:
        """Manual receipt or submission. Neither event attests an external process start or a passed check."""
        source, destination = (RunState.RUNNING, RunState.VERIFYING) if submit else (RunState.READY, RunState.RUNNING)
        with self._transaction() as conn:
            current_mission = self._get_mission(conn, mission.mission_id)
            current = self._get_run(conn, run.run_id)
            work = self._get_work(conn, current.work_id)
            actor = self._require_desk_actor(conn, current_mission, work)
            self._require_lease_in_tx(conn, run_id=run.run_id, owner_id=owner, lease_token=token, expected_epoch=None)
            if (current_mission.state != MissionState.ACTIVE or current_mission.root_work_id != work.work_id
                    or current_mission.authority.decision_id != work.authorization_ref or owner != current.executor_id
                    or current.adapter != "manual" or owner != "manual:" + actor
                    or actor not in current_mission.authority.routing.allowed_providers):
                raise ContinuityStoreError("当前工位、租约与授权主办不匹配")
            if current.state == destination:
                return current
            if current.state != source or current.version != run.version:
                raise ContinuityStoreError("该工单当前不能领取或交件")
            now = self._utc_now().isoformat()
            # A failed desk preparation must not start Work. Use the original Work event
            # and key in the transaction that actually moves this Run to RUNNING.
            if not submit and work.state is WorkState.READY:
                work = self._transition_work_in_tx(
                    conn, work.work_id, work.version, WorkState.IN_PROGRESS, work.authorization_ref,
                    f"pm-execute:{mission.mission_id}:work-v{work.version}", now,
                )
            if not submit and work.state is not WorkState.IN_PROGRESS:
                raise ContinuityStoreError("原 Work 不在可执行状态")
            conn.execute("UPDATE run_items SET state=?,version=version+1,updated_at=? WHERE run_id=?",
                         (destination.value, now, run.run_id))
            event = "DESK_CANDIDATE_SUBMITTED" if submit else "DESK_WORK_ORDER_CLAIMED"
            self._append_event(conn, run.run_id, event, {
                "mission_id": mission.mission_id, "work_id": work.work_id, "owner": owner,
                "declared_dirty_paths": current.declared_dirty_paths,
            }, f"desk:{event}:{run.run_id}:v{run.version}", now, aggregate_type="run")
            return self._get_run(conn, run.run_id)
