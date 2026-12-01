"""The real ports for the one-command deploy (D-146 card 6a): ledger, release operations and the post-switch self-checks.

``release_deploy.deploy`` only knows three small interfaces.  This module fills them in with the real thing, still without a command
line switch (that is card 6b), so nothing here is reachable from ``main.py`` yet.

* **Reads of the ledger are in-process and strictly read-only** (change orders, Work, Run, Checkpoint, Decision file): the cockpit has no
  ``show`` commands for Work, Run or Checkpoint.  **Every write goes through ``main.py``** in a subprocess, the same commands the
  hand-written script ran, so all cockpit guards apply.
* A change order is recognised as this release's by an exact ``RELEASE=<id>`` item in its references (``release_ledger.pick_change``).
* The self-check set is the list the 69b7ed6 deploy ran plus the two later additions (pre-commit dry run, event chain drill; the ruling of
  2026-11-08 — three earlier deploys had skipped them).  Their definitions come from the hand-written deploy scripts (d07p_deploy.sh) and
  the rel7 evidence; the drill script itself is a local file, so its path is a required argument.  Nothing passes by default: a missing
  hook, a dirty index, a missing script or an unreadable result is a failure.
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
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from auto_pm.application.core import release_deploy as rd
from auto_pm.application.core import release_ops as ops
from auto_pm.application.core.memory_gate_arming import disarm_this_process
from auto_pm.application.core.release_deploy import REQUIRED_SELF_CHECKS, DeployError, SelfCheck
from auto_pm.application.core.release_deploy_check import (
    CONTAINER,
    EVIDENCE_PREFIX,
    Preflight,
    check_release_slot,
    exact_tree_ok,
    original_pointers,
)
from auto_pm.application.core.release_ledger import PROJECT_ID, DeployPlan, LedgerError, pick_change
from auto_pm.contracts.continuity import CheckpointItem
from auto_pm.infrastructure.continuity_store import ContinuityStore, ContinuityStoreError

COMMAND_TIMEOUT_SECONDS = 300
HELP_COMMANDS = (
    "pm handoff", "pm takeover", "pm orient", "continuity run reclaim", "continuity lease record-holder", "gui",
    "long-run", "pm state-backup", "pm triage", "claim", "pr", "release",
)

Runner = Callable[[Sequence[str]], tuple[int, str]]
Exec = Callable[[Sequence[str], Path], tuple[int, str]]
LEDGER_CLEAN = "台账缺失: 0 条, 台账多余(孤儿): 0 条, 状态不一致: 0 条"


def run_process(argv: Sequence[str], cwd: Path, *, timeout: int = COMMAND_TIMEOUT_SECONDS) -> tuple[int, str]:
    """Run any program in ``cwd``; returns ``(exit code, stdout + stderr)``."""

    try:
        done = subprocess.run(  # noqa: S603 - fixed argv, no shell
            list(argv), cwd=cwd, capture_output=True, text=True, encoding="utf-8",
            errors="replace",  # lenient-decode: 子进程输出只用来展示和解析，不当作数据真源
            timeout=timeout, check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return 255, str(error)
    return done.returncode, (done.stdout or "") + (done.stderr or "")



def hook_dry_run(root: Path, execute: Exec = run_process) -> tuple[bool, str]:
    """Ask Git to run the real hook with Git's own tool environment."""
    code, staged = execute(["git", "diff", "--cached", "--name-only"], root)
    if code != 0 or staged.strip():
        return False, "控制根暂存区不是空的（或读不出），钩子干跑不可信"
    code, output = execute(["git", "hook", "run", "pre-commit"], root)
    return code == 0, f"exit={code}" if code == 0 else f"exit={code} {output.strip()[-240:]}"


def first_json_object(output: str) -> dict[str, Any] | None:
    """The first JSON object in a command's combined output.

    The launcher prints its own lines and the control root may print a sync warning before or after the JSON, so the output as a whole is
    not JSON; take the first ``{`` that starts a complete, non-empty object and ignore whatever surrounds it.
    """

    decoder = json.JSONDecoder()
    start = output.find("{")
    while start != -1:
        try:
            data, _end = decoder.raw_decode(output[start:])
        except ValueError:
            data = None
        if isinstance(data, dict) and data:
            return data
        start = output.find("{", start + 1)
    return None


