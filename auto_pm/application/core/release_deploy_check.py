"""``release deploy <commit> --check-only`` and ``release status``: the read-only half of the one-command release (D-146, card 1).

Nothing here writes a file, a pointer, a manifest entry or the ledger.  The preflight answers one question: *may this commit be deployed
now?*  Every check says PASS, FAIL or UNVERIFIED (the check could not run here); the verdict is ``ok`` only when nothing failed **and**
nothing is unverified, so a missing input never reads as a pass.  What this card does **not** cover is listed in ``NOT_COVERED``
and printed with every report, so a green preflight is never mistaken for a complete one.

The release id is computed the way ``pmf_release_ops.sh build`` computes it: ``<pyproject version>-<first 7 hex of the commit>``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from auto_pm.application.core.gate_run_service import GROUPS
from auto_pm.application.core.release_consistency import check_release_consistency
from auto_pm.contracts.user_evidence import is_user_confirmation
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError
from auto_pm.infrastructure.ledger_binding import LedgerBindingError, read_ledger_binding
from auto_pm.infrastructure.process_probe import windows_command_lines

if TYPE_CHECKING:
    from auto_pm.application.core.release_ledger import DeployPlan
    from auto_pm.contracts.continuity import CheckpointItem


PROJECT_DIR = "01_Project自动化项目管理/Python自动化项目总库/02_在研项目/SW-2026-008_auto-pm_自动化项目管理工具"
CONTAINER = Path("00_Infrastructure") / "auto_pm"
EVIDENCE_PREFIX = "release-deploy-"  # the deploy writes <reports>/<prefix><release id>/receipt.json; ``release status`` reads the same name (D-188)
PASS, FAIL, UNVERIFIED = "PASS", "FAIL", "UNVERIFIED"
GIT_TIMEOUT_SECONDS = 30
EXACT_TREE_TIMEOUT_SECONDS = 120
MIN_FREE_BYTES = 2 * 1024**3
PROCESS_LIST_TIMEOUT_SECONDS = 30
BUSY_PROCESS_MARKERS = ("pytest", "boss_main", "main.py gui")
HEAVY_GATES_MARKER = Path(".auto-pm") / "reports" / "HEAVY_GATES_RUNNING"
# Part of the one-command release that later cards add; printed so a green preflight is not read as the whole safety net.
NOT_COVERED = (
    "四个项目的台账对账 0/0/0（卡3，需要账本）",
    "真实 pre-commit 钩子干跑（正式部署在切换前后各查一次）",
    "数据库副本上的事件链演练（卡4）",
    "用户确认引用与批准口令（真部署才需要，卡4）",
)

_VERSION = re.compile(r'^version\s*=\s*"([^"]+)"', re.MULTILINE)
_FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class Check:
    name: str
    status: str
    detail: str


@dataclass
class Preflight:
    commit: str = ""
    release_id: str = ""
    checks: list[Check] = field(default_factory=list)
    resume_from: str = ""
    active_release: str = ""
    resume_phase: str = ""
    resume_after_switch: bool = False
    resume_confirmation: str = ""
    resume_approver: str = ""
    resume_change_id: str = ""
    resume_backup: str = ""
    resume_older: str = ""

    def add(self, name: str, status: str, detail: str) -> None:
        self.checks.append(Check(name, status, detail))

    @property
    def ok(self) -> bool:
        return all(check.status == PASS for check in self.checks)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "commit": self.commit,
            "release_id": self.release_id,
            "resume_phase": self.resume_phase,
            "resume_after_switch": self.resume_after_switch,
            "resume_from": self.resume_from,
            "checks": [{"name": c.name, "status": c.status, "detail": c.detail} for c in self.checks],
            "not_covered": list(NOT_COVERED),
        }

    def render(self) -> list[str]:
        lines = [f"发布预检：提交 {self.commit[:12] or '?'} → 发布号 {self.release_id or '?'}：{'可以部署' if self.ok else '不能部署'}"]
        lines.extend(f"  [{c.status}] {c.name}：{c.detail}" for c in self.checks)
        lines.append("  本预检没覆盖：" + "；".join(NOT_COVERED))
        return lines


def _git(root: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["git", "-c", "core.fsmonitor=false", "-C", str(root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",  # lenient-decode: git 输出只用来判断和展示，坏字节不该让只读预检崩溃
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def _json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def release_id_for(root: Path, commit: str) -> str:
    """``<pyproject version>-<commit[:7]>``, the id ``pmf_release_ops.sh build`` gives the release; empty when the version cannot be read."""

    text = _git(root, "show", f"{commit}:{PROJECT_DIR}/pyproject.toml")
    found = _VERSION.search(text or "")
    return f"{found.group(1)}-{commit[:7]}" if found else ""


def _check_commit(root: Path, spec: str, report: Preflight) -> None:
    full = _git(root, "rev-parse", "--verify", "--quiet", f"{spec}^{{commit}}")
    if not full or not _FULL_SHA.match(full):
        report.add("提交存在", FAIL, f"{spec} 不是本仓库里的提交")
        return
    report.commit = full
    report.add("提交存在", PASS, full)
    parents = (_git(root, "rev-list", "--parents", "-n", "1", full) or "").split()[1:]
    report.add(
        "是合并提交", PASS if len(parents) >= 2 else FAIL,
        "合并提交" if len(parents) >= 2 else f"只有 {len(parents)} 个父提交；本仓库只用 Merge commit 合并，发布点必须是合并提交",
    )
    for branch in ("origin/main", "main"):
        if _git(root, "rev-parse", "--verify", "--quiet", f"{branch}^{{commit}}"):
            inside = subprocess.run(  # noqa: S603 - fixed argv, no shell
                ["git", "-C", str(root), "merge-base", "--is-ancestor", full, branch],
                capture_output=True, timeout=GIT_TIMEOUT_SECONDS, check=False,
            ).returncode == 0
            report.add("已在主线上", PASS if inside else FAIL, f"在 {branch} 上" if inside else f"不在 {branch} 上")
            return
    report.add("已在主线上", UNVERIFIED, "找不到 origin/main 或 main，没法判断")


def original_pointers(state: dict[str, Any]) -> dict[str, str] | None:
    keys = {"active_release.json": "original_active_sha256", "previous_release.json": "original_previous_sha256"}
    if not any(field in state for field in keys.values()):
        return None  # Older interrupted attempts can still establish their origin through a complete backup.
    return {slot: str(state.get(field, "")) for slot, field in keys.items()}


def check_release_slot(root: Path, report: Preflight, *, verify_trees: bool = True) -> None:
    """Read actual pointers and evidence. Status can omit the separate launcher/installed-code preflight."""
    root = Path(root)
    base = root / CONTAINER
    manifest = _json(base / "deployment_manifest.json")
    if manifest is None or not isinstance(manifest.get("releases"), dict):
        report.add("发布槽位", FAIL, "读不出 deployment_manifest.json，请核对控制根和清单")
        return
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", report.release_id):
        report.add("发布槽位", FAIL, "无法确认安全的发布号，请核对提交的 pyproject 版本")
        return
    entries = manifest["releases"]
    installed = entries.get(report.release_id)
    folder = base / "releases" / report.release_id
    evidence = root / ".auto-pm" / "reports" / f"{EVIDENCE_PREFIX}{report.release_id}"
    absent = report.release_id not in entries and not os.path.lexists(folder)
    if absent:
        if os.path.lexists(evidence / "receipt.json"):
            report.add("发布槽位", FAIL, "已有收据，但候选载荷或清单缺失，请对照原发布记录")
            return
        if not os.path.lexists(evidence / "state.json"):
            report.add("发布槽位", PASS, report.release_id)
            return
    elif not isinstance(installed, dict) or installed.get("source_commit") != report.commit or not folder.is_dir():
        report.add("发布槽位", FAIL, "候选目录、清单条目与提交不一致，请核对载荷及原构建记录")
        return
    try:
        _recover_release(root, report, evidence, installed)
    except (OSError, ValueError, RuntimeError) as exc:
        report.add("原发布证据", FAIL, f"无法核实 {report.release_id}：{exc}")
        return
    if verify_trees and not absent:
        good, detail = exact_tree_ok(base, report.release_id)
        report.add("已装候选逐文件校验", PASS if good else FAIL, detail)
        if not good:
            report.resume_phase = ""
            return
    report.add("发布槽位", PASS, f"{report.release_id} 已核对原发布记录（{report.resume_phase}）")


def _read_release_books(root: Path, plan: DeployPlan) -> tuple[str, str, CheckpointItem | None]:
    """Bind the original Work, Run, checkout and checkpoint to this specific approved release."""
    store = ContinuityStore(root)
    try:
        work, run = store.get_work(plan.work_id), store.find_run(plan.run_id)
        if (
            work.work_id != plan.work_id or work.subject_project_id != "SW-2026-008"
            or work.authorization_ref != plan.decision_id or work.owner != plan.owner
            or work.read_only or not set(plan.paths) <= set(work.scope_paths)
            or run is None or run.run_id != plan.run_id or run.work_id != plan.work_id
            or run.executor_id != plan.owner or not set(plan.paths) <= set(run.owned_paths)
            or Path(run.worktree_path).resolve() != plan.station.resolve()
        ):
            raise ValueError("原发布 Work/Run 的身份、授权、范围或工位不符，请核对原账目")
        checkpoint = store.latest_checkpoint(plan.run_id)
        if checkpoint is not None and (checkpoint.checkpoint_id != plan.checkpoint_id or checkpoint.run_id != plan.run_id):
            raise ValueError("原 Run 的检查点与本次发布不符")
        return str(work.state), str(run.state), checkpoint
    finally:
        store.close_read_snapshot()


def _recover_release(root: Path, report: Preflight, evidence: Path, installed: dict[str, Any] | None) -> None:
    from auto_pm.application.core import release_ops
    from auto_pm.application.core.release_ledger import (
        DeployPlan,
        original_checkpoint_checks,
        verify_receipt,
    )
    from auto_pm.domain.change.change_service import ChangeService

    state = _json(evidence / "state.json") or {}
    confirmation = state.get("confirmation")
    approval = state.get("approval_confirmation", confirmation)
    old, approver = state.get("old_release"), state.get("approver")
    change_id, decision_id = state.get("change_id"), state.get("decision_id")
    if (
        state.get("release") != report.release_id or state.get("commit") != report.commit
        or not isinstance(old, str) or not old or old == report.release_id
        or not isinstance(confirmation, str) or not is_user_confirmation(confirmation)
        or not isinstance(approval, str) or not is_user_confirmation(approval)
        or not isinstance(approver, str) or not approver.strip()
        or not isinstance(change_id, str) or not re.fullmatch(r"CHG-SCPT-\d{4}-\d+", change_id)
        or not isinstance(decision_id, str) or not re.fullmatch(r"DEC-\d{8}-D" + re.escape(report.commit[:7].upper()), decision_id)
    ):
        raise ValueError("原 state.json 中的发布、提交、变更单或用户批准信息不完整，请核对原证据目录")
    paths = tuple((CONTAINER / name).as_posix() for name in (
        "deployment_manifest.json", "active_release.json", "previous_release.json", f"releases/{report.release_id}"
    ))
    decision = _json(root / ".auto-pm" / "decisions" / f"{decision_id}.json") or {}
    if (
        decision.get("decision_id") != decision_id or decision.get("change_id") != change_id
        or decision.get("project_id") != "SW-2026-008" or decision.get("decision_conclusion") != "approved"
        or decision.get("approver") != approver or not isinstance(decision.get("approved_files"), list)
        or any(path not in decision["approved_files"] for path in paths)
    ):
        raise ValueError("原 Decision 与变更单、批准人或四个已授权发布路径不一致，请核对原批准记录")
    change = ChangeService(str(root)).get_change_request(change_id, project_id="SW-2026-008")
    if change is None or change.change_number != change_id or change.project_id != "SW-2026-008":
        raise ValueError("找不到同一项目的原变更单，请核对原账本")
    references = {item.strip() for item in str(change.references or "").split(";")}
    if not {f"RELEASE={report.release_id}", f"COMMIT={report.commit}", f"PREVIOUS={old}", approval} <= references:
        raise ValueError("变更单的发布号、提交、旧版本或用户确认不符，请核对原变更单")

    plan = DeployPlan(report.release_id, old, report.commit, confirmation, approver, paths,
                      root / ".auto-pm" / "worktrees" / f"deploy-{report.release_id}", evidence, decision_id=decision_id)
    work_state, run_state, checkpoint = _read_release_books(root, plan)
    open_books = (work_state, run_state, change.status) == ("IN_PROGRESS", "RUNNING", "implementing") and checkpoint is None
    receipt = evidence / "receipt.json"
    rollback_ref = state.get("rollback_intent") or (state.get("rolled_back_with") if state.get("backup") == "" else "")
    if installed is None and rollback_ref:
        raise ValueError("已有回退记录，但候选载荷与清单缺失，不能重建")
    if rollback_ref:
        if not open_books:
            raise ValueError("回退后的再次切换需要原 Work/Run 仍在实施中，且没有收口检查点")
        if not isinstance(rollback_ref, str) or rollback_ref != confirmation or not is_user_confirmation(rollback_ref):
            raise ValueError("原回退记录与用户确认不一致")
        backup_name = state.get("rollback_backup") or state.get("backup")
        if backup_name:
            if not isinstance(backup_name, str):
                raise ValueError("回退记录缺少可核实的备份路径")
            previous_backup = Path(backup_name)
            if previous_backup.resolve().parent != evidence.resolve():
                raise ValueError("原回退备份不属于本次发布")
            # Older backups may predate the origin fingerprints. The original, checked backup is still authoritative.
            release_ops._check_backup_sums(previous_backup)
            expected = original_pointers(state) or {slot: _sha256(previous_backup / slot) for slot in release_ops.POINTERS}
            if any(_sha256(previous_backup / slot) != expected[slot] for slot in release_ops.POINTERS):
                raise ValueError("回退备份的原始指针与发布状态记录不符")
            if release_ops.pointer_release(previous_backup, "active_release.json") != old:
                raise ValueError("原回退备份的活动版本不符，请核对原指针")
            report.resume_from, report.resume_change_id, report.resume_backup = old, change_id, str(previous_backup)
            if release_ops.pointer_fingerprints(root) != expected:
                report.resume_phase = "rollback_pending"
                raise ValueError(f"原回退尚未恢复两个指针，请用 release rollback 和原备份 {previous_backup} 完成回退")
        if (release_ops.pointer_release(root / CONTAINER, "active_release.json") != old
            or release_ops.pointer_release(root / CONTAINER, "previous_release.json") == report.release_id):
            raise ValueError("回退后的有效版本与原确认不一致，请核对原始备份")
        report.resume_phase, report.resume_from, report.resume_approver, report.resume_change_id = "rolled_back", old, approver, change_id
        if receipt.exists() or change.status != "implementing":
            raise ValueError("原指针已恢复，原发布账目已进入收口；请保留原收据，核对账目后再决定新发布")
        return

    backup_value = state.get("backup")
    if not isinstance(backup_value, str) or not backup_value:
        raise ValueError("state.json 缺少本次发布的指针备份位置")
    backup = Path(backup_value)
    if not backup.is_absolute() or backup.resolve().parent != evidence.resolve() or evidence.resolve().parent != (root / ".auto-pm" / "reports").resolve():
        raise ValueError("指针备份不在本次发布的证据目录内")
    if installed is None:
        container = root / CONTAINER
        if (os.path.lexists(backup) or change.status != "implementing"
                or release_ops.pointer_fingerprints(root) != original_pointers(state)
                or release_ops.pointer_release(container, "active_release.json") != old
                or release_ops.pointer_release(container, "previous_release.json") != state.get("original_previous_release")):
            raise ValueError("候选尚未安装，但备份、原指针或变更单无法证明本次发布仍可构建")
        phase = "prepared"
    else:
        phase = release_ops.switch_phase(root, report.release_id, old, backup, original_pointers=original_pointers(state), commit=report.commit)
    if phase == "before_switch":
        phase = "installed"
    if phase not in ("prepared", "installed", "partial_switch", "switched"):
        raise ValueError("无法识别本次发布指针的切换阶段")
    if phase != "switched" and not open_books:
        raise ValueError("指针尚未切换，但原 Work/Run、变更单或检查点并非实施中状态，请核对账目")
    entry_sha, checks_sha = "", ""
    if phase == "switched":
        if checkpoint is None:
            if not open_books:
                raise ValueError("原 Work/Run 或变更单已开始收口，但没有本次发布检查点")
        else:
            if (run_state not in ("RUNNING", "VERIFYING", "SUCCEEDED")
                    or work_state not in ("IN_PROGRESS", "VERIFYING", "ACCEPTED", "CLOSED")
                    or (run_state != "SUCCEEDED" and work_state != "IN_PROGRESS")
                    or change.status not in ("implementing", "pending_acceptance", "accepting", "completed")
                    or (change.status != "implementing" and work_state != "CLOSED")):
                raise ValueError("原检查点与 Work/Run 或变更单的收口次序不符，请核对原账目")
            entry_sha = hashlib.sha256(json.dumps(installed, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
            checks_sha = original_checkpoint_checks(plan, checkpoint, entry_sha256=entry_sha)
    older = release_ops.pointer_release(backup if backup.exists() else root / CONTAINER, "previous_release.json")
    if not older or state.get("original_previous_release", older) != older:
        raise ValueError("原上一版本与指针证据不符，请核对原始备份")
    if receipt.exists():
        if phase != "switched" or change.status != "completed":
            raise ValueError("存在完工收据，但当前指针或变更单未证明该候选为已完成的现役发布")
        verify_receipt(plan, change_id=change_id, backup=str(backup), entry_sha256=entry_sha,
                       checks_sha256=checks_sha, rollback_command=f"main.py release rollback {backup}")
        phase = "completed"
    report.resume_phase = phase
    report.resume_from = old
    report.resume_after_switch = phase in ("switched", "completed")
    report.resume_confirmation = confirmation
    report.resume_approver = approver
    report.resume_change_id = change_id
    report.resume_backup = str(backup)
    report.resume_older = older


def _check_pointers(base: Path, report: Preflight) -> list[str]:
    """Record both pointers (id and file SHA-256); returns the release ids that must stay intact."""

    ids: list[str] = []
    notes: list[str] = []
    for name in ("active_release.json", "previous_release.json"):
        data = _json(base / name)
        release = str((data or {}).get("release_id", ""))
        if not release:
            report.add(f"指针 {name}", FAIL, "读不出或没有 release_id")
            continue
        ids.append(release)
        notes.append(f"{name.split('_')[0]}={release} sha256={_sha256(base / name)[:16]}")
    if len(ids) == 2:
        report.active_release = ids[0]
        report.add("指针已记录", PASS, "；".join(notes))
    return ids


def _check_consistency(root: Path, report: Preflight) -> None:
    result = check_release_consistency(str(root))
    status = {"ok": PASS, "warn": PASS, "info": FAIL, "fail": FAIL}.get(str(result.get("status")), UNVERIFIED)
    problems = result.get("failures") or []
    detail = "；".join(problems[:3]) if problems else f"{result.get('status')}（警告 {len(result.get('warnings') or [])} 条）"
    report.add("发布记录互相一致", status, detail)


def validate_full_gate_verdict(verdict: dict[str, Any], commit: str) -> tuple[bool, str]:
    """Verify that a gate verdict represents a clean, complete L3 full run for the exact 40-char commit."""

    expected = commit.strip().lower()
    named = str(verdict.get("commit", "")).strip().lower()
    named_end = str(verdict.get("commit_end", "")).strip().lower()
    if not _FULL_SHA.fullmatch(expected) or not _FULL_SHA.fullmatch(named) or named != expected:
        return (
            False,
            f"判决里的提交 {named[:12] or '空'} 不是待发布提交 {expected[:12] or '空'}（需要完整 40 位提交号一致）",
        )
    if not _FULL_SHA.fullmatch(named_end) or named_end != expected:
        return (
            False,
            f"判决里的结束提交 commit_end {named_end[:12] or '空'} 不是待发布提交 {expected[:12]}（需要完整 40 位提交号一致）",
        )
    raw_verdict = verdict.get("verdict")
    if raw_verdict != "PASS":
        return False, f"判决不是 PASS：{str(raw_verdict or '')[:80]}"
    if verdict.get("complete") is not True:
        return False, f"门禁回执未标记全量完成（complete={verdict.get('complete')!r}）"
    if verdict.get("tier") != "L3":
        return False, f"门禁回执档次不是 L3 全量（tier={verdict.get('tier')!r}），不能用于发版"
    if verdict.get("git_dirty") is not False or verdict.get("git_dirty_end") is not False:
        return (
            False,
            f"门禁运行工作树不干净（git_dirty={verdict.get('git_dirty')!r}, git_dirty_end={verdict.get('git_dirty_end')!r}）",
        )
    manifest = verdict.get("manifest_sha256")
    if not isinstance(manifest, str) or not _HEX64.fullmatch(manifest.strip().lower()):
        return False, "门禁回执缺少合法的 64 位 manifest_sha256 指纹"
    results = verdict.get("results")
    if not isinstance(results, dict):
        return False, "门禁回执缺少 results 分组结果"
    required_groups = [g.name for g in GROUPS]
    missing_groups = [name for name in required_groups if name not in results]
    if missing_groups:
        return False, f"门禁回执缺少官方回归分组：{'、'.join(missing_groups[:5])}"
    failed_groups = [
        name
        for name in required_groups
        if not isinstance(results.get(name), dict) or results[name].get("verdict") != "PASS"
    ]
    if failed_groups:
        return False, f"门禁回执存在未通过分组：{'、'.join(failed_groups[:5])}"
    if verdict.get("plugin_result") != "success":
        return False, f"Siemens LSP 插件检查未通过（plugin_result={verdict.get('plugin_result')!r}）"
    reasons = verdict.get("reasons")
    if reasons is not None and (not isinstance(reasons, list) or len(reasons) > 0):
        sample = reasons[0] if isinstance(reasons, list) else reasons
        return False, f"门禁回执带有未清零失败原因：{str(sample)[:80]}"
    return True, f"PASS（L3 全量 {len(GROUPS)} 组 + plugin=success）"


def _check_gate(path: Path | None, commit: str, report: Preflight) -> None:
    if path is None:
        report.add("门禁判决", FAIL, "没给 --gate-verdict；部署必须有这个提交的全量门禁判决")
        return
    verdict = _json(path)
    if verdict is None:
        report.add("门禁判决", FAIL, f"读不出 {path}")
        return
    ok, detail = validate_full_gate_verdict(verdict, commit)
    report.add("门禁判决", PASS if ok else FAIL, detail)


AUDIT_LINE = re.compile(r"^audit:AUD-001 independent-audit (?P<token>\S+) (?P<run>\S+) (?P<commit>[0-9a-f]{40}) verdict-sha256=(?P<sha>[0-9a-f]{16})(?:\s|$)", re.MULTILINE)


def _check_audit(path: Path | None, commit: str, gate_path: Path | None, report: Preflight) -> None:
    """Only the machine-readable audit line counts: the token must be exactly ``PASS``, name this commit, and carry the first 16 hex
    digits of the SHA-256 of the gate verdict file given to this command.  Prose (\"放行\", \"不放行\", \"PASS 了 3 项\") is never read."""

    name = "独立审计签字"
    if path is None:
        report.add(name, FAIL, "没给 --audit-signoff；部署必须有独立审计的放行记录")
        return
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        report.add(name, FAIL, f"读不出 {path}")
        return
    lines = list(AUDIT_LINE.finditer(text))
    if not lines:
        report.add(name, FAIL, "签字文件里没有机器可读的审计行（audit:AUD-001 independent-audit <PASS|PASS-with-notes> <Run> <40位提交> verdict-sha256=<16位> …）")
        return
    line = lines[-1]  # the last line is the audit's final word
    if not commit or line["commit"] != commit.lower():
        report.add(name, FAIL, f"审计行里的提交 {line['commit'][:12]} 不是待发布提交 {commit[:12] or '空'}")
    elif line["token"] == "PASS-with-notes":
        report.add(name, FAIL, "审计是 PASS-with-notes（放行但有保留项）：不允许一键继续，需要用户确认引用点名每一条保留项（裁决 11-08）")
    elif line["token"] != "PASS":
        report.add(name, FAIL, f"审计结论是 {line['token']}，不是 PASS")
    elif gate_path is None or not gate_path.is_file() or _sha256(gate_path)[:16] != line["sha"]:
        report.add(name, FAIL, "审计行里的 verdict-sha256 和传入的门禁判决文件对不上（审的不是这份判决）")
    else:
        report.add(name, PASS, f"{line['run']} {path.name}")


def _list_processes() -> tuple[list[tuple[int, int, str]] | None, str]:
    """(pid, parent pid, command line) of every running process, and why not when it cannot be listed: ``(None, reason)``.

    Windows reads the kernel's process snapshot in-process (D-234: the PowerShell query it replaces took 20 to 27 seconds of its 30
    inside the gate's white-listed environment); elsewhere ``ps`` is asked.
    """

    if sys.platform == "win32":
        return windows_command_lines()
    else:
        return _ps_processes()


def _ps_processes() -> tuple[list[tuple[int, int, str]] | None, str]:
    command = ["ps", "-eo", "pid=,ppid=,args="]
    try:
        done = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace",  # lenient-decode: 进程命令行只用来匹配关键字
                              timeout=PROCESS_LIST_TIMEOUT_SECONDS, check=False)  # noqa: S603 - fixed argv, no shell
    except subprocess.TimeoutExpired:
        return None, f"ps 超过 {PROCESS_LIST_TIMEOUT_SECONDS} 秒没返回"
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"ps 起不来：{type(exc).__name__}: {exc}"
    if done.returncode != 0:
        return None, f"ps 退出码 {done.returncode}：{(done.stderr or '').strip()[:200] or '没有错误输出'}"
    rows: list[tuple[int, int, str]] = []
    for raw in done.stdout.splitlines():
        parts = raw.strip().split(None, 2)
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            rows.append((int(parts[0]), int(parts[1]), parts[2] if len(parts) > 2 else ""))
    return (rows, "") if rows else (None, f"ps 的输出里没有一行进程（共 {len(done.stdout.splitlines())} 行）")


