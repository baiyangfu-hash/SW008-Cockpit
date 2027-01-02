"""Read-only explanations of the existing Git approval policy. Never an authorization source."""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import NamedTuple

from auto_pm.application.core.approval_proof_service import (
    NATIVE_UNENROLLED,
    REGISTRY_RELATIVE_PATH,
    UNVERIFIED_SOURCE,
    ApprovalProofError,
    ApprovalProofService,
    ApproverKey,
)
from auto_pm.application.core.personal_project import REGISTRY, personal_project_mapping
from auto_pm.application.core.studio_state_service import _committed_roster
from auto_pm.application.core.workspace_context_service import WorkspaceContextService
from auto_pm.contracts.planning_workflow import HumanProofReadiness
from auto_pm.infrastructure.control_root_guard import (
    clean_git_environment,
    require_control_root,
    require_safe_workspace_path,
)
from auto_pm.infrastructure.git_timeout import run_git_bounded


class Registration(NamedTuple):
    kind: str
    message: str
    detail: str = ""
    commit_target: str = ""  # Display only, taken from the inspected path.


_INDEX_WARNING = "暂存登记与工作区不一致或无法核验，请先核对将提交的负责人和编号。"
_HEAD_UNAVAILABLE = Registration("damaged", "无法核验原 Git 提交，请核对原登记，勿覆盖。")


def _head_object_missing(service: ApprovalProofService) -> bool:
    """Explain only an explicit missing object for a stable HEAD in this primary checkout."""
    flags = ("--no-optional-locks", "--no-lazy-fetch", "--no-replace-objects")
    resolve = (*flags, "rev-parse", "--verify", "--quiet", "HEAD")
    try:
        root = require_control_root(service._root)
        depth = service._git(*flags, "rev-parse", "--is-shallow-repository")
        if depth.returncode or depth.stderr or depth.stdout != b"false\n":
            return False
        head = service._git(*resolve)
        if head.returncode or head.stderr or not re.fullmatch(rb"[0-9a-f]{40}(?:[0-9a-f]{24})?\n", head.stdout):
            return False
        # Batch mode positively identifies the missing object without parsing localized errors.
        check = run_git_bounded(
            ["git", "-C", str(root), *flags, "cat-file", "--batch-check"],
            input=head.stdout, capture_output=True, check=False, env=clean_git_environment(),
            where=root, default_timeout=5, error_cls=ApprovalProofError,
        )
        if check.returncode or check.stderr or check.stdout != head.stdout[:-1] + b" missing\n":
            return False
        current = service._git(*resolve)
        return not current.returncode and not current.stderr and current.stdout == head.stdout
    except _READ_ERRORS:
        return False


def _initial_branch(service: ApprovalProofService) -> bool:
    """Only an absent local branch with no other refs can be a first commit."""
    symbolic = service._git("symbolic-ref", "-q", "HEAD")
    ref = symbolic.stdout.decode("utf-8").removesuffix("\n")
    if symbolic.returncode or symbolic.stderr or not ref.startswith("refs/heads/"):
        return False
    valid = service._git("check-ref-format", ref)
    if valid.returncode or valid.stderr:
        return False
    exists = service._git("show-ref", "--verify", "--quiet", ref)
    refs = service._git("for-each-ref", "--count=1")
    return (
        exists.returncode == 1
        and not exists.stderr
        and not refs.returncode
        and not refs.stderr
        and not refs.stdout
    )


