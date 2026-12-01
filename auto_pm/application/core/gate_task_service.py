"""Identity and lifecycle for the shared full regression gate."""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Protocol

from auto_pm.application.core.gate_precheck_service import PrecheckService
from auto_pm.application.core.gate_run_service import (
    ENV_ALLOW,
    SUMMARY_FILE,
    GateRunError,
    GateRunService,
    child_environment,
    manifest_sha256,
    memory_for_jobs,
    project_dir_in,
    pytest_counts,
    sha256_file,
)
from auto_pm.application.core.gate_tier_policy import ALL_GATE_GROUPS, classify_gate_tier
from auto_pm.infrastructure import memory_preflight
from auto_pm.infrastructure.executable_lookup import find_on_path
from auto_pm.infrastructure.gate_executors import run_command
from auto_pm.infrastructure.gate_task_store import GateAttempt, GateTaskStore

# Increment when execution or receipt semantics change independently of the group manifest.
POLICY = "gate-full-v1"
POLICY_L2 = "gate-l2-v1"
TERMINAL = {"failed", "stopped", "unavailable", "passed"}
LSP_SHA256 = "690f0c692350956416d6b2768f48a1daa119dd6c5b55c6b25bb6fa19f4951985"
WORKFLOW = "gate-full.yml"
LOCK = Path("00_Infrastructure/auto_pm/environment/requirements-lock-py312-win.txt")
LOCAL_FULL_GATE_JOBS = 4
LOCAL_L2_GATE_JOBS = 2


def _requires_plugin(candidate: GateCandidate) -> bool:
    return candidate.tier == "L3" or "plc" in candidate.groups


def _local_jobs_for(candidate: GateCandidate) -> int:
    return LOCAL_FULL_GATE_JOBS if candidate.tier == "L3" else LOCAL_L2_GATE_JOBS


def git(path: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-C", str(path), *args],
        capture_output=True, encoding="utf-8", errors="replace",  # lenient-decode: Git diagnostics may use the host code page
        timeout=30, check=False,
    )
    if result.returncode:
        raise GateRunError(f"Git 无法核对候选：{result.stderr.strip()}")
    return result.stdout.strip()


def _trusted_rules_project(root: Path, fallback_project: Path) -> Path:
    """Prefer the control root's tier rules so a candidate branch cannot weaken L2->L3 checks."""
    try:
        root_project = project_dir_in(root)
    except GateRunError:
        return fallback_project
    if (root_project / "tests" / "tools" / "tier_core_list.json").is_file():
        return root_project
    return fallback_project


@dataclass(frozen=True)
class GateCandidate:
    commit: str
    tree: str
    base: str
    manifest: str
    policy: str
    tier: str = "L3"
    groups: tuple[str, ...] = ()

    @classmethod
    def from_worktree(cls, root: Path, worktree: Path, *, full: bool = False) -> GateCandidate:
        if Path(git(worktree, "rev-parse", "--show-toplevel")).resolve() != worktree:
            raise GateRunError("请指定工位的 Git 根目录")
        if Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve() != (
            Path(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
        ):
            raise GateRunError("工位与控制根不属于同一本 Git 仓库")
        if git(worktree, "status", "--porcelain", "--untracked-files=all"):
            raise GateRunError("候选工位有未提交内容")
        project = project_dir_in(worktree)
        commit = git(worktree, "rev-parse", "HEAD")
        base = git(root, "rev-parse", "refs/heads/main")
        if commit == base or git(root, "merge-base", base, commit) != base:
            raise GateRunError("候选必须基于当前 main，且包含待合并提交")
        tree = git(worktree, "rev-parse", f"{commit}^{{tree}}")
        manifest = manifest_sha256()
        if not full:
            raw_diff = git(worktree, "-c", "core.quotepath=false", "diff", "--name-only", "--no-renames", f"{base}..{commit}")
            changed = [line.strip() for line in raw_diff.splitlines() if line.strip()]
            top_resolved = worktree.resolve()
            proj_resolved = project.resolve()
            prefix = (proj_resolved.relative_to(top_resolved).as_posix() + "/") if proj_resolved != top_resolved else ""
            inside = [path[len(prefix) :] for path in changed if not prefix or path.startswith(prefix)]
            outside = [path for path in changed if prefix and not path.startswith(prefix)]
            rules_project = _trusted_rules_project(root, project)
            decision = classify_gate_tier(inside, project=rules_project, outside_changes=outside)
            if decision.tier != "L3" and decision.recommended_groups:
                return cls(commit, tree, base, manifest, POLICY_L2, tier="L2", groups=decision.recommended_groups)
        return cls(commit, tree, base, manifest, POLICY, tier="L3", groups=())

    @classmethod
    def from_key(cls, raw: str) -> GateCandidate:
        data = json.loads(raw)
        return cls(
            commit=str(data["commit"]),
            tree=str(data["tree"]),
            base=str(data["base"]),
            manifest=str(data["manifest"]),
            policy=str(data["policy"]),
            tier=str(data.get("tier") or "L3"),
            groups=tuple(str(g) for g in (data.get("groups") or ()) if str(g)),
        )

    def as_full(self) -> GateCandidate:
        if self.tier == "L3" and not self.groups and self.policy == POLICY:
            return self
        return GateCandidate(self.commit, self.tree, self.base, self.manifest, POLICY, tier="L3", groups=())

    @property
    def key(self) -> str:
        payload: dict[str, Any] = {
            "base": self.base,
            "commit": self.commit,
            "manifest": self.manifest,
            "policy": self.policy,
            "tree": self.tree,
        }
        if self.tier != "L3":
            payload["tier"] = self.tier
            payload["groups"] = list(self.groups)
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class GatePreview:
    """Read-only gate preview for one worktree: tier, reasons, groups, executors and the next legal step."""

    worktree: str
    commit: str
    base: str
    dirty: bool
    aligned: bool
    tier: str
    m2_tier: str
    groups: tuple[str, ...]
    reasons: tuple[str, ...]
    executors: tuple[str, ...]
    next_step: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "worktree": self.worktree,
            "commit": self.commit,
            "base": self.base,
            "dirty": self.dirty,
            "aligned": self.aligned,
            "tier": self.tier,
            "m2_tier": self.m2_tier,
            "groups": list(self.groups),
            "reasons": list(self.reasons),
            "executors": list(self.executors),
            "next_step": self.next_step,
        }