_PYTHON_EXE = re.compile(r"python(\d+(\.\d+)*)?w?(\.exe)?", re.IGNORECASE)


def _runs_python(command_line: str) -> bool:
    """True when the process *is* a Python interpreter: argv[0]'s base name, not any ``python`` further along the line.

    A ``bash -c "...python -m pytest..."`` wrapper mentions both words but is a shell, and is finished when its child is.
    """

    text = command_line.strip()
    if text.startswith('"'):
        end = text.find('"', 1)
        first = text[1:end] if end > 0 else text[1:]
    else:
        first = text.split(maxsplit=1)[0] if text else ""
    return _PYTHON_EXE.fullmatch(first.replace("\\", "/").rsplit("/", 1)[-1]) is not None


def _busy_processes(rows: list[tuple[int, int, str]]) -> list[str]:
    parents = {pid: parent for pid, parent, _line in rows}
    mine: set[int] = set()
    pid = os.getpid()
    while pid and pid not in mine:  # this command and whatever launched it are not "busy"
        mine.add(pid)
        pid = parents.get(pid, 0)
    return [str(pid) for pid, _parent, line in rows if pid not in mine and _runs_python(line) and any(m in line for m in BUSY_PROCESS_MARKERS)]


def _check_busy(root: Path, report: Preflight) -> None:
    if (root / HEAVY_GATES_MARKER).exists():
        report.add("没有重型门禁在跑", FAIL, f"{HEAVY_GATES_MARKER.as_posix()} 存在")
        return
    rows, why = _list_processes()
    if rows is None:
        report.add("没有测试或驾驶舱进程在跑", UNVERIFIED, f"系统进程列表读不出来，没法确认（{why}）")
        return
    busy = _busy_processes(rows)
    report.add("没有测试或驾驶舱进程在跑", FAIL if busy else PASS, f"在跑的进程：{','.join(busy[:5])}" if busy else "无")


