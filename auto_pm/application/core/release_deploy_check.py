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
import sqlite3
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from auto_pm.application.core.gate_run_service import GROUPS
from auto_pm.application.core.release_consistency import check_release_consistency
from auto_pm.contracts.user_evidence import is_user_confirmation
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError
from auto_pm.infrastructure.ledger_binding import LedgerBindingError, read_ledger_binding
from auto_pm.infrastructure.process_probe import windows_command_lines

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


def check_release_slot(root: Path, report: Preflight) -> None:
    base = root / CONTAINER
    manifest = _json(base / "deployment_manifest.json")
    if manifest is None or not isinstance(manifest.get("releases"), dict):
        report.add("发布槽位空闲", FAIL, "读不出 deployment_manifest.json（不是控制根或清单坏了）")
        return
    if not report.release_id:
        report.add("发布槽位空闲", FAIL, "读不出该提交的 pyproject 版本，算不出发布号")
        return
    installed = manifest["releases"].get(report.release_id)
    folder = base / "releases" / report.release_id
    if report.release_id not in manifest["releases"] and not folder.exists():
        report.add("发布槽位空闲", PASS, report.release_id)
        return
    if isinstance(installed, dict) and installed.get("source_commit") == report.commit and folder.is_dir():
        if _switched_release(root, base, report):
            good, detail = exact_tree_ok(base, report.release_id)
            report.add("已装候选逐文件校验", PASS if good else FAIL, detail)
            report.add("发布槽位空闲", PASS if good else FAIL, f"{report.release_id} 仅续办原发布的切换后收口")
            return
        if original := _rolled_back_release(root, base, report):
            good, detail = exact_tree_ok(base, report.release_id)
            report.add("已装候选逐文件校验", PASS if good else FAIL, detail)
            if good:
                report.resume_from = original
                report.add("发布槽位空闲", PASS, f"{report.release_id} 可续办已回退的发布，复用已装载荷")
            return
    report.add("发布槽位空闲", FAIL, f"{report.release_id} 已存在，未核实为同一次回退后的可续办发布")



def _switched_release(root: Path, base: Path, report: Preflight) -> bool:
    """Admit only the original, still-active deploy with verified evidence and no finished receipt."""
    from auto_pm.application.core import release_ops
    from auto_pm.domain.change.change_service import ChangeService

    evidence = root / ".auto-pm" / "reports" / f"{EVIDENCE_PREFIX}{report.release_id}"
    state = _json(evidence / "state.json") or {}
    if (evidence / "receipt.json").exists():
        return False
    confirmation = state.get("confirmation")
    approval_confirmation = state.get("approval_confirmation", confirmation)
    old = state.get("old_release")
    approver = state.get("approver")
    change_id = state.get("change_id")
    decision_id = state.get("decision_id")
    if (
        state.get("release") != report.release_id or state.get("commit") != report.commit
        or not isinstance(old, str) or not old or old == report.release_id
        or not isinstance(confirmation, str) or not is_user_confirmation(confirmation)
        or not isinstance(approval_confirmation, str) or not is_user_confirmation(approval_confirmation)
        or not isinstance(approver, str) or not approver
        or not isinstance(change_id, str) or not re.fullmatch(r"CHG-SCPT-\d{4}-\d+", change_id)
        or not isinstance(decision_id, str) or not re.fullmatch(r"DEC-\d{8}-D" + report.commit[:7].upper(), decision_id)
    ):
        return False
    decision = _json(root / ".auto-pm" / "decisions" / f"{decision_id}.json") or {}
    paths = [
        (CONTAINER / name).as_posix()
        for name in (f"releases/{report.release_id}", "active_release.json", "previous_release.json", "deployment_manifest.json")
    ]
    if (
        decision.get("decision_id") != decision_id or decision.get("change_id") != change_id
        or decision.get("project_id") != "SW-2026-008" or decision.get("decision_conclusion") != "approved"
        or decision.get("approver") != approver or not isinstance(decision.get("approved_files"), list)
        or any(path not in decision["approved_files"] for path in paths)
    ):
        return False
    backup_value = state.get("backup")
    if not isinstance(backup_value, str) or not backup_value:
        return False
    backup = Path(backup_value)
    try:
        if not backup.resolve().is_relative_to(evidence.resolve()) or backup.resolve() == evidence.resolve():
            return False
        release_ops._check_backup_sums(backup)
        older = release_ops.pointer_release(backup, "previous_release.json")
        if (
            release_ops.pointer_release(backup, "active_release.json") != old or not older
            or release_ops.pointer_release(base, "active_release.json") != report.release_id
            or release_ops.pointer_release(base, "previous_release.json") != old
        ):
            return False
    except (OSError, ValueError, release_ops.ReleaseOpsError):
        return False
    change = ChangeService(str(root)).get_change_request(change_id, project_id="SW-2026-008")
    if change is None or str(change.status) not in ("implementing", "pending_acceptance", "accepting", "completed"):
        return False
    references = {item.strip() for item in str(change.references or "").split(";")}
    if not {f"RELEASE={report.release_id}", f"COMMIT={report.commit}", f"PREVIOUS={old}", approval_confirmation} <= references:
        return False
    report.resume_from = old
    report.resume_after_switch = True
    report.resume_confirmation = confirmation
    report.resume_approver = approver
    report.resume_change_id = change_id
    report.resume_backup = str(backup)
    report.resume_older = older
    return True