def _index_agrees(service: ApprovalProofService, content: bytes | None, *, committed: bool) -> bool:
    """Read only the exact stage-zero blob. Missing is OK before the first add."""
    try:
        staged = service._git("ls-files", "--stage", "-z", "--", service.registry_relative_path)
        if staged.returncode or staged.stderr:
            return False
        if not staged.stdout:
            return not committed
        header, _, name = staged.stdout.partition(b"\t")
        if content is None or name != service.registry_relative_path.encode() + b"\0":
            return False
        mode, oid, stage = header.split()
        if stage != b"0" or mode not in (b"100644", b"100755"):
            return False
        blob = service._git("cat-file", "blob", oid.decode("ascii"))
        return (
            not blob.returncode
            and not blob.stderr
            and blob.stdout.replace(b"\r\n", b"\n") == content.replace(b"\r\n", b"\n")
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return False


def inspect_registration(
    service: ApprovalProofService, keys: list[ApproverKey] | None, problem: str, enclosing: bool
) -> Registration:
    """Reuse the original enrollment checks. Names and key IDs stay in the enrollment dialog."""
    root = service._root
    if enclosing:
        return Registration("blocked", "上级工作空间管理批准登记，请回原控制根核对。")
    if problem == UNVERIFIED_SOURCE:
        if _head_object_missing(service):
            return _HEAD_UNAVAILABLE
        return Registration("blocked", UNVERIFIED_SOURCE)
    if keys:
        try:
            owner = service.committed_studio_owner()
        except ApprovalProofError:
            return Registration(
                "ambiguous", "无法唯一核实负责人。请核对原登记中的 studio_owner_key_id。"
            )
        active = f"已生效负责人 {owner.approver} · key ID {owner.key_id}"
        try:
            path = require_safe_workspace_path(root, service.registry_path, label="批准登记")
            raw = path.read_bytes() if path.is_file() and path.stat().st_nlink == 1 else None
            if not _index_agrees(service, raw, committed=True):
                return Registration(
                    "changed",
                    active + "。仍按原登记核验，新口令尚未生效。" + _INDEX_WARNING,
                    "index",
                )
            if raw is not None and service._decode(raw.decode("utf-8"), service._origin()) == keys:
                head = service._git("show", f"HEAD:{service.registry_relative_path}")
                if (
                    not head.returncode
                    and not head.stderr
                    and json.loads(head.stdout) == json.loads(raw)
                ):
                    return Registration("ready", active)
        except (OSError, RuntimeError, ValueError):
            pass
        return Registration(
            "changed",
            active
            + "。工作区登记有变化或不可读，仍按原登记核验。新口令尚未生效，请核对负责人编号。",
        )

    path = require_safe_workspace_path(root, service.registry_path, label="批准登记")
    head = service._git("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    if head.returncode or head.stderr:
        if head.returncode != 1 or head.stderr or not _initial_branch(service):
            return _HEAD_UNAVAILABLE
    else:
        listed = service._git("ls-tree", "--name-only", "HEAD", "--", service.registry_relative_path)
        if listed.returncode or listed.stderr or listed.stdout.strip():
            return Registration(
                "damaged", "已提交登记损坏或不可读，请按原治理流程核对，勿覆盖登记。"
            )
    unknown = Registration("blocked", "批准登记历史不完整或无法核验，请本人核对原提交，勿覆盖。")
    # Missing history cannot establish first enrollment, even when the worktree looks valid.
    try:
        shallow = service._git("rev-parse", "--is-shallow-repository")
        if shallow.returncode or shallow.stderr or shallow.stdout.strip() != b"false":
            return unknown
        history = service._git(
            "rev-list", "-n", "1", "--all", "--reflog", "--", service.registry_relative_path
        )
    except _READ_ERRORS:
        return unknown
    if history.returncode or history.stderr:
        return Registration("blocked", "原登记历史无法核验，请按原治理流程核对，勿重新登记。")
    if history.stdout.strip():
        return Registration(
            "blocked", "历史中有登记，当前 HEAD 缺失。请核对原登记，勿覆盖。", "missing"
        )
    if os.path.lexists(path):
        if not path.is_file() or path.stat().st_nlink != 1:
            return Registration("blocked", "登记路径异常，请核对原登记。")
        try:
            raw = path.read_bytes()
            if not _index_agrees(service, raw, committed=False):
                return Registration("blocked", _INDEX_WARNING, "index")
            content = raw.decode("utf-8")
            working = service._decode(content, service._origin())
            data = json.loads(content)
        except (ApprovalProofError, ValueError, OSError):
            return Registration("damaged", "工作区登记损坏或不可读，请核对原登记，勿覆盖。")
        if (
            len(working) != 1
            or data.get("studio_owner_key_id", working[0].key_id) != working[0].key_id
        ):
            return Registration(
                "ambiguous", "登记尚未提交，须先核对负责人归属和 studio_owner_key_id。"
            )
        return Registration(
            "pending", f"待本人提交 · {working[0].approver} · key ID {working[0].key_id}",
            commit_target=path.relative_to(root).as_posix(),
        )
    if not _index_agrees(service, None, committed=False):
        return Registration("blocked", _INDEX_WARNING, "index")
    if problem and (problem != NATIVE_UNENROLLED or not service._origin()):
        return Registration("blocked", "无法核实原登记或暂存区，请按原治理流程核对。")
    return Registration(
        "first", "尚未登记本人口令。首次登记只写工作区文件，提交后才生效。",
        commit_target=path.relative_to(root).as_posix(),
    )


_READ_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)


class _Snapshot(NamedTuple):
    """Local comparison only. Never serialize Git IDs or file metadata."""

    revision: bytes
    shallow: bool
    history: bytes
    head: bool
    staged: bytes
    working: tuple[int, ...] | None


def _registration_snapshot(service: ApprovalProofService) -> _Snapshot:
    def git(*args: str) -> bytes:
        result = service._git(*args)
        if result.returncode or result.stderr:
            raise ValueError("Git metadata unavailable")
        return result.stdout.strip()

    depth = git("rev-parse", "--is-shallow-repository")
    if depth not in (b"true", b"false"):
        raise ValueError("Unknown history depth")
    if depth == b"true":
        rel = REGISTRY_RELATIVE_PATH
        path = require_safe_workspace_path(service._root, service._root / rel, label="批准登记")
    else:
        rel = service.registry_relative_path
        path = require_safe_workspace_path(service._root, service.registry_path, label="批准登记")
    ref = service._git("rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    if ref.stderr or (ref.returncode and (ref.returncode != 1 or not _initial_branch(service))):
        raise ValueError("Unknown HEAD")
    revision = ref.stdout.strip()
    head = bool(revision and git("ls-tree", "--name-only", revision.decode("ascii"), "--", rel))
    history = b"" if head else git("rev-list", "-1", "--all", "--reflog", "--", rel)
    index = git("ls-files", "--stage", "-z", "--", rel)
    if index:
        header, _, name = index.partition(b"\t")
        mode, _, stage = header.split()
        if name != rel.encode() + b"\0" or stage != b"0" or mode not in (b"100644", b"100755"):
            raise ValueError("Index entry cannot be verified")
    try:
        stat = path.stat()
    except FileNotFoundError:
        working = None
    else:
        if not path.is_file() or stat.st_nlink != 1:
            raise ValueError("Unexpected registry file")
        working = (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
    return _Snapshot(revision, depth == b"true", history, head, index, working)


def _source_label(policy: HumanProofReadiness, registration: str) -> str:
    """Describe the original policy only. This is never a decision to permit an action."""
    if policy.status == "PIN_REQUIRED" and policy.issue is None and registration == "head_present":
        return "committed_head"
    return "unverified"


def registration_diagnostic(service: ApprovalProofService, selected: Path) -> dict[str, object]:
    """Redacted evidence for status only. Read neither working nor staged file contents."""
    view: dict[str, object] = {
        "schema_version": "approval-registration-diagnostic.v1",
        "source_rule": "HEAD:" + REGISTRY_RELATIVE_PATH,
        "state": "unverified",
        "issue": None,
        "source": "unverified",
        "registration": "unverified",
        "observation": "unavailable",
        "head_present": None,
        "index_present": None,
        "working_present": None,
    }
    try:
        root = service._root
        if selected.resolve(strict=True) != root:
            view["observation"] = "root_mismatch"
            return view
        if not (root / ".git").exists():
            view["observation"] = "not_git_root"
            return view
        top = service._git("rev-parse", "--show-toplevel")
        if top.returncode or top.stderr or not top.stdout.strip():
            return view
        if Path(os.fsdecode(top.stdout.rstrip(b"\r\n"))).resolve(strict=True) != root:
            view["observation"] = "root_mismatch"
            return view
        before = _registration_snapshot(service)
        policy = service.cockpit_readiness(detailed=False)
        if before != _registration_snapshot(service):
            view["observation"] = "changed_during_read"
            return view
    except _READ_ERRORS:
        return view

    registration = "not_seen"
    if before.shallow:
        registration = "unverified"
    elif before.head:
        registration = "head_present"
    elif before.history:
        registration = "history_missing"
    elif before.staged:
        registration = "staged_uncommitted"
    elif before.working:
        registration = "working_only"
    view.update(
        state={
            "PIN_REQUIRED": "enforced",
            "LEGACY_CONFIRMATION": "not_enabled",
            "BLOCKED": "suspended",
        }[policy.status],
        issue=policy.issue,
        observation="shallow" if before.shallow else "stable",
        source=_source_label(policy, registration),
        registration=registration,
        head_present=before.head,
        index_present=bool(before.staged),
        working_present=before.working is not None,
    )
    return view


def _scope(root: Path) -> str:
    """Registration is distinct from an approver and from a running studio."""
    try:
        if os.path.lexists(root / REGISTRY):
            roster = _committed_roster(root, require_clean=True)
            if roster and WorkspaceContextService(str(root)).registered_project_ids(
                registry_text=roster
            ):
                return "团队受管工程，请按原团队流程核对。"
        elif personal_project_mapping(root) is not None:
            return "个人工程已登记。"
    except _READ_ERRORS:
        return "工程归属待核，请本人核对原控制根和工程名册。"
    return "请本人核对原控制根和工程登记。"


def _missing_history(service: ApprovalProofService) -> str:
    # A path in another ref, a deletion or an invalid blob is not proof of a valid past policy.
    path = service.registry_relative_path
    previous = service._git(
        "log",
        "--no-show-signature",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--format=%H",
        "-1",
        "--diff-filter=AM",
        "--first-parent",
        "HEAD",
        "--",
        path,
    )
    if not previous.returncode and not previous.stderr and previous.stdout.strip():
        content = service._git("show", previous.stdout.decode("ascii").strip() + ":" + path)
        if not content.returncode and not content.stderr:
            service._decode(content.stdout.decode("utf-8"), service._origin())
            return "原批准登记曾有效提交，当前 HEAD 缺失。请本人核对原提交，勿覆盖。"
    return "历史中有批准登记，当前 HEAD 缺失，原有效性待核。请本人核对原提交，勿覆盖。"


def _explain(service: ApprovalProofService, item: Registration) -> str:
    if item.kind == "ready":
        return "已提交的批准登记有效，审批须由本人输入口令。"
    if item.kind == "changed":
        note = _INDEX_WARNING if item.detail == "index" else "工作区登记有变化或不可读。"
        return "仍按原 HEAD 的批准登记核验本人。" + note
    if item.detail == "missing":
        return _missing_history(service)
    if item.kind in ("first", "pending"):
        if item.kind == "pending":
            return "工作区有未提交的批准登记，本地历史未见生效记录。请本人在原控制根核对 approvers.json 和暂存区，勿覆盖。"
        if service._origin():
            return "个人工程尚未登记。请本人在原控制根完成首次登记并提交，提交前审批暂停。"
        return "本地未见生效的批准登记，主办领单仍须核验负责人和凭据。"
    # Only fixed messages are shared. Never expose names, key IDs, verifiers or raw Git errors.
    return item.message


def policy_guidance(
    service: ApprovalProofService, keys: list[ApproverKey] | None, problem: str, enclosing: bool
) -> str:
    """Explain the existing verdict without granting enrollment, operation or approval."""
    boundary = "营业状态请另查，Agent 开工须另有本工程的明确工单批准。"
    if enclosing:
        return "审批暂不可用。请本人在原控制根核查上级工程的审批规则。" + boundary
    root = service._root
    if not (root / ".git").exists() and not problem and keys is None:
        return "普通目录可先只读体检和保存草稿。" + boundary
    prefix = "审批暂不可用。" if problem else ""
    try:
        result = inspect_registration(service, keys, problem, enclosing)
        explanation = _explain(service, result)
    except _READ_ERRORS:
        explanation = "批准登记无法核验，请本人核对原提交和暂存区，勿覆盖。"
    return _scope(root) + prefix + explanation + boundary