def _check_disk(root: Path, report: Preflight) -> None:
    free = shutil.disk_usage(root).free
    report.add("磁盘余量", PASS if free >= MIN_FREE_BYTES else FAIL, f"剩 {free // 1024**2} MiB（至少 {MIN_FREE_BYTES // 1024**2} MiB）")


def exact_tree_ok(base: Path, release_id: str) -> tuple[bool, str]:
    """The launcher's own exact-tree check of one installed release (the same call ``pmf_release_ops.sh verify`` makes)."""

    launcher = base / "launcher" / "bootstrap.py"
    if not launcher.is_file():
        return False, "没有 launcher/bootstrap.py"
    code = (
        "import sys\nfrom pathlib import Path\nc=Path(sys.argv[1]); sys.path.insert(0,str(c/'launcher'))\n"
        "import bootstrap as b\nb._resolve_slot(c,'verify',sys.argv[2])\nprint('exact-tree OK',sys.argv[2])\n"
    )
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv, no shell
            [sys.executable, "-B", "-c", code, str(base), release_id],
            capture_output=True, text=True, encoding="utf-8", errors="replace",  # lenient-decode: 子进程输出只用来展示失败原因
            timeout=EXACT_TREE_TIMEOUT_SECONDS, check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return False, str(error)
    if done.returncode == 0:
        return True, done.stdout.strip()
    return False, (done.stderr.strip().splitlines() or [""])[-1]