class WiringError(RuntimeError):
    """The real ports cannot be built or used as asked."""


class ChangeReader(Protocol):
    def list_change_requests(self, project_id: str, status: str | None = None, domain: str | None = None) -> list[Any]: ...
    def get_change_request(self, change_number: str, project_id: str | None = None) -> Any: ...


class ContinuityReader(Protocol):
    def get_work(self, work_id: str) -> Any: ...
    def find_run(self, run_id: str) -> Any: ...
    def get_checkpoint(self, checkpoint_id: str) -> Any: ...


def cockpit_runner(control_root: Path, *, python: str = sys.executable, timeout: int = COMMAND_TIMEOUT_SECONDS) -> Runner:
    """Run ``main.py <args>`` in the control root; returns ``(exit code, stdout + stderr)``, never raises on a non-zero exit."""

    def run(args: Sequence[str]) -> tuple[int, str]:
        try:
            done = subprocess.run(  # noqa: S603 - fixed argv, no shell
                [python, str(control_root / "main.py"), *args], cwd=control_root, capture_output=True, text=True, encoding="utf-8",
                errors="replace",  # lenient-decode: 子进程输出只用来展示和解析编号，不当作数据真源
                timeout=timeout, check=False,
            )
        except (OSError, subprocess.SubprocessError) as error:
            return 255, str(error)
        return done.returncode, (done.stdout or "") + (done.stderr or "")

    return run