def _rolled_back_release(root: Path, base: Path, report: Preflight) -> str:
    """An occupied slot is reusable only with the original approval and recorded rollback."""
    from auto_pm.domain.change.change_service import ChangeService

    evidence = root / ".auto-pm" / "reports" / f"{EVIDENCE_PREFIX}{report.release_id}"
    state = _json(evidence / "state.json") or {}
    failed_ref = state.get("rolled_back_with")
    if (
        not isinstance(failed_ref, str)
        or not is_user_confirmation(failed_ref)
        or state.get("backup") != ""
        or (evidence / "receipt.json").exists()
    ):
        return ""
    change_id = state.get("change_id")
    decision_id = state.get("decision_id")
    if not isinstance(change_id, str) or not re.fullmatch(r"CHG-SCPT-\d{4}-\d+", change_id):
        return ""
    if not isinstance(decision_id, str) or not re.fullmatch(r"DEC-\d{8}-D" + report.commit[:7].upper(), decision_id):
        return ""
    decision = _json(root / ".auto-pm" / "decisions" / f"{decision_id}.json") or {}
    approved_paths = (
        CONTAINER / "releases" / report.release_id,
        CONTAINER / "deployment_manifest.json",
        CONTAINER / "active_release.json",
        CONTAINER / "previous_release.json",
    )
    approved_files = decision.get("approved_files")
    if (
        decision.get("decision_id") != decision_id
        or decision.get("change_id") != change_id
        or decision.get("project_id") != "SW-2026-008"
        or decision.get("decision_conclusion") != "approved"
        or not isinstance(approved_files, list)
        or any(path.as_posix() not in approved_files for path in approved_paths)
    ):
        return ""
    active = str((_json(base / "active_release.json") or {}).get("release_id") or "")
    previous = (_json(base / "previous_release.json") or {}).get("release_id")
    if not active or report.release_id in (active, previous):
        return ""
    change = ChangeService(str(root)).get_change_request(change_id, project_id="SW-2026-008")
    if change is None or str(change.status) != "implementing":
        return ""
    references = {item.strip() for item in str(change.references or "").split(";")}
    expected = {f"RELEASE={report.release_id}", f"COMMIT={report.commit}", f"PREVIOUS={active}"}
    return active if expected <= references else ""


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
        exists = store.ledger_exists()
        db = store.db_path
    except ContinuityStoreError as error:
        report.add("无残留发布冲突", UNVERIFIED, str(error))
        return
    if not exists:
        report.add("无残留发布冲突", PASS, "本机账本未初始化（无残留发布任务）")
        return
    slug = re.sub(r"[^A-Za-z0-9]+", "-", report.release_id).strip("-").upper() if report.release_id else ""
    allowed_work = f"WORK-DEPLOY-{slug}" if (report.resume_from and slug) else ""
    allowed_run = f"RUN-DEPLOY-{slug}" if (report.resume_from and slug) else ""
    conflicts: list[str] = []
    try:
        conn = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=5.0)
        try:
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
        finally:
            conn.close()
    except sqlite3.Error as exc:
        report.add("无残留发布冲突", UNVERIFIED, f"只读打开 continuity.db 失败：{exc}")
        return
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


def status(root: Path) -> dict[str, Any]:
    """``release status``: what is configured, what is installed, and the latest deploy receipt on disk.  Read-only."""

    root = Path(root)
    base = root / CONTAINER
    pointers: dict[str, Any] = {}
    for name in ("active_release.json", "previous_release.json"):
        data = _json(base / name)
        pointers[name.split("_")[0]] = {"release_id": (data or {}).get("release_id"), "updated_at": (data or {}).get("updated_at")}
    manifest = _json(base / "deployment_manifest.json")
    releases = sorted((manifest or {}).get("releases", {})) if manifest else []
    receipts = sorted((root / ".auto-pm" / "reports").glob(f"{EVIDENCE_PREFIX}*/receipt.json"), key=lambda p: p.stat().st_mtime) if (root / ".auto-pm" / "reports").is_dir() else []
    consistency = check_release_consistency(str(root))
    return {
        "pointers": pointers,
        "installed_releases": releases,
        "consistency": {"status": consistency.get("status"), "failures": consistency.get("failures", [])},
        "last_receipt": str(receipts[-1]) if receipts else None,
    }