def _check_exact_trees(base: Path, ids: list[str], report: Preflight) -> None:
    if not (base / "launcher" / "bootstrap.py").is_file():
        report.add("已装发布逐文件校验", UNVERIFIED, "没有 launcher/bootstrap.py，没法校验")
        return
    for release in dict.fromkeys(ids):
        good, detail = exact_tree_ok(base, release)
        report.add(f"发布 {release} 逐文件校验", PASS if good else FAIL, detail)


def _check_deploy_conflicts(root: Path, report: Preflight) -> None:
    """只读核查 continuity.db 是否存在未关闭的残留发布任务或 SW-2026-008 其他活动 Work，避免切指针后自绊。"""
    try:
        binding = read_ledger_binding(root.resolve())
    except LedgerBindingError as error:
        report.add("无残留发布冲突", UNVERIFIED, str(error))
        return
    if binding is not None:
        report.add("无残留发布冲突", FAIL, "当前外置账本仅支持读取，暂不能记录发布操作")
        return
    try:
        store = ContinuityStore(root)
    except (ContinuityStoreError, OSError, ValueError) as error:
        report.add("无残留发布冲突", UNVERIFIED, str(error))
        return
    if not store.db_path.exists():
        report.add("无残留发布冲突", PASS, "本机账本未初始化（无残留发布任务）")
        return
    slug = re.sub(r"[^A-Za-z0-9]+", "-", report.release_id).strip("-").upper() if report.release_id else ""
    allowed_work = f"WORK-DEPLOY-{slug}" if (report.resume_from and slug) else ""
    allowed_run = f"RUN-DEPLOY-{slug}" if (report.resume_from and slug) else ""
    conflicts: list[str] = []
    try:
        with store._read_connection() as conn:
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "work_items" in tables:
                work_cols = {row[1] for row in conn.execute("PRAGMA table_info(work_items)").fetchall()}
                for work_id, state in conn.execute(
                    "SELECT work_id, state FROM work_items "
                    "WHERE work_id LIKE 'WORK-DEPLOY-%' "
                    "AND state NOT IN ('CLOSED', 'CANCELLED', 'ARCHIVED') "
                    "ORDER BY work_id"
                ).fetchall():
                    if work_id != allowed_work:
                        conflicts.append(f"{work_id}({state})")
                if "subject_project_id" in work_cols:
                    for work_id, state in conn.execute(
                        "SELECT work_id, state FROM work_items "
                        "WHERE subject_project_id = 'SW-2026-008' "
                        "AND state IN ('PLANNED', 'READY', 'IN_PROGRESS', 'BLOCKED', 'VERIFYING') "
                        "ORDER BY work_id"
                    ).fetchall():
                        if work_id != allowed_work:
                            conflicts.append(f"{work_id}({state})")
            if "run_items" in tables:
                for run_id, state in conn.execute(
                    "SELECT run_id, state FROM run_items "
                    "WHERE run_id LIKE 'RUN-DEPLOY-%' "
                    "AND state NOT IN ('SUCCEEDED', 'FAILED', 'CANCELLED') "
                    "ORDER BY run_id"
                ).fetchall():
                    if run_id != allowed_run:
                        conflicts.append(f"{run_id}({state})")
    except (ContinuityStoreError, OSError) as exc:
        report.add("无残留发布冲突", UNVERIFIED, f"只读打开 continuity.db 失败：{exc}")
        return
    finally:
        store.close_read_snapshot()
    unique_conflicts = list(dict.fromkeys(conflicts))
    if unique_conflicts:
        report.add(
            "无残留发布冲突",
            FAIL,
            f"账本存在冲突活动任务：{'、'.join(unique_conflicts[:6])}（切版后将触发 pm orient 冲突导致自绊回退，请先清理）",
        )
        return
    report.add("无残留发布冲突", PASS, "无残留未关闭 WORK-DEPLOY / RUN-DEPLOY 或 SW-2026-008 冲突活动任务")