def _changed_paths(worktree: Path, base: str, commit: str) -> list[str]:
    """Committed changes since ``base`` plus the working tree and untracked files (preview only)."""

    paths: set[str] = set()
    for args in (
        ("-c", "core.quotepath=false", "diff", "--name-only", "--no-renames", f"{base}..{commit}"),
        ("-c", "core.quotepath=false", "diff", "--name-only", "--no-renames"),
        ("-c", "core.quotepath=false", "ls-files", "--others", "--exclude-standard"),
    ):
        paths.update(line.strip() for line in git(worktree, *args).splitlines() if line.strip())
    return sorted(paths)


def preview_gate_candidate(worktree: Path, *, root: Path | None = None) -> GatePreview:
    """Preview the gate tier of a worktree without building a dispatchable candidate.

    Uncommitted changes are allowed here (the plan and the entry summary show them); ``gate start`` still requires a
    committed candidate.  The control root's tier rules are preferred so a worktree cannot weaken them.
    """

    worktree = worktree.resolve()
    top = Path(git(worktree, "rev-parse", "--show-toplevel")).resolve()
    if top != worktree:
        raise GateRunError("请指定工位的 Git 根目录")
    control = (root or top).resolve()
    if Path(git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve() != (
        Path(git(control, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    ):
        raise GateRunError("工位与控制根不属于同一本 Git 仓库")
    project = project_dir_in(worktree)
    commit = git(worktree, "rev-parse", "HEAD")
    base = commit
    for ref in ("refs/heads/main", "refs/remotes/origin/main"):
        try:
            base = git(control, "rev-parse", ref)
            break
        except GateRunError:
            continue
    try:
        aligned = commit == base or git(control, "merge-base", base, commit) == base
    except GateRunError:
        aligned = False
    paths = _changed_paths(worktree, base, commit) if aligned else _changed_paths(worktree, commit, commit)
    top_resolved = worktree.resolve()
    project_resolved = project.resolve()
    prefix = (project_resolved.relative_to(top_resolved).as_posix() + "/") if project_resolved != top_resolved else ""
    inside = [path[len(prefix) :] for path in paths if not prefix or path.startswith(prefix)]
    outside = [path for path in paths if prefix and not path.startswith(prefix)]
    dirty = bool(git(worktree, "status", "--porcelain", "--untracked-files=all"))
    tier: str
    m2_tier: str
    groups: tuple[str, ...]
    reasons: tuple[str, ...]
    if not aligned:
        tier, m2_tier = "L3", "core"
        groups = ALL_GATE_GROUPS
        reasons = ("候选不是基于当前 main，预览按 L3 失败关闭",)
    else:
        decision = classify_gate_tier(
            inside,
            project=_trusted_rules_project(control, project),
            outside_changes=outside,
        )
        tier, m2_tier = decision.tier, decision.m2_tier
        groups = decision.recommended_groups
        reasons = decision.reasons
    if tier == "L1":
        executors: tuple[str, ...] = ()
        next_step = "直接 gate precheck（L1 本地闭环）"
    elif tier == "L2":
        executors = ("github", "local（需用户确认）")
        next_step = "gate start（GitHub L2；不可用时经用户确认切本机按组兜底）"
    else:
        executors = ("github", "local（需用户确认）")
        next_step = "gate start（GitHub L3；不可用时经用户确认切本机）"
    if not aligned:
        next_step = "先把 main 合进工位，再重新预览"
    elif dirty:
        next_step = "先提交候选；未提交差异仅供预览，不能作为派发凭证"
    return GatePreview(
        worktree=str(worktree),
        commit=commit,
        base=base,
        dirty=dirty,
        aligned=aligned,
        tier=tier,
        m2_tier=m2_tier,
        groups=tuple(groups),
        reasons=tuple(reasons),
        executors=executors,
        next_step=next_step,
    )


@dataclass(frozen=True)
class Observation:
    state: str
    handle: str = ""
    detail: str = ""


class Executor(Protocol):
    def launch(self, attempt: GateAttempt, candidate: GateCandidate) -> Observation: ...
    def inspect(self, attempt: GateAttempt, candidate: GateCandidate) -> Observation: ...
    def stop(self, attempt: GateAttempt) -> None: ...


class GateTaskService:
    def __init__(self, store: GateTaskStore, cloud: Executor, local: Executor) -> None:
        self.store = store
        self.executors = {"github": cloud, "local": local}

    def start(self, candidate: GateCandidate) -> GateAttempt:
        if candidate.tier == "L2":
            existing_full = self.store.latest(candidate.as_full().key)
            if existing_full is not None:
                refreshed = self.status(existing_full.id)
                if refreshed.state in {"queued", "running", "passed"}:
                    return refreshed
        attempt, new = self.store.reserve(candidate.key, "github")
        return self._launch(attempt, candidate) if new else self.status(attempt.id)

    def status(self, attempt_id: str) -> GateAttempt:
        attempt = self._get(attempt_id)
        if attempt.state in TERMINAL:
            return attempt
        candidate = GateCandidate.from_key(attempt.key)
        result = self.executors[attempt.backend].inspect(attempt, candidate)
        return self.store.observe(attempt, result.state, result.handle, result.detail)

    def current(self, candidate: GateCandidate) -> GateAttempt | None:
        if candidate.tier == "L2":
            existing_full = self.store.latest(candidate.as_full().key)
            if existing_full is not None:
                refreshed_full = self._refresh_attempt(existing_full, candidate.as_full())
                if refreshed_full.state in {"queued", "running", "passed"}:
                    return refreshed_full
        attempt = self.store.latest(candidate.key)
        if attempt is None:
            return None
        return self._refresh_attempt(attempt, candidate)

    def _refresh_attempt(self, attempt: GateAttempt, candidate: GateCandidate) -> GateAttempt:
        attempt = self.status(attempt.id)
        if attempt.backend == "local" and attempt.state == "passed":
            result = self.executors["local"].inspect(attempt, candidate)
            if result.state != "passed" or result.detail != attempt.detail:
                raise GateRunError("本机门禁的原始日志或摘要无法按原凭证复核")
        return attempt

    def stop(self, attempt_id: str) -> GateAttempt:
        attempt = self.status(attempt_id)
        if attempt.state in TERMINAL:
            return attempt
        if not attempt.handle:
            raise GateRunError("尚无法确认执行端已接单，不能请求停止。请先查状态")
        self.executors[attempt.backend].stop(attempt)
        return self.status(attempt.id)

    def retry(
        self, attempt_id: str, candidate: GateCandidate, *, local: bool = False, approval: str = ""
    ) -> GateAttempt:
        previous = self.status(attempt_id)
        if candidate.key != previous.key:
            raise GateRunError("候选、main 或门禁规则已变更。请用 gate start 登记新任务")
        if local and candidate.tier not in {"L2", "L3"}:
            raise GateRunError(f"本机执行端仅支持 L2 或 L3 门禁，不支持 {candidate.tier}")
        if local and candidate.tier == "L2" and not candidate.groups:
            raise GateRunError("L2 本机按组门禁缺少预期测试组清单")
        if previous.state not in {"failed", "stopped", "unavailable"}:
            raise GateRunError(f"当前状态 {previous.state} 无法重试")
        if local and (
            (previous.state not in {"stopped", "unavailable"}
             and not (previous.backend == "local" and previous.state == "failed"))
            or not re.fullmatch(r"user-confirmation:[^\s]+", approval)
        ):
            raise GateRunError("本机切换需要已确认停止或不可用的执行端，以及用户确认引用")
        attempt, new = self.store.reserve(
            candidate.key, "local" if local else "github", previous_id=previous.id, approval=approval
        )
        return self._launch(attempt, candidate) if new else self.status(attempt.id)

    def _get(self, attempt_id: str) -> GateAttempt:
        attempt = self.store.get(attempt_id)
        if attempt is None:
            raise GateRunError(f"找不到门禁任务 {attempt_id}")
        return attempt

    def _launch(self, attempt: GateAttempt, candidate: GateCandidate) -> GateAttempt:
        result = self.executors[attempt.backend].launch(attempt, candidate)
        # Concurrent status checks may already have learned the execution handle.
        current = self._get(attempt.id)
        if current.state != "unknown" or current.handle:
            return current
        return self.store.observe(current, result.state, result.handle, result.detail)


def _json_file(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _github_unreachable(error: str) -> bool:
    return bool(re.search(
        r"no such host|could not resolve|connection refused|network is unreachable|"
        r"timeout|HTTP (?:429|5[0-9]{2})",
        error,
        re.IGNORECASE,
    ))


class GitHubGateExecutor:
    def __init__(
        self,
        root: Path,
        worktree: Path | None = None,
        *,
        precheck: Callable[[Path, GateCandidate], tuple[bool, str]] | None = None,
    ) -> None:
        self.root = root
        self.worktree = worktree
        self._precheck = precheck

    def _presubmit_cache_path(self) -> Path:
        return self.root / ".auto-pm/reports/gate-tasks/presubmit_cache.json"

    def _load_presubmit_cache(self) -> dict[str, dict[str, Any]]:
        path = self._presubmit_cache_path()
        if not path.is_file():
            return {}
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(loaded, dict):
            return {}
        return {
            str(k): v for k, v in loaded.items() if isinstance(v, dict)
        }

    def _save_presubmit_cache(self, entries: dict[str, dict[str, Any]]) -> None:
        path = self._presubmit_cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")

    def _run_presubmit(self, candidate: GateCandidate) -> tuple[bool, str]:
        if self._precheck is not None:
            return self._precheck(self.worktree or self.root, candidate)
        if self.worktree is None:
            return True, ""
        cache_key = f"{candidate.base}:{candidate.commit}:{candidate.tree}"
        cached = self._load_presubmit_cache()
        hit = cached.get(cache_key)
        if isinstance(hit, dict) and hit.get("passed") is True:
            return True, ""
        out_dir = (
            self.root
            / ".auto-pm/reports/gate-tasks/presubmit"
            / f"{candidate.commit[:12]}-{candidate.tree[:12]}"
        )
        try:
            report = PrecheckService().run(
                self.worktree, base="main", out_dir=out_dir, defer_full=True
            )
        except (GateRunError, OSError, subprocess.SubprocessError) as error:
            return False, f"上云前本地快检无法完成（未派发云端）：{error}"
        steps_by_name = {step.name: step for step in report.steps}
        failures: list[str] = []
        for required in ("ruff", "mypy"):
            step = steps_by_name.get(required)
            if step is None:
                failures.append(f"{required} 缺失")
            elif step.verdict != "PASS":
                detail = step.why or f"状态 {step.verdict}"
                log_note = f"，日志 {step.log}" if step.log else ""
                failures.append(f"{required} {step.verdict}（{detail}{log_note}）")
        records_step = steps_by_name.get("records")
        if records_step is not None and records_step.verdict != "PASS":
            detail = records_step.why or f"状态 {records_step.verdict}"
            log_note = f"，日志 {records_step.log}" if records_step.log else ""
            failures.append(f"records {records_step.verdict}（{detail}{log_note}）")
        if failures:
            return False, "上云前本地快检未通过（未派发云端）：" + "；".join(failures)
        cached[cache_key] = {
            "passed": True,
            "base": candidate.base,
            "commit": candidate.commit,
            "tree": candidate.tree,
            "out_dir": str(out_dir),
        }
        try:
            self._save_presubmit_cache(cached)
        except OSError:
            pass
        return True, ""

    def _disabled(self) -> bool:
        path = self.root / ".auto-pm/reports/local_merge/github_mode.json"
        return path.is_file() and _json_file(path).get("mode") == "关"

    def _repo(self) -> str:
        remote = git(self.root, "remote", "get-url", "origin").removesuffix(".git")
        match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+)", remote)
        if not match:
            raise GateRunError("origin 未指向 github.com 仓库")
        return match[1]

    def _gh(self, *args: str) -> subprocess.CompletedProcess[str]:
        return run_command(self.root, ["gh", *args, "--repo", self._repo()])

    @staticmethod
    def _title(attempt: GateAttempt, candidate: GateCandidate) -> str:
        return f"gate-full {attempt.id} {candidate.commit}"

    @staticmethod
    def _supports_tasks(encoded: str, *, tier: str = "L3") -> bool:
        try:
            workflow = base64.b64decode(encoded).decode("utf-8")
        except ValueError:
            return False
        base_ok = "      task_id:" in workflow and "      candidate_sha:" in workflow and "      base_sha:" in workflow
        if tier == "L2":
            return base_ok and "      requested_tier:" in workflow
        return base_ok

    def launch(self, attempt: GateAttempt, candidate: GateCandidate) -> Observation:
        try:
            if self._disabled():
                return Observation("unavailable", detail="GitHub 档位为关，尚未派发")
            repo = self._repo()
        except (GateRunError, ValueError, OSError, subprocess.TimeoutExpired) as error:
            return Observation("failed", detail=f"GitHub 配置无法核对，尚未派发：{error}")
        try:
            probe = run_command(self.root, ["gh", "api", f"repos/{repo}/branches/main", "--jq", ".commit.sha"])
        except (FileNotFoundError, subprocess.TimeoutExpired):
            return Observation("unavailable", detail="GitHub CLI 不可用或只读探测超时，尚未派发")
        if probe.returncode:
            if _github_unreachable(probe.stderr):
                return Observation("unavailable", detail="GitHub 只读探测确认无法连接，尚未派发")
            return Observation("failed", detail="GitHub 只读探测失败，请检查 gh 登录和仓库权限")
        if probe.stdout.strip() != candidate.base:
            return Observation("failed", detail="远端 main 和候选基线不同，请先核对同步")
        try:
            target = run_command(self.root, ["gh", "api", f"repos/{repo}/git/commits/{candidate.commit}", "--jq", ".tree.sha"])
            workflow = run_command(self.root, [
                "gh", "api", f"repos/{repo}/contents/.github/workflows/{WORKFLOW}?ref={candidate.base}",
                "--jq", ".content",
            ])
        except (OSError, subprocess.TimeoutExpired):
            return Observation("unavailable", detail="只读候选探测失败，尚未派发")
        if any(result.returncode and _github_unreachable(result.stderr) for result in (target, workflow)):
            return Observation("unavailable", detail="GitHub 候选只读探测中断，尚未派发")
        if target.returncode or target.stdout.strip() != candidate.tree:
            return Observation("failed", detail="GitHub 上找不到该候选及其 Git tree，请先推送候选分支")
        if workflow.returncode or not self._supports_tasks(workflow.stdout, tier=candidate.tier):
            if candidate.tier == "L2":
                return Observation(
                    "failed",
                    detail="GitHub main 的 gate-full 尚不支持 L2 分档（请先合入支持 requested_tier 的工作流或加 --full）",
                )
            return Observation("failed", detail="GitHub main 的 gate-full 尚不支持驾驶舱任务号")
        presubmit_ok, presubmit_detail = self._run_presubmit(candidate)
        if not presubmit_ok:
            return Observation("failed", detail=presubmit_detail or "上云前本地快检未通过（未派发云端）")
        dispatch_args = [
            "workflow", "run", WORKFLOW, "--ref", "main",
            "-f", f"task_id={attempt.id}", "-f", f"candidate_sha={candidate.commit}",
            "-f", f"base_sha={candidate.base}",
        ]
        if candidate.tier == "L2":
            dispatch_args.extend(["-f", "requested_tier=L2"])
        try:
            result = self._gh(*dispatch_args)
        except (OSError, subprocess.TimeoutExpired):
            return Observation("unknown", detail="派发结果未知；按任务号对账后才可以重跑")
        if result.returncode:
            if re.search(r"HTTP (400|401|403|404|422|429)\b", result.stderr):
                return Observation("failed", detail="GitHub 明确拒绝派发，请检查权限、工作流及候选输入")
            return Observation("unknown", detail="派发未获确认；按任务号对账后才可以重跑")
        return Observation("queued", detail="已提交派发，等待匹配运行号")

    def _find(self, attempt: GateAttempt, candidate: GateCandidate) -> dict[str, Any] | None:
        fields = "databaseId,displayTitle,headSha,status,conclusion,url"
        if attempt.handle:
            result = self._gh("run", "view", attempt.handle, "--json", fields)
        else:
            result = self._gh(
                "run", "list", "--workflow", WORKFLOW, "--event", "workflow_dispatch", "--branch", "main",
                "--limit", "100", "--json", fields,
            )
        if result.returncode:
            raise GateRunError("GitHub 暂时无法核对运行状态")
        data = json.loads(result.stdout)
        runs = [data] if attempt.handle else data
        matches = [row for row in runs if row["displayTitle"] == self._title(attempt, candidate)]
        if len(matches) > 1:
            raise GateRunError("任务号匹配多个 GitHub 运行，需要人工核对")
        return matches[0] if matches else None

    def inspect(self, attempt: GateAttempt, candidate: GateCandidate) -> Observation:
        if self._disabled():
            return Observation(attempt.state, detail="GitHub 档位为关，保留现有执行状态")
        try:
            run = self._find(attempt, candidate)
            if run is None:
                return Observation(attempt.state, detail="暂未发现匹配运行，保留现有执行状态")
            handle = str(run["databaseId"])
            if run["headSha"] != candidate.base and run["status"] == "completed":
                return Observation("failed", handle, "运行使用了不同的受信任工作流基线")
            if run["status"] != "completed":
                return Observation("running" if run["status"] == "in_progress" else "queued", handle, run["url"])
            if run["conclusion"] == "cancelled":
                return Observation("stopped", handle, run["url"])
            if run["conclusion"] != "success":
                return Observation("failed", handle, run["url"])
            return self._receipt(handle, candidate, run["url"])
        except (GateRunError, OSError, subprocess.TimeoutExpired, ValueError, KeyError) as error:
            return Observation(attempt.state, detail=str(error))

    def _receipt(self, handle: str, candidate: GateCandidate, url: str) -> Observation:
        artifact = (
            f"gate-verdict-l2-{candidate.commit[:12]}"
            if candidate.tier == "L2"
            else f"gate-verdict-{candidate.commit[:12]}"
        )
        with TemporaryDirectory(prefix="gate-receipt-") as temp:
            result = self._gh("run", "download", handle, "--name", artifact, "--dir", temp)
            if result.returncode:
                raise GateRunError("运行已结束，暂时无法下载判卷产物")
            path = Path(temp) / SUMMARY_FILE
            record = _json_file(path)
            digest = sha256_file(path)
        repo = self._repo()
        response = run_command(
            self.root, ["gh", "api", f"repos/{repo}/commits/{candidate.commit}/statuses", "--paginate", "--slurp"]
        )
        if response.returncode:
            raise GateRunError("暂时无法核对 GitHub 提交状态")
        expected_context = "gate-l2" if candidate.tier == "L2" else "gate-full"
        matches = [
            status for page in json.loads(response.stdout) for status in page
            if status["context"] == expected_context and status["target_url"] == url
            and status.get("creator", {}).get("login") == "github-actions[bot]"
        ]
        if not digest or not matches or matches[0]["state"] != "success":
            return Observation("failed", handle, "GitHub 判卷、插件结果或候选指纹不匹配")
        if candidate.tier == "L2":
            allowed_descriptions = {
                f"PASS: verdict PASS tier L2 sha256 {digest}, plugin skipped",
                f"PASS: verdict PASS tier L2 sha256 {digest}, plugin success",
            }
            raw_results = record.get("results")
            results_ok = (
                isinstance(raw_results, dict)
                and bool(raw_results)
                and set(raw_results) == set(candidate.groups)
                and all(isinstance(v, dict) and v.get("verdict") == "PASS" for v in raw_results.values())
            )
            if (
                matches[0]["description"] in allowed_descriptions
                and record.get("tier") == "L2"
                and record.get("verdict") == "PASS"
                and record.get("commit") == candidate.commit
                and record.get("commit_end") == candidate.commit
                and record.get("complete") is False
                and record.get("manifest_sha256") == candidate.manifest
                and tuple(record.get("expected_groups") or ()) == candidate.groups
                and not record.get("reasons")
                and results_ok
            ):
                return Observation("passed", handle, json.dumps({"url": url, "sha256": digest, "tier": "L2"}))
            return Observation("failed", handle, "GitHub L2 判卷、分组或候选指纹不匹配")
        if (
            matches[0]["description"] == f"PASS: verdict PASS sha256 {digest}, plugin success"
            and record.get("verdict") == "PASS" and record.get("commit") == candidate.commit
            and record.get("commit_end") == candidate.commit and record.get("complete") is True
            and record.get("manifest_sha256") == candidate.manifest
            and record.get("tier", "L3") == "L3"
        ):
            return Observation("passed", handle, json.dumps({"url": url, "sha256": digest}))
        return Observation("failed", handle, "GitHub 判卷、插件结果或候选指纹不匹配")

    def stop(self, attempt: GateAttempt) -> None:
        if self._disabled() or self._gh("run", "cancel", attempt.handle).returncode:
            raise GateRunError("GitHub 未确认停止请求，请查任务状态")


def _default_available_memory() -> int | None:
    snapshot = memory_preflight.read_commit()
    return None if snapshot is None else snapshot.available


def _running_step_detail(folder: Path, current_step: str) -> str:
    """Enrich static ``groups`` step with live per-group progress from ``evidence/gate_summary.json``."""
    if current_step != "groups":
        return current_step
    summary_path = folder / "evidence" / SUMMARY_FILE
    if not summary_path.is_file():
        return current_step
    try:
        summary = _json_file(summary_path)
    except (OSError, ValueError):
        return current_step
    groups_run = summary.get("groups_run")
    results = summary.get("results")
    if not isinstance(groups_run, list) or not groups_run or not isinstance(results, dict):
        return current_step
    total = len(groups_run)
    done = sum(1 for name in groups_run if name in results)
    passed = sum(
        1
        for name in groups_run
        if isinstance(results.get(name), dict) and results[name].get("verdict") == "PASS"
    )
    failed = done - passed
    next_group = next((str(name) for name in groups_run if name not in results), "")
    parts = [f"{done}/{total} 已完成", f"{passed} 通过"]
    if failed:
        parts.append(f"{failed} 失败")
    progress = "，".join(parts)
    if next_group:
        return f"groups ({progress}；进行中：{next_group})"
    return f"groups ({progress})"


class LocalGateExecutor:
    def __init__(
        self,
        root: Path,
        worktree: Path | None = None,
        plugin: Path | None = None,
        *,
        available_memory: Callable[[], int | None] | None = None,
    ) -> None:
        self.root = root
        self.worktree = worktree
        self.plugin = plugin
        self._available_memory = available_memory or _default_available_memory

    def _folder(self, attempt: GateAttempt) -> Path:
        return self.root / ".auto-pm/reports/gate-tasks" / attempt.id

    def _runner(self, attempt: GateAttempt, command: str, *args: str) -> subprocess.CompletedProcess[str]:
        script = project_dir_in(self.root) / "scripts/long_gate.py"
        return run_command(self.root, [
            sys.executable, "-B", str(script), command, "--config", str(self._folder(attempt) / "task.json"), *args
        ])

    @staticmethod
    def _check_os() -> tuple[bool, str]:
        if os.name != "nt":
            return False, "本机门禁需要 Windows 交互式登录账户"
        return True, "Windows 交互环境就绪"

    def _check_plugin(self) -> tuple[bool, str]:
        if self.plugin is None or sha256_file(self.plugin) != LSP_SHA256:
            return False, "离线 Siemens LSP 缺失或 SHA-256 不匹配，请给出锁定版本的 --siemens-lsp"
        return True, f"离线 Siemens LSP SHA-256 匹配（{self.plugin}）"

    def _check_go(self) -> tuple[bool, str]:
        go = find_on_path("go")
        if go is None or run_command(self.root, [go, "version"]).returncode:
            return False, "离线 Go 工具链不可用"
        return True, f"离线 Go 工具链就绪（{go}）"

    @staticmethod
    def _check_python_version() -> tuple[bool, str]:
        if sys.version_info[:2] != (3, 12):
            return False, "离线 Python 需要 3.12"
        return True, f"Python {sys.version_info[0]}.{sys.version_info[1]}"

    def _check_pip_lock(self, lock_base: Path) -> tuple[bool, str]:
        lock_file = lock_base / LOCK
        if not lock_file.is_file():
            return False, f"找不到离线 Python 依赖锁定表：{lock_file}"
        locked = lock_file.read_text(encoding="utf-8").splitlines()
        expected = {row.lower() for row in locked if row and not row.lstrip().startswith("#")}
        installed = run_command(self.root, [sys.executable, "-m", "pip", "freeze", "--all"])
        if installed.returncode or expected.difference(installed.stdout.lower().splitlines()):
            return False, "离线 Python 依赖未按候选锁定表安装"
        return True, "Python 依赖符合锁定表"

    def _check_pip_check(self) -> tuple[bool, str]:
        if run_command(self.root, [sys.executable, "-m", "pip", "check"]).returncode:
            return False, "离线 Python 依赖一致性检查失败"
        return True, "pip check 一致性通过"

    @staticmethod
    def _check_memory(jobs: int, avail: int | None) -> tuple[bool, str]:
        needed = memory_for_jobs(jobs)
        mode_label = "全量" if jobs >= LOCAL_FULL_GATE_JOBS else "分组"
        if avail is None:
            return (
                False,
                f"无法读取本机可用物理内存，拒绝启动 {jobs} 路本机{mode_label}门禁（请优先使用云端 GitHub 门禁）",
            )
        if avail < needed:
            return (
                False,
                f"本机可用物理内存不足：{jobs} 路本机{mode_label}门禁需要至少 {needed / 2**30:.1f} GiB，"
                f"当前仅剩 {avail / 2**30:.1f} GiB（请关闭占用内存较大的程序，或优先使用云端 GitHub 门禁）",
            )
        return True, f"可用 {avail / 2**30:.1f} GiB（满足 {jobs} 路{mode_label}阈值 {needed / 2**30:.1f} GiB）"

    def doctor(
        self, *, l2_jobs: int = LOCAL_L2_GATE_JOBS, l3_jobs: int = LOCAL_FULL_GATE_JOBS
    ) -> dict[str, Any]:
        """Read-only environment readiness check for offline L2 (no plugin) and L3 (with plugin)."""
        avail = self._available_memory()
        lock_base = self.worktree if self.worktree is not None else self.root
        raw_checks: list[tuple[str, str, bool, str]] = [
            ("os", "common", *self._check_os()),
            ("python_version", "common", *self._check_python_version()),
            ("pip_lock", "common", *self._check_pip_lock(lock_base)),
            ("pip_check", "common", *self._check_pip_check()),
            ("memory_l2", "l2", *self._check_memory(l2_jobs, avail)),
            ("siemens_lsp", "l3", *self._check_plugin()),
            ("go", "l3", *self._check_go()),
            ("memory_l3", "l3", *self._check_memory(l3_jobs, avail)),
        ]
        checks = [
            {"name": name, "scope": scope, "ok": ok, "detail": detail}
            for name, scope, ok, detail in raw_checks
        ]
        l2_missing = [
            entry["detail"] for entry in checks if not entry["ok"] and entry["scope"] in {"common", "l2"}
        ]
        l3_missing = [
            entry["detail"] for entry in checks if not entry["ok"] and entry["scope"] in {"common", "l3"}
        ]
        return {
            "ready_l2": not l2_missing,
            "ready_l3": not l3_missing,
            "l2_jobs": l2_jobs,
            "l3_jobs": l3_jobs,
            "available_memory_bytes": avail,
            "l2_required_memory_bytes": memory_for_jobs(l2_jobs),
            "l3_required_memory_bytes": memory_for_jobs(l3_jobs),
            "l2_missing": l2_missing,
            "l3_missing": l3_missing,
            "checks": checks,
        }

    def _preflight(
        self, *, require_plugin: bool = True, jobs: int = LOCAL_FULL_GATE_JOBS
    ) -> str:
        checks: list[Callable[[], tuple[bool, str]]] = [self._check_os]
        if require_plugin:
            checks.extend([self._check_plugin, self._check_go])
        checks.append(self._check_python_version)
        for check in checks:
            ok, detail = check()
            if not ok:
                return detail
        if self.worktree is None:
            return "缺少候选工位"
        ok_lock, detail_lock = self._check_pip_lock(self.worktree)
        if not ok_lock:
            return detail_lock
        ok_pip, detail_pip = self._check_pip_check()
        if not ok_pip:
            return detail_pip
        ok_mem, detail_mem = self._check_memory(jobs, self._available_memory())
        return "" if ok_mem else detail_mem

    def launch(self, attempt: GateAttempt, candidate: GateCandidate) -> Observation:
        if candidate.tier not in {"L2", "L3"}:
            return Observation("failed", detail=f"本机执行端仅支持 L2 或 L3 门禁，不支持 {candidate.tier}")
        if candidate.tier == "L2" and not candidate.groups:
            return Observation("failed", detail="本机 L2 门禁缺少预期测试组清单")
        require_plugin = _requires_plugin(candidate)
        jobs = _local_jobs_for(candidate)
        folder = self._folder(attempt)
        worktree, plugin = self.worktree, self.plugin
        try:
            refusal = self._preflight(require_plugin=require_plugin, jobs=jobs)
            if refusal or worktree is None or (require_plugin and plugin is None):
                return Observation("unavailable", detail=refusal or "缺少候选工位或离线 Siemens LSP")
            if GateCandidate.from_worktree(self.root, worktree, full=(candidate.tier == "L3")) != candidate:
                return Observation("failed", detail="本机派发前候选已变更")
            folder.mkdir(parents=True)
            project = project_dir_in(worktree)
            evidence = folder / "evidence"
            fingerprint: dict[str, Any] = {
                "git_worktree": str(worktree),
                "expected_commit": candidate.commit,
            }
            if require_plugin and plugin is not None:
                fingerprint["plugin"] = {"path": str(plugin), "sha256": LSP_SHA256}
            groups_argv = [
                sys.executable, "-B", str(self.root / "main.py"), "gate", "run",
                "--worktree", str(worktree), "--out", str(evidence), "--jobs", str(jobs),
            ]
            if candidate.tier == "L2":
                groups_argv.extend(["--only", ",".join(candidate.groups), "--allow-partial-exit"])
            steps: list[dict[str, Any]] = [
                {
                    "name": "groups",
                    "cwd": str(self.root),
                    "argv": groups_argv,
                    "timeout_s": 36000,
                    "stop_on_fail": True,
                },
            ]
            if require_plugin and plugin is not None:
                steps.append(
                    {
                        "name": "plugin",
                        "cwd": str(project),
                        "env": {"AUTO_PM_SIEMENS_LSP": str(plugin), "AUTO_PM_REQUIRE_SIEMENS_LSP": "1"},
                        "argv": [
                            sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                            "-o", "addopts=", "--basetemp", str(folder / "plugin-tests"),
                            "tests/e2e/test_pmf_template_plc.py", "-k", "plugin",
                        ],
                    }
                )
            prefix = "gate-l2" if candidate.tier == "L2" else "gate-full"
            config = {
                "name": f"{prefix}-{attempt.id}",
                "root": str(self.root),
                "out_dir": str(folder / "runner"),
                "env_allow": sorted(ENV_ALLOW),
                "env": child_environment({}),
                "fingerprint": fingerprint,
                "steps": steps,
            }
            (folder / "task.json").write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")
        except (OSError, ValueError, GateRunError, subprocess.TimeoutExpired) as error:
            return Observation("unavailable", detail=f"本机预检失败，尚未派发：{error}")
        try:
            result = self._runner(attempt, "launch", "--wait", "8")
        except (OSError, subprocess.TimeoutExpired):
            return Observation("unknown", attempt.id, "计划任务派发结果未知")
        if result.returncode == 4:  # long_gate refuses on memory/lease preflight before registering a task
            return Observation("unavailable", detail=result.stdout.strip())
        return Observation("running" if result.returncode == 0 else "unknown", attempt.id, result.stdout.strip())

    def inspect(self, attempt: GateAttempt, candidate: GateCandidate) -> Observation:
        folder = self._folder(attempt)
        if not (folder / "task.json").is_file():
            return Observation(attempt.state, detail="尚无本机执行记录")
        try:
            result = self._runner(attempt, "status")
            if result.returncode:
                raise GateRunError("计划任务状态不可读")
            status = json.loads(result.stdout)
            if status.get("runner_alive"):
                step = str(status.get("current_step") or "正在收尾")
                return Observation("running", attempt.id, _running_step_detail(folder, step))
            if status.get("result") == "STOPPED":
                return Observation("stopped", attempt.id, str(status.get("reason") or "已停止"))
            if status.get("result") == "DONE":
                expected_steps = {"groups", "plugin"} if _requires_plugin(candidate) else {"groups"}
                done_steps = {str(step) for step in (status.get("done") or ())}
                if done_steps != expected_steps or status.get("todo") or status.get("failed_steps"):
                    return Observation("failed", attempt.id, "有检查缺失或未通过")
                return self._receipt(attempt, candidate, folder)
            if status.get("result") in {"FAILED", "HARD_STOP_LEASE", "LEASE_FAILED_AT_START", "ROUND_TIMEOUT"}:
                return Observation("failed", attempt.id, str(status.get("reason") or "执行失败"))
            if (
                status.get("scheduler_state") in {"Ready", "Disabled"}
                and status.get("scheduler_exit") not in (None, 0x41303, 0x41301, 0x41305)
                and (status.get("scheduler_started") or status.get("scheduler_exit") != 0)
            ):
                return Observation("failed", attempt.id, f"计划任务退出码 {status['scheduler_exit']}，未生成判卷凭证")
            return Observation("unknown", attempt.id, "计划任务未返回结束凭证")
        except (GateRunError, OSError, subprocess.TimeoutExpired, ValueError) as error:
            return Observation(attempt.state, detail=str(error))

    @staticmethod
    def _receipt(attempt: GateAttempt, candidate: GateCandidate, folder: Path) -> Observation:
        require_plugin = _requires_plugin(candidate)
        evidence = folder / "evidence"
        summary = GateRunService().judge_dir(evidence)
        summary_sha = sha256_file(evidence / SUMMARY_FILE)
        config_sha = sha256_file(folder / "task.json")
        if not summary_sha or not config_sha:
            return Observation("failed", attempt.id, "本机门禁摘要或任务配置缺失")
        common_ok = (
            summary.commit == candidate.commit
            and summary.commit_end == candidate.commit
            and summary.git_dirty is False
            and summary.git_dirty_end is False
            and not summary.ignored_code
            and summary.manifest_sha256 == candidate.manifest
        )
        if not common_ok:
            return Observation("failed", attempt.id, "本机判卷、工作树清洁状态或候选指纹不匹配")
        plugin_artifacts: dict[str, str] = {}
        if require_plugin:
            plugin_log = folder / "runner/plugin.txt"
            counts = pytest_counts(plugin_log) or {}
            plugin_exit = folder / "runner/plugin.exit"
            plugin_log_sha = sha256_file(plugin_log)
            plugin_exit_sha = sha256_file(plugin_exit)
            try:
                plugin_exit_ok = plugin_exit.read_text(encoding="utf-8").strip() == "0"
            except OSError:
                plugin_exit_ok = False
            if (
                not plugin_log_sha
                or not plugin_exit_sha
                or not plugin_exit_ok
                or counts.get("passed", 0) <= 0
                or counts.get("skipped", 0) != 0
            ):
                return Observation("failed", attempt.id, "本机 Siemens LSP 插件结果不匹配")
            plugin_artifacts = {
                "plugin_log_sha256": plugin_log_sha,
                "plugin_exit_sha256": plugin_exit_sha,
            }

        if candidate.tier == "L2":
            l2_ok = (
                bool(candidate.groups)
                and summary.verdict in {"PARTIAL", "PASS"}
                and tuple(summary.groups_run) == candidate.groups
                and set(summary.results) == set(candidate.groups)
                and all(r.verdict == "PASS" for r in summary.results.values())
                and set(summary.reasons) <= {"组不齐全"}
            )
            if l2_ok:
                payload: dict[str, Any] = {
                    "sha256": summary_sha,
                    **plugin_artifacts,
                    "config_sha256": config_sha,
                    "folder": str(folder),
                    "tier": "L2",
                    "groups": list(candidate.groups),
                }
                return Observation("passed", attempt.id, json.dumps(payload))
            return Observation("failed", attempt.id, "本机 L2 分组判卷、清洁状态或候选指纹不匹配")

        if summary.verdict == "PASS" and summary.complete is True:
            full_payload: dict[str, Any] = {
                "sha256": summary_sha,
                **plugin_artifacts,
                "config_sha256": config_sha,
                "folder": str(folder),
            }
            return Observation("passed", attempt.id, json.dumps(full_payload))
        return Observation("failed", attempt.id, "本机判卷、Siemens LSP 插件结果或候选指纹不匹配")

    def stop(self, attempt: GateAttempt) -> None:
        if self._runner(attempt, "stop").returncode:
            raise GateRunError("计划任务未确认停止请求")


def open_gate_task_service(
    root: Path, worktree: Path | None = None, plugin: Path | None = None,
) -> GateTaskService:
    """Compose the ledger and executors at the application boundary."""
    return GateTaskService(
        GateTaskStore(root), GitHubGateExecutor(root, worktree), LocalGateExecutor(root, worktree, plugin)
    )


def task_record(attempt: GateAttempt) -> dict[str, Any]:
    record = asdict(attempt)
    record["candidate"] = json.loads(record.pop("key"))
    return record
