"""Owner-issued local provider credentials for the enrolled studio's manual work orders."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
from collections.abc import Callable
from pathlib import Path

from auto_pm.application.core.agent_registry import (
    AgentRegistryStore,
    name_problem,
    registered_roster,
    use_ledger_roster,
)
from auto_pm.application.core.agent_worktree_service import (
    BUILTIN_ROSTER,
    _caller_agent_from_roster,
)
from auto_pm.application.core.approval_proof_service import ApprovalProof, ApprovalProofService
from auto_pm.application.core.studio_state_service import require_owner_session
from auto_pm.contracts.continuity import WorkItem
from auto_pm.infrastructure.continuity_store import ContinuityStore


class DeskAccessError(RuntimeError):
    """The session, approved grant, or local credential cannot establish permission."""


def owner_proof(root: Path, *, pin: str, purpose: str, subject: str) -> ApprovalProof:
    require_owner_session()
    service = ApprovalProofService(root)
    owner = service.committed_studio_owner()
    proof = service.attest(pin, purpose=purpose, subject=subject)
    if proof.key_id != owner.key_id or service.committed_studio_owner() != owner:
        raise DeskAccessError("须由当前登记的工作室负责人本人操作")
    return proof


class DeskCredentialStore(ContinuityStore):
    def issue_to_file(self, provider: str, *, pin: str, destination: Path) -> None:
        root = self.workspace_root
        if provider not in {**BUILTIN_ROSTER, **registered_roster(root)}:
            raise DeskAccessError("须先登记该主办 Agent")
        proof = owner_proof(root, pin=pin, purpose="desk-credential", subject=provider)
        # Only write to a fresh, user-selected file outside any project or repository.
        dest = destination.expanduser()
        if not dest.is_absolute() or dest.parent.resolve() != dest.parent or dest.is_relative_to(root):
            raise DeskAccessError("请选择工程外的绝对路径用于本机私密凭据文件")
        if any(os.path.lexists(parent / ".git") for parent in dest.parents):
            raise DeskAccessError("凭据文件不得写进 Git 工作区")
        secret = secrets.token_urlsafe(36)
        digest = hashlib.sha256(secret.encode("ascii")).hexdigest()
        descriptor = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="ascii") as handle:
                handle.write(secret)
                handle.flush()
                os.fsync(handle.fileno())
            with self._transaction() as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS desk_provider_credentials("
                             "provider TEXT PRIMARY KEY, digest TEXT NOT NULL, owner_key TEXT NOT NULL)")
                conn.execute("INSERT OR REPLACE INTO desk_provider_credentials VALUES (?,?,?)",
                             (provider, digest, proof.key_id))
                self._append_event(conn, provider, "DESK_CREDENTIAL_ISSUED", {
                    "provider": provider, "owner_key": proof.key_id, "approval": proof.evidence_ref,
                }, "desk-access:" + secrets.token_hex(16), self._utc_now().isoformat(), aggregate_type="agent_registry")
        except BaseException:
            dest.unlink(missing_ok=True)
            raise

    def session(self, *, expected_provider: str = "") -> tuple[str, str]:
        use_ledger_roster(self.workspace_root)
        with self._read_connection() as conn:
            return self._session_in_connection(self.workspace_root, conn, expected_provider=expected_provider)

    @classmethod
    def _session_in_connection(cls, root: Path, conn: sqlite3.Connection, *, expected_provider: str = "") -> tuple[str, str]:
        """Use the validated snapshot or the writer's own transaction for both registration and credential."""
        registered = AgentRegistryStore._list_in_connection(conn)
        roster = set(BUILTIN_ROSTER) | {item.name for item in registered if not name_problem(item.name)}
        actor = _caller_agent_from_roster(roster)
        if actor not in roster or (expected_provider and actor != expected_provider):
            raise DeskAccessError("会话身份未登记、相互冲突或与主办不符")
        # Never return a credential in the JSON protocol, as a command argument, or in a log.
        secret = os.environ.get("AUTO_PM_DESK_CREDENTIAL", "")
        credential_file = os.environ.get("AUTO_PM_DESK_CREDENTIAL_FILE", "")
        if not secret and credential_file:
            try:
                path = Path(credential_file)
                if path.is_symlink() or not path.is_file() or path.stat().st_size > 256:
                    raise DeskAccessError("无效的本机 Agent 凭据文件")
                secret = path.read_text(encoding="ascii").strip()
            except (OSError, UnicodeError) as error:
                raise DeskAccessError("无法读取本机 Agent 凭据文件") from error
        if not secret or len(secret) > 256 or not secret.isascii():
            raise DeskAccessError("缺少该工作室签发的主办访问凭据")
        owner = ApprovalProofService(root).committed_studio_owner()
        row = None
        if cls._table_exists(conn, "desk_provider_credentials"):
            row = conn.execute("SELECT digest,owner_key FROM desk_provider_credentials WHERE provider=?",
                               (actor,)).fetchone()
        digest = hashlib.sha256(secret.encode("ascii")).hexdigest()
        if row is None or row["owner_key"] != owner.key_id or not hmac.compare_digest(digest, row["digest"]):
            raise DeskAccessError("主办访问凭据无效或已轮换")
        return actor, secret


def order_run_id(mission_id: str) -> str:
    digest = hashlib.sha256(mission_id.encode("utf-8")).hexdigest().upper()
    return f"RUN-DESK-{digest[:24]}"


def validate_work_order(store: ContinuityStore, mission, work, actor: str, *, check_dependencies: bool = True):
    _validate_work_order(store.get_work, mission, work, actor, check_dependencies=check_dependencies)


def _validate_work_order(get_work: Callable[[str], WorkItem], mission, work, actor: str, *, check_dependencies: bool = True):
    from datetime import UTC, datetime

    from auto_pm.contracts.continuity import WorkState
    from auto_pm.contracts.mission import MissionState

    routing = mission.authority.routing
    if actor not in routing.allowed_providers:
        raise DeskAccessError("此工单没有授权当前主办")
    if (mission.subject_project_id != work.subject_project_id
            or mission.authority.decision_id != work.authorization_ref
            or mission.authority.scope_paths != work.scope_paths or work.read_only):
        raise DeskAccessError("工单主体、权限或可改范围与批准记录不符")
    now = datetime.now(UTC)
    if not mission.authority.valid_from <= now <= mission.authority.expires_at:
        raise DeskAccessError("工单授权已过期")
    if check_dependencies:
        if mission.state != MissionState.ACTIVE or mission.root_work_id != work.work_id:
            raise DeskAccessError("该工单尚未取得负责人指定的当前焦点")
        for dep_id in routing.prerequisite_work_ids:
            dep = get_work(dep_id)
            if dep.subject_project_id != mission.subject_project_id or dep.state != WorkState.CLOSED:
                raise DeskAccessError(f"前置 Work {dep_id} 尚未在本工程收口")