def preflight(
    root: Path, commit_spec: str, *, gate_verdict: Path | None = None, audit_signoff: Path | None = None
) -> Preflight:
    """Every read-only check that decides whether ``commit_spec`` may be deployed from control root ``root``."""

    root = Path(root)
    base = root / CONTAINER
    report = Preflight()
    _check_commit(root, commit_spec, report)
    if report.commit:
        report.release_id = release_id_for(root, report.commit)
    check_release_slot(root, report)
    _check_deploy_conflicts(root, report)
    ids = _check_pointers(base, report)
    _check_consistency(root, report)
    _check_exact_trees(base, ids, report)
    _check_gate(gate_verdict, report.commit, report)
    _check_audit(audit_signoff, report.commit, gate_verdict, report)
    _check_busy(root, report)
    _check_disk(root, report)
    return report


def _require_committed_launcher(root: Path, relative: Path) -> None:
    """Check regular launcher source against HEAD, allowing the normal CRLF checkout conversion."""
    from auto_pm.infrastructure.control_root_guard import (
        clean_git_environment,
        require_safe_workspace_path,
    )

    file = require_safe_workspace_path(root, relative, label="启动器")
    if not file.is_file():
        raise ValueError(f"缺少启动器文件 {relative}")
    # Read blob bytes directly. Git worktree filters are user-defined commands.
    blob = subprocess.run(
        ["git", "-C", str(root), "cat-file", "blob", f"HEAD:{relative.as_posix()}"],
        capture_output=True, env=clean_git_environment(), timeout=GIT_TIMEOUT_SECONDS, check=False,
    )
    if blob.returncode or blob.stdout.replace(b"\r\n", b"\n") != file.read_bytes().replace(b"\r\n", b"\n"):
        raise ValueError(f"{relative} 未受 HEAD 跟踪或内容与 HEAD 不同")