class CockpitLedgerPort:
    """``LedgerPort`` over the real cockpit: reads in-process (read-only), writes by subprocess."""

    def __init__(
        self,
        control_root: Path,
        *,
        run: Runner,
        changes: ChangeReader,
        store: ContinuityReader,
        station_opener: Callable[[Path], None] | None = None,
        station_cleaner: Callable[[Path], str] | None = None,
    ) -> None:
        self._root = Path(control_root)
        self._run = run
        self._changes = changes
        self._store = store
        self._open_station = station_opener or self._git_worktree
        self._clean_station = station_cleaner or self._remove_deploy_worktree

    def cli(self, *args: str) -> str:
        code, output = self._run(args)
        if code != 0:
            raise LedgerError(f"命令失败（退出码 {code}）：main.py {' '.join(args[:4])} … {output.strip()[-300:]}")
        return output

    def find_change(self, release_id: str) -> str:
        rows: list[tuple[str, str]] = []
        for summary in self._changes.list_change_requests(PROJECT_ID, domain="SCPT"):
            if getattr(summary, "business_nature", "") != "CFG":
                continue
            full = self._changes.get_change_request(summary.change_number, project_id=PROJECT_ID)
            if full is not None:
                rows.append((summary.change_number, str(full.references)))
        return pick_change(release_id, rows)

    def change_status(self, change_id: str) -> str:
        found = self._changes.get_change_request(change_id, project_id=PROJECT_ID)
        return "" if found is None else str(found.status)

    def decision_exists(self, decision_id: str) -> bool:
        return (self._root / ".auto-pm" / "decisions" / f"{decision_id}.json").is_file()

    def work_state(self, work_id: str) -> str | None:
        try:
            return str(self._store.get_work(work_id).state)
        except Exception as error:  # noqa: BLE001 - only "does not exist" means None; any other failure must surface
            if "不存在" in str(error):
                return None
            raise

    def run_state(self, run_id: str) -> str | None:
        found = self._store.find_run(run_id)
        return None if found is None else str(found.state)

    def read_checkpoint(self, checkpoint_id: str) -> CheckpointItem | None:
        try:
            return self._store.get_checkpoint(checkpoint_id)
        except ContinuityStoreError as error:
            if "不存在" in str(error):
                return None
            raise

    def checkpoint_exists(self, checkpoint_id: str) -> bool:
        return self.read_checkpoint(checkpoint_id) is not None

    def ensure_station(self, path: Path) -> None:
        if (Path(path) / ".git").exists():
            return
        self._open_station(Path(path))

    def cleanup_station(self, path: Path) -> str:
        """Best-effort removal of the clean detached ``deploy-<release_id>`` worktree after books close."""
        return self._clean_station(Path(path))

    def _git_worktree(self, path: Path) -> None:
        done = subprocess.run(  # noqa: S603, S607 - fixed argv, no shell
            ["git", "-c", "core.fsmonitor=false", "-C", str(self._root), "worktree", "add", "--detach", str(path), "HEAD"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",  # lenient-decode: 只展示失败原因
            timeout=COMMAND_TIMEOUT_SECONDS, check=False,
        )
        if done.returncode != 0:
            raise LedgerError(f"建不出部署工位 {path}：{done.stderr.strip()[-200:]}")

    def _remove_deploy_worktree(self, path: Path) -> str:
        """Remove a clean detached ``deploy-*`` worktree under ``.auto-pm/worktrees`` whose HEAD is on ``main``."""
        worktrees_root = (self._root / ".auto-pm" / "worktrees").resolve()
        try:
            resolved = path.resolve()
        except OSError:
            return ""
        if resolved.parent != worktrees_root or not resolved.name.startswith("deploy-") or not (resolved / ".git").exists():
            return ""
        code, status_out = run_process(
            ["git", "-c", "core.fsmonitor=false", "status", "--porcelain", "--untracked-files=all"],
            resolved,
        )
        if code != 0 or status_out.strip():
            return ""
        sym_code, _ = run_process(
            ["git", "-c", "core.fsmonitor=false", "symbolic-ref", "--quiet", "HEAD"],
            resolved,
        )
        if sym_code == 0:
            return ""  # attached branch: never remove automatically
        head_code, head_out = run_process(
            ["git", "-c", "core.fsmonitor=false", "rev-parse", "--verify", "HEAD"],
            resolved,
        )
        head_sha = head_out.strip()
        if head_code != 0 or not head_sha:
            return ""
        anc_code, _ = run_process(
            ["git", "-c", "core.fsmonitor=false", "merge-base", "--is-ancestor", head_sha, "refs/heads/main"],
            self._root,
        )
        if anc_code != 0:
            return ""
        rm_code, _ = run_process(
            ["git", "-c", "core.fsmonitor=false", "worktree", "remove", str(resolved)],
            self._root,
        )
        if rm_code != 0:
            return ""
        run_process(["git", "-c", "core.fsmonitor=false", "worktree", "prune"], self._root)
        return "station cleanup"


class ReleaseOpsAdapter:
    """``ReleaseOpsPort`` over ``release_ops``; any failure of a release operation reaches ``deploy`` as a ``DeployError``."""

    def __init__(self, root: Path, repo: Path, commit: str, release_id: str, identity: ops.Identity) -> None:
        self._root = Path(root)
        self._repo = Path(repo)
        self._commit = commit
        self._release_id = release_id
        self._identity = identity

    def active_release(self) -> str:
        return ops.pointer_release(ops.container_of(self._root), "active_release.json")

    def is_built(self, release_id: str) -> bool:
        return (ops.container_of(self._root) / "releases" / release_id).is_dir()

    def build(self) -> dict[str, Any]:
        try:
            return ops.build(self._root, self._repo, self._commit)
        except Exception as error:  # noqa: BLE001 - whatever build raised, the deploy stops with its own error type
            raise DeployError(f"构建未完成，尚未切换指针；请用 release status 核对候选目录与清单：{error}", pointers_moved=False) from error

    def previous_release(self) -> str:
        return ops.pointer_release(ops.container_of(self._root), "previous_release.json")

    def pointer_fingerprints(self) -> dict[str, str]:
        return ops.pointer_fingerprints(self._root)

    def switch_phase(self, backup: Path, old: str, pointers: dict[str, str] | None) -> str:
        try:
            return ops.switch_phase(self._root, self._release_id, old, backup, original_pointers=pointers, commit=self._commit)
        except (ops.ReleaseOpsError, OSError) as error:
            raise DeployError(f"无法核实指针与本次备份 {backup}，请运行 release status 核对：{error}") from error

    def switch(self, backup: Path, old: str, pointers: dict[str, str] | None) -> dict[str, Any]:
        disarm_this_process()
        return ops.switch(self._root, self._release_id, old, backup, self._identity, original_pointers=pointers, commit=self._commit)

    def rollback(self, backup: Path, pointers: dict[str, str] | None) -> dict[str, Any]:
        return ops.rollback(self._root, backup, self._identity, original_pointers=pointers)

    def manifest_entry_sha256(self, release_id: str) -> str:
        """The same digest ``build`` reports, read back from the manifest, so a resumed deploy still has it for the receipt."""

        try:
            manifest = json.loads((ops.container_of(self._root) / "deployment_manifest.json").read_text(encoding="utf-8"))
            entry = json.dumps(manifest["releases"][release_id], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        except (OSError, ValueError, KeyError, TypeError) as error:
            # deploy reads this only after the switch and the self-checks, so the pointers have moved (CHG-SCPT-2026-709: exit 4, not 2)
            raise DeployError(f"读不出清单里 {release_id} 的条目：{error}", pointers_moved=True) from error
        return hashlib.sha256(entry.encode("utf-8")).hexdigest()


def build_self_checks(
    *, root: Path, release_id: str, old_release: str, older_release: str, run: Runner, identity: ops.Identity,
    card_file: Path, drill_script: Path, execute: Exec = run_process,
) -> dict[str, SelfCheck]:
    """The full self-check set, keyed exactly by ``REQUIRED_SELF_CHECKS``.

    ``card_file`` is the implementation card the card precheck runs against; ``drill_script`` is the event-chain drill (a local file).
    Both must exist now, so a typo is refused before anything is switched.
    """

    for label, path in (("预检用的卡文件", card_file), ("事件链演练脚本", drill_script)):
        if not Path(path).is_file():
            raise WiringError(f"{label}不存在：{path}")
    baseline_path = Path(os.environ.get("AUTO_PM_RELEASE_BASELINE", ""))
    if not baseline_path.is_absolute():
        raise WiringError("请设置 AUTO_PM_RELEASE_BASELINE，指定部署方维护的项目验收基线 JSON 文件的绝对路径")
    try:
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WiringError(f"无法读取发布验收基线：{baseline_path}") from exc

    def required_projects(key: str) -> list[str]:
        projects = baseline.get(key) if isinstance(baseline, dict) else None
        if not isinstance(projects, list) or not projects or any(
            not isinstance(pid, str) or not re.fullmatch(r"[A-Z]{2,4}-[0-9]{4}-[0-9]{3}", pid)
            for pid in projects
        ):
            raise WiringError(f"验收基线字段 {key} 必须列出至少一个有效的预期项目编号")
        return list(dict.fromkeys(projects))

    smoke_projects = required_projects("smoke_projects")
    ledger_projects = required_projects("ledger_projects")
    container = ops.container_of(Path(root))
    checks: dict[str, SelfCheck] = {}

    def identity_check() -> tuple[bool, str]:
        seen = identity(Path(root))
        return ops._identity_matches(seen, release_id), json.dumps(seen, ensure_ascii=False, sort_keys=True)  # noqa: SLF001 - same rule as switch

    def help_check(command: str) -> SelfCheck:
        def check() -> tuple[bool, str]:
            code, output = run([*command.split(), "--help"])
            return code == 0, f"exit={code}" if code == 0 else f"exit={code} {output.strip()[-120:]}"
        return check

    def smoke_check(project: str) -> SelfCheck:
        def check() -> tuple[bool, str]:
            code, output = run(["pm", "orient", project, "--json"])
            if code != 0:
                return False, f"exit={code} {output.strip()[-120:]}"
            data = first_json_object(output)
            if data is None:
                return False, "orient 输出读不成 JSON"
            conflicts = data.get("conflicts") or []
            return not conflicts, f"conflicts={conflicts}"
        return check

    def ledger_check(project: str) -> SelfCheck:
        def check() -> tuple[bool, str]:
            code, output = run(["ledger", "reconcile", project])  # no --fix: a post-switch check must not write
            clean = code == 0 and LEDGER_CLEAN in output
            return clean, "0/0/0" if clean else f"exit={code} 对账不是 0/0/0：{output.strip()[-120:]}"
        return check

    def precheck() -> tuple[bool, str]:
        code, output = run(["implementation-card", "precheck", "--card-file", str(card_file)])
        return code == 0, f"exit={code}" if code == 0 else f"exit={code} {output.strip()[-120:]}"

    def event_chain_drill() -> tuple[bool, str]:
        try:
            store = ContinuityStore(root)
        except (ContinuityStoreError, OSError, ValueError) as error:
            return False, str(error)
        if not store.db_path.is_file():
            return False, "没有 continuity.db"
        scratch = Path(tempfile.mkdtemp(prefix="pmf-drill-"))
        try:
            (scratch / ".auto-pm").mkdir()
            if (Path(root) / ".auto-pm" / "decisions").is_dir():
                shutil.copytree(Path(root) / ".auto-pm" / "decisions", scratch / ".auto-pm" / "decisions")
            with store._read_connection() as source, closing(sqlite3.connect(scratch / ".auto-pm" / "continuity.db")) as target:
                source.backup(target)
            code, output = execute([sys.executable, "-B", "-I", str(drill_script), str(container / "releases" / release_id), str(scratch)], Path(root))
            try:
                result = json.loads(output[output.index("{"):output.rindex("}") + 1])
            except ValueError:
                return False, f"演练输出读不成 JSON（exit={code}）"
            good = code == 0 and result.get("chain_breaks") == 0 and not result.get("run_activity_fail") and "work_run_read_error" not in result
            return good, f"events={result.get('events_total')} breaks={result.get('chain_breaks')} run_activity_fail={len(result.get('run_activity_fail') or [])}"
        except (ContinuityStoreError, OSError, sqlite3.Error) as error:
            return False, str(error)
        finally:
            store.close_read_snapshot()
            shutil.rmtree(scratch, ignore_errors=True)

    def tree_check(target: str) -> SelfCheck:
        def check() -> tuple[bool, str]:
            return exact_tree_ok(container, target)
        return check

    def check_projects(projects: list[str], make_check: Callable[[str], SelfCheck]) -> SelfCheck:
        def check() -> tuple[bool, str]:
            code, output = run(["project", "list", "--all", "--json"])
            if code:
                return False, f"无法读取当前项目清单（exit={code}）"
            try:
                rows, _ = json.JSONDecoder().raw_decode(output.lstrip())
            except ValueError:
                return False, "当前项目清单不是有效 JSON"
            if not isinstance(rows, list) or any(
                not isinstance(row, dict) or not isinstance(row.get("project_id"), str) for row in rows
            ):
                return False, "当前项目清单格式不正确"
            available = {row["project_id"] for row in rows if row.get("status") != "deleted"}
            missing = set(projects) - available
            if missing:
                return False, "缺少验收基线中的项目：" + ", ".join(sorted(missing))
            for project_id in projects:
                ok, detail = make_check(project_id)()
                if not ok:
                    return False, f"{project_id}: {detail}"
            return True, f"已核对 {len(projects)} 个基线项目"
        return check

    checks["identity"] = identity_check
    for command in HELP_COMMANDS:
        checks[f"help {command}"] = help_check(command)
    checks["smoke pm orient projects"] = check_projects(smoke_projects, smoke_check)
    checks["ledger projects"] = check_projects(ledger_projects, ledger_check)
    checks["exact-tree new"] = tree_check(release_id)
    checks["exact-tree old"] = tree_check(old_release)
    checks["exact-tree older"] = tree_check(older_release)
    checks["card precheck"] = precheck
    checks["pre-commit hook dry run"] = lambda: hook_dry_run(Path(root), execute)
    checks["event chain drill"] = event_chain_drill
    absent = [name for name in REQUIRED_SELF_CHECKS if name not in checks]
    if absent:
        raise WiringError("自检集与必备清单对不上，缺：" + "；".join(absent))
    return checks


IDENTITY_PROJECT = "SW-2026-008"


def cockpit_identity(root: Path, *, python: str = sys.executable, run: Exec = run_process) -> dict[str, Any]:
    """The runtime identity as a **fresh process** sees it (so a switch is judged by the new release, not by the one already loaded here).

    Runs ``main.py pm resume SW-2026-008 --json`` in ``root`` and keeps the four identity fields plus the conflict codes, the same
    reading the hand-written script made.  Anything unreadable is returned as an empty identity, which never matches a release.
    """

    code, output = run([python, "-B", str(Path(root) / "main.py"), "pm", "resume", IDENTITY_PROJECT, "--json"], Path(root))
    data = first_json_object(output) if code == 0 else None
    if data is None:
        return {}
    context = data.get("context") or {}
    result = {key: context.get(key) for key in ("configured_release_id", "effective_release_id", "runtime_load_path", "runtime_fallback_reason")}
    result["conflicts"] = [c.get("code") if isinstance(c, dict) else c for c in (data.get("conflicts") or [])]
    return result


def plan_for(
    root: Path, report: Any, *, approver: str, confirm_ref: str, card_file: Path | None = None, now: datetime | None = None,
) -> tuple[DeployPlan, Path]:
    """The ledger plan and the pointer-backup folder of a deploy of ``report.release_id`` from the control root ``root``.

    The old release is the active pointer *now*; the evidence folder is per release, and the backup folder name carries the time of the
    first attempt (``release_deploy`` reuses the first one on a resume).
    """

    base = Path(root)
    container = ops.container_of(base)
    old = report.resume_from or ops.pointer_release(container, "active_release.json")
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    evidence = base / ".auto-pm" / "reports" / f"{EVIDENCE_PREFIX}{report.release_id}"
    prefix = CONTAINER.as_posix()
    paths = (
        f"{prefix}/deployment_manifest.json", f"{prefix}/active_release.json", f"{prefix}/previous_release.json", f"{prefix}/releases/{report.release_id}",
    )
    plan = DeployPlan(
        release_id=report.release_id, old_release=old, commit=report.commit, confirm_ref=confirm_ref, approver=approver, paths=paths,
        station=base / ".auto-pm" / "worktrees" / f"deploy-{report.release_id}", evidence_dir=evidence, card_file=card_file,
    )
    backup = evidence / f"pointer_backup_{stamp}"
    if report.resume_backup and report.resume_phase != "rolled_back":
        backup = Path(report.resume_backup)
    elif backup.exists():
        # A fresh user confirmation after rollback must keep the previous attempt's original backup.
        suffix = 1
        while backup.exists():
            suffix += 1
            backup = evidence / f"pointer_backup_{stamp}_{suffix}"
    return plan, backup


@contextmanager
def _deployment_lock(root: Path) -> Iterator[None]:
    """Serialize deployments on this control root, including work after a rollback."""
    path = root / ".auto-pm" / "reports" / "release-deploy.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:  # pragma: no cover - platform specific lock
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise rd.DeployError("控制根已有发布在执行", pointers_moved=False) from error
        yield


def _rollback_state_file(root: Path, offered: Path, resolved: Path) -> Path | None:
    reports = (root / ".auto-pm" / "reports").resolve()
    states = set()
    # Check both sides of a backup directory link, including requests for a nested copy within an owned evidence folder.
    for parent in (offered.parent.resolve(), resolved.parent):
        if not parent.is_relative_to(reports):
            continue
        parts = parent.relative_to(reports).parts
        if parts and os.path.normcase(parts[0]).startswith(os.path.normcase(EVIDENCE_PREFIX)):
            path = reports / parts[0] / "state.json"
            if os.path.lexists(path):
                states.add(path)
    if len(states) > 1:
        raise rd.DeployError("回退备份跨越两个已有状态记录的发布目录，请核对原备份")
    return next(iter(states), None)


def real_rollback(root: Path, backup: Path, *, identity: ops.Identity | None = None) -> dict[str, Any]:
    """A user-requested pointer restoration shares the deployment lock with build/switch/closure."""
    with _deployment_lock(root):
        offered = Path(backup)
        backup = offered.resolve()
        path = _rollback_state_file(root, offered, backup)
        if path is None:
            return ops.rollback(root, backup, identity or cockpit_identity)

        state = rd.read_deploy_state(path)
        release = state.get("release")
        if not isinstance(release, str) or os.path.normcase(EVIDENCE_PREFIX + release) != os.path.normcase(path.parent.name):
            raise rd.DeployError(f"原发布身份与 {path} 不一致，请核对发布号和原备份")
        recorded = state.get("backup") or state.get("rollback_backup")
        try:
            same = isinstance(recorded, str) and Path(recorded).is_absolute() and backup.samefile(recorded)
        except (OSError, ValueError):
            same = False
        if not same:
            raise rd.DeployError(f"回退备份与 {path} 记载的本次备份不符，请核对原备份路径")
        confirmation = state.get("confirmation")
        if not isinstance(confirmation, str) or not confirmation.strip():
            raise rd.DeployError("原发布状态缺少确认引用，请核对该备份对应的发布证据")
        pointers = original_pointers(state)
        ops._check_backup_sums(backup)
        if pointers and any(hashlib.sha256((backup / slot).read_bytes()).hexdigest() != expected for slot, expected in pointers.items()):
            raise ops.ReleaseOpsError("原指针备份与本次发布记录不一致，已停止回退")
        rd.update_deploy_state(path, rollback_intent=confirmation, rollback_backup=recorded)
        result = ops.rollback(root, backup, identity or cockpit_identity, original_pointers=pointers)
        rd.update_deploy_state(path, rolled_back_with=confirmation)
        return result


def real_deploy(
    root: Path, report: Preflight, *, approver: str, confirm_ref: str, card_file: Path | None, drill_script: Path,
) -> rd.DeployResult:
    """Assemble the real ports and run a release only after a green preflight."""
    if not report.ok:
        raise rd.DeployError("发布预检未通过", pointers_moved=False)
    with _deployment_lock(root):
        return _deploy_locked(
            root, report, approver=approver, confirm_ref=confirm_ref, card_file=card_file, drill_script=drill_script
        )


def _deploy_locked(
    base: Path, report: Preflight, *, approver: str, confirm_ref: str, card_file: Path | None, drill_script: Path,
) -> rd.DeployResult:
    from auto_pm.application.core import release_card
    from auto_pm.domain.change.change_service import ChangeService

    hook_ok, hook_detail = hook_dry_run(base)
    if not hook_ok:
        raise rd.DeployError(f"切换前提交钩子干跑失败：{hook_detail}", pointers_moved=False)
    try:
        current = ops.pointer_release(ops.container_of(base), "active_release.json")
    except ops.ReleaseOpsError as error:
        raise rd.DeployError(f"部署前读不到原现役版本：{error}", pointers_moved=False) from error
    observed = Preflight(commit=report.commit, release_id=report.release_id)
    check_release_slot(base, observed)
    resume_fields = ("resume_phase", "resume_from", "resume_after_switch", "resume_confirmation", "resume_approver", "resume_change_id", "resume_backup", "resume_older")
    if current != report.active_release or not observed.ok or any(getattr(observed, key) != getattr(report, key) for key in resume_fields):
        raise rd.DeployError("发布槽位或现役版本在预检后变化，请重新预检",
                             pointers_moved=current != report.active_release or report.resume_after_switch or observed.resume_phase == "partial_switch")
    if report.resume_approver and approver != report.resume_approver:
        raise rd.DeployError("续办必须核对原 Decision 的批准人", pointers_moved=report.resume_after_switch or report.resume_phase == "partial_switch")
    if report.resume_confirmation and (confirm_ref != report.resume_confirmation or approver != report.resume_approver):
        raise rd.DeployError("续办必须使用原发布的确认引用与批准人", pointers_moved=report.resume_phase in ("partial_switch", "switched", "completed"))
    if card_file is None:
        if report.resume_from and not release_card.card_path(base, report.release_id).is_file():
            raise rd.DeployError("找不到原发布实施卡，请提供原 --card-file，不能为续办补造入账卡", pointers_moved=report.resume_after_switch)
        try:
            card_file = release_card.ensure_card(
                base, release_id=report.release_id, old_release=report.resume_from or ops.pointer_release(ops.container_of(base), "active_release.json"), commit=report.commit,
            )
        except release_card.ReleaseCardError as error:
            raise rd.DeployError(f"入账卡没生成，什么都没写、指针没动：{error}", pointers_moved=False) from error
    plan, backup = plan_for(base, report, approver=approver, confirm_ref=confirm_ref, card_file=card_file)
    container = ops.container_of(base)
    older = report.resume_older or ops.pointer_release(container, "previous_release.json")
    identity: ops.Identity = cockpit_identity
    run = cockpit_runner(base)
    store = ContinuityStore(base)
    ledger = CockpitLedgerPort(base, run=run, changes=ChangeService(str(base)), store=store)
    resume_run = None
    if report.resume_from:
        try:
            work = store.get_work(plan.work_id)
            run_record = store.find_run(plan.run_id)
            if (
                work.subject_project_id != PROJECT_ID or work.authorization_ref != plan.decision_id
                or work.owner != plan.owner or work.read_only or not set(plan.paths) <= set(work.scope_paths)
                or run_record is None or run_record.work_id != work.work_id or run_record.executor_id != plan.owner
                or not set(plan.paths) <= set(run_record.owned_paths) or Path(run_record.worktree_path).resolve() != plan.station.resolve()
            ):
                raise LedgerError("原发布 Work/Run 的项目、Decision、工位、执行人或范围不一致")
            resume_run = str(run_record.state)
            checkpoint = ledger.read_checkpoint(plan.checkpoint_id)
            if resume_run not in ("RUNNING", "VERIFYING", "SUCCEEDED"):
                raise LedgerError("原发布 Run 不在可续办状态")
            if resume_run == "SUCCEEDED" and checkpoint is None:
                raise LedgerError("原发布 Run 已成功但缺少原检查点，不能补造收口证据")
            if not report.resume_after_switch and (resume_run != "RUNNING" or work.state != "IN_PROGRESS" or checkpoint is not None):
                raise LedgerError("指针尚未切换，原 Work/Run/检查点却不处于实施中，请核对原账目")
        except (ContinuityStoreError, LedgerError) as error:
            raise rd.DeployError(f"原发布账目无法核实：{error}", pointers_moved=report.resume_after_switch or report.resume_phase == "partial_switch") from error
        finally:
            store.close_read_snapshot()
    if report.resume_from and resume_run != "SUCCEEDED":
        rd.require_new_confirmation(plan)
        try:
            lease = store.get_lease(plan.run_id)
        except ContinuityStoreError as error:
            raise rd.DeployError(f"续办前读不到原发布租约：{error}", pointers_moved=report.resume_after_switch) from error
        finally:
            store.close_read_snapshot()
        if lease.owner_id != plan.owner or datetime.fromisoformat(lease.expires_at) <= datetime.now(UTC):
            raise rd.DeployError("原发布租约已失效，请先恢复相同发布的 Run 租约", pointers_moved=report.resume_after_switch)
        ledger.cli(
            "continuity", "lease", "renew", "--run-id", plan.run_id, "--owner", plan.owner, "--lease-wallet",
            "--expected-version", str(lease.version), "--lease-seconds", "3600",
            "--idempotency-key", f"{plan.slug}-resume-v{lease.version}",
        )
    adapter = ReleaseOpsAdapter(base, base, plan.commit, plan.release_id, identity)
    checks = build_self_checks(
        root=base, release_id=plan.release_id, old_release=plan.old_release, older_release=older, run=run, identity=identity,
        card_file=card_file, drill_script=drill_script,
    )
    return rd.deploy(
        plan, preflight=report, ops=adapter, ledger=ledger, checks=checks, backup=backup,
        rollback_command=f"main.py release rollback {backup}",
        background=f"一键发版：把有效版本从 {plan.old_release} 切到 {plan.release_id}（提交 {plan.commit[:12]}）",
        necessity="新提交的修复只有切成有效版本才对所有对话生效；切换前预检、切换后自检，任一失败即回退指针",
    )