def _status_runtime(root: Path, active: str | None, releases: list[str], probe: bool) -> dict[str, Any]:
    """Identify the current process, or the selected controlled launcher on explicit request."""
    from auto_pm.application.core import release_wiring
    from auto_pm.application.core.workspace_context_service import (
        WorkspaceContextError,
        WorkspaceContextService,
    )
    from auto_pm.infrastructure.control_root_guard import (
        ControlRootGuardError,
        require_control_root,
        require_safe_workspace_path,
    )

    launcher = root / "main.py"
    result: dict[str, Any] = {
        "status": "unverified", "source": "launcher" if probe else "current_process",
        "launcher_present": launcher.is_file(), "configured_release_id": active, "effective_release_id": None,
        "runtime_load_path": None, "runtime_fallback_reason": None, "message": "",
    }
    try:
        if probe and not launcher.is_file():
            raise ValueError("此控制根缺少 main.py 启动器")
        context = WorkspaceContextService(str(root)).resolve(project_id=release_wiring.IDENTITY_PROJECT, start_path=root)
        if Path(context.runtime_root) != CONTAINER or context.configured_release_id != active:
            raise ValueError("已登记项目的运行目录或当前发布指针与该容器不一致")
        if probe:
            require_control_root(root)
            _require_committed_launcher(root, Path("main.py"))
            _require_committed_launcher(root, CONTAINER / "launcher" / "bootstrap.py")
            seen = release_wiring.cockpit_identity(root)
        else:
            seen = context.model_dump()
        effective, load = seen.get("effective_release_id"), seen.get("runtime_load_path")
        result.update(runtime_load_path=load, runtime_fallback_reason=seen.get("runtime_fallback_reason"))
        if seen.get("configured_release_id") != active:
            raise ValueError("启动身份与本次读取的配置指针不同，请重新查询")
        if not isinstance(effective, str) or effective not in releases or not isinstance(load, str) or not load:
            raise ValueError(seen.get("runtime_fallback_reason") or "没有取得已登记发布的加载路径")
        expected = root / CONTAINER / "releases" / effective / "auto_pm" / "__init__.py"
        if not require_safe_workspace_path(root, expected, label="发布包").is_file() or (root / load).resolve() != expected:
            raise ValueError("加载路径与该发布登记的包文件不一致")
        result.update(
            status="verified" if effective == active and not seen.get("runtime_fallback_reason") else "diverged",
            effective_release_id=effective,
            message=f"{'控制根启动器新进程' if probe else '当前进程'}实际加载 {effective}"
                    + (f"（与配置版本 {active} 不一致）" if effective != active else ""),
        )
    except (OSError, ValueError, TypeError, AttributeError, subprocess.SubprocessError, ControlRootGuardError, WorkspaceContextError) as error:
        result["message"] = f"实际生效版本未核实：{error}"
    return result


def _release_command(*arguments: str) -> str:
    """A copyable command for the caller's platform, including quoted paths."""
    import shlex

    if os.name == "nt":
        def quote(arg: str) -> str:
            return arg if re.fullmatch(r"[\w./:-]+", arg) else "'" + arg.replace("'", "''") + "'"
        return " ".join(quote(arg) for arg in ("auto-pm", *arguments))
    return shlex.join(("auto-pm", *arguments))


def _historical_receipt(record: dict[str, Any], state: dict[str, Any], path: Path) -> None:
    """Cross-reference an archived receipt. It cannot authorize resuming or rolling back."""
    from auto_pm.application.core.release_ledger import DeployPlan, LedgerError, verify_receipt

    receipt = _json(path) or {}
    try:
        plan = DeployPlan(record["release_id"], state["old_release"], record["commit"], state["confirmation"],
                          state["approver"], (), path.parent, path.parent, decision_id=state["decision_id"])
        # This verifies the complete receipt against the original state. Its checkpoint digest is
        # recorded evidence, not an independent replay of the historical ledger and payload.
        verify_receipt(plan, change_id=state["change_id"], backup=state["backup"],
                       entry_sha256=receipt["manifest_entry_sha256"], checks_sha256=receipt["post_checks_sha256"],
                       rollback_command=f"main.py release rollback {state['backup']}")
    except (LedgerError, KeyError, TypeError, ValueError) as error:
        record["detail"] = f"历史回执与原状态无法互证：{error}"
        return
    record.update(phase="historical_receipt", receipt_status="identity_matched", change_id=state["change_id"],
                  rollback_target=plan.old_release, next_step="保留历史回执。原检查点和当时的启动结果须结合历史账目核实。")
    # The old backup path is evidence, never a suggested rollback for today's pointers.
    record["recorded_backup"] = receipt["pointer_backup"]


def _status_candidate(root: Path, release: str, directory: Path, active: str | None) -> dict[str, Any]:
    from auto_pm.infrastructure.control_root_guard import require_safe_workspace_path

    receipt = directory / "receipt.json"
    candidate: dict[str, Any] = {
        "release_id": release, "commit": None, "phase": "unverified", "verified": False,
        "rollback_target": None, "backup": None, "backup_exists": False, "receipt": None,
        "receipt_status": "missing", "change_id": None, "tree_verification": "not_run",
        "can_resume": False, "rollback_command": None,
        "next_step": f"核对 {directory} 下的 state.json、原审批、备份和回执，再查询状态。",
    }
    try:
        require_safe_workspace_path(root, directory / "state.json", label="部署状态")
        require_safe_workspace_path(root, receipt, label="部署回执")
        candidate["receipt"] = str(receipt) if receipt.is_file() else None
        if candidate["receipt"]:
            candidate["receipt_status"] = "unverified"
        state = _json(directory / "state.json") or {}
        commit = state.get("commit")
        if not isinstance(commit, str) or not _FULL_SHA.fullmatch(commit) or state.get("release") != release:
            return candidate
        candidate["commit"] = commit
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.+_-]*", release) or not release.endswith("-" + commit[:7]):
            return candidate
        report = Preflight(commit=commit, release_id=release)
        check_release_slot(root, report, verify_trees=False)
        if active and active != release and candidate["receipt"] and report.resume_phase != "rollback_pending":
            _historical_receipt(candidate, state, receipt)
            return candidate
        if not report.resume_phase:
            candidate["detail"] = report.checks[-1].detail if report.checks else "发布身份未核实"
            return candidate
        ship_check = _release_command("--control-root", str(root), "release", "ship", commit, "--check-only", "--json")
        backup = report.resume_backup or None
        backup_exists = bool(backup and Path(backup).is_dir())
        rollback = _release_command("--control-root", str(root), "release", "rollback", backup) if backup_exists else None
        phase = report.resume_phase
        if phase == "completed":
            next_step = "保存原部署回执，核对启动版本。"
        elif phase == "rollback_pending":
            next_step = f"原回退尚未恢复两个指针。请经用户确认后按原备份完成回退：{rollback}"
        elif not report.ok:
            next_step = report.checks[-1].detail
        else:
            description = {"prepared": "原发布建账完毕，尚未构建候选", "installed": "已登记候选，尚未切换", "partial_switch": "切换中断",
                           "switched": "指针已切换，收口尚未完成", "rolled_back": "再次切换需要新的用户确认"}[phase]
            next_step = f"{description}。请先核对门禁及原审批：{ship_check}"
        candidate.update(
            phase=phase, verified=True, rollback_target=report.resume_from or None,
            backup=backup, backup_exists=backup_exists, rollback_command=rollback,
            receipt_status="verified" if phase == "completed" else candidate["receipt_status"],
            can_resume=report.ok and phase != "completed", change_id=report.resume_change_id or None, next_step=next_step,
        )
    except (OSError, ValueError, RuntimeError, TypeError, AttributeError) as error:
        candidate["detail"] = f"读取部署证据失败：{error}"
    return candidate


def status(root: Path, *, probe: bool = False) -> dict[str, Any]:
    """Read release pointers, observed runtime identity and durable recovery evidence."""
    root = Path(root).resolve()
    base = root / CONTAINER
    pointers: dict[str, Any] = {}
    for slot in ("active", "previous"):
        data = _json(base / f"{slot}_release.json") or {}
        release_id = data.get("release_id")
        pointers[slot] = {"release_id": release_id if isinstance(release_id, str) and release_id else None, "updated_at": data.get("updated_at")}
    active, previous = (pointers[key]["release_id"] for key in ("active", "previous"))
    manifest = _json(base / "deployment_manifest.json") or {}
    entries = manifest.get("releases")
    releases = sorted(entries) if isinstance(entries, dict) else []
    runtime = _status_runtime(root, active, releases, probe)
    reports = root / ".auto-pm" / "reports"
    candidates = [_status_candidate(root, path.name[len(EVIDENCE_PREFIX):], path, active)
                  for path in sorted(reports.glob(f"{EVIDENCE_PREFIX}*")) if path.is_dir()]
    latest: tuple[int, str] | None = None
    for candidate in candidates:
        if path := candidate["receipt"]:
            try:
                stamp = (Path(path).stat().st_mtime_ns, path)
            except OSError:
                continue
            if latest is None or stamp > latest:
                latest = stamp
    try:
        consistency = check_release_consistency(str(root))
    except (OSError, ValueError, TypeError) as error:
        consistency = {"status": "fail", "failures": [f"发布记录无法核实：{error}"]}
    historical = [c for c in candidates if c["phase"] == "historical_receipt"]
    candidates = [c for c in candidates if c["phase"] != "historical_receipt"]
    open_releases = [c for c in candidates if c["phase"] != "completed"]
    if open_releases:
        next_step = (open_releases[0]["next_step"] if len(open_releases) == 1 else "逐项核对下列未收口候选及对应的下一步。")
    elif not runtime["launcher_present"]:
        next_step = "如需核对实际启动版本，请选择含 main.py 启动器和已登记运行容器的控制根。"
    elif runtime["status"] != "verified":
        command = _release_command("--control-root", str(root), "release", "status", "--probe", "--json")
        next_step = ("核对控制根启动器、加载路径和指针后再查询。" if probe
                     else f"在信任此控制根的前提下，用新进程核对实际启动版本：{command}")
    else:
        next_step = "当前没有待续办的部署。"
    return {
        "pointers": pointers, "configured_active": active, "configured_previous": previous,
        "effective_release": runtime["effective_release_id"], "runtime_identity": runtime,
        "installed_releases": releases, "candidates": candidates, "historical_receipts": historical,
        "consistency": {"status": consistency.get("status"), "failures": consistency.get("failures", [])},
        "last_receipt": latest[1] if latest else None, "next_step": next_step,
    }
