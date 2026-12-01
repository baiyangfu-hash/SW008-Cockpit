"""The one-command deploy as a sequence: preflight -> books -> build -> switch -> self-checks -> (roll back | close books + receipt) (D-146 card 4).

Only the **order and the safety rules** live here; every side effect goes through an injected port (release operations, the ledger, the
self-checks), so the whole sequence is tested on fakes.  Wiring it to the real ledger and switching it on in the CLI is a separate, later step:
nothing in this card deploys anything.

Safety rules, each pinned by a test:

* a preflight that is not fully green stops everything before a single byte is written;
* the self-check set must contain every name in ``REQUIRED_SELF_CHECKS``; a caller cannot quietly drop one;
* all self-checks run (a failure does not hide the next one), and **any** failure rolls the pointers back, then re-reads the identity;
* the books are closed only after the checks passed; after a rollback they stay open and the error lists every failed check;
* after a rollback the same confirmation reference cannot be used again (ruling of 2026-11-08): a new deploy needs a new one;
* the database is never rolled back and ``main`` is never merged.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from auto_pm.application.core.release_deploy_check import Preflight
from auto_pm.application.core.release_ledger import (
    Books,
    DeployPlan,
    LedgerError,
    LedgerPort,
    close_books,
    open_books,
    write_receipt,
)

# What the 69b7ed6 deploy checked, plus the two the 7th release had and 69b7ed6 dropped (kept on purpose, ruling of 2026-11-08).
REQUIRED_SELF_CHECKS = (
    "identity",
    *(f"help {name}" for name in (
        "pm handoff", "pm takeover", "pm orient", "continuity run reclaim", "continuity lease record-holder", "gui",
        "long-run", "pm state-backup", "pm triage", "claim", "pr", "release",
    )),
    "smoke pm orient projects", "card precheck", "ledger projects",
    "exact-tree new", "exact-tree old", "exact-tree older",
    "pre-commit hook dry run", "event chain drill",
)

SelfCheck = Callable[[], tuple[bool, str]]


class DeployError(RuntimeError):
    """The deploy stopped; ``rolled_back`` says whether the pointers were put back, ``pointers_moved`` whether they may have moved at all.

    CHG-SCPT-2026-709: a deploy that stopped before the switch (preflight, books, build) never touched a pointer, and must not be
    reported like one that switched and could not finish (the CLI's exit code 4 means "a person has to look at the live pointers").
    ``pointers_moved`` defaults to True: only a stop that is known to be before the switch says False, so a new raise that forgets
    the flag errs towards "look at the pointers", never towards "nothing happened".
    """

    def __init__(
        self, message: str, *, rolled_back: bool = False, failed: tuple[str, ...] = (), pointers_moved: bool = True,
    ) -> None:
        super().__init__(message)
        self.rolled_back = rolled_back
        self.failed = failed
        self.pointers_moved = pointers_moved


class ReleaseOpsPort(Protocol):
    def active_release(self) -> str: ...
    def is_built(self, release_id: str) -> bool: ...
    def build(self) -> dict[str, Any]: ...
    def switch(self, backup: Path) -> dict[str, Any]: ...
    def rollback(self, backup: Path) -> dict[str, Any]: ...
    def manifest_entry_sha256(self, release_id: str) -> str: ...


@dataclass
class DeployResult:
    release_id: str
    change_id: str
    backup: str
    receipt: str
    checks: dict[str, str] = field(default_factory=dict)
    steps: list[str] = field(default_factory=list)


def _ensure_complete(checks: Mapping[str, SelfCheck]) -> None:
    missing = [name for name in REQUIRED_SELF_CHECKS if name not in checks]
    if missing:
        raise DeployError(f"自检清单缺 {len(missing)} 项，不能部署：{'；'.join(missing[:5])}{'…' if len(missing) > 5 else ''}", pointers_moved=False)


def require_new_confirmation(plan: DeployPlan) -> None:
    try:
        failed = json.loads(plan.state_file.read_text(encoding="utf-8")).get("rolled_back_with", "")
    except (OSError, ValueError):
        failed = ""
    if failed and failed == plan.confirm_ref:
        raise DeployError("上一次部署已经回退过；重试需要用户给一个新的确认引用（不能沿用回退那次的）", pointers_moved=False)


def _read_state(plan: DeployPlan) -> dict[str, Any]:
    try:
        data = json.loads(plan.state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _update_state(plan: DeployPlan, **values: str) -> None:
    state = _read_state(plan)
    state.update(values)
    plan.evidence_dir.mkdir(parents=True, exist_ok=True)
    temporary = plan.state_file.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    temporary.replace(plan.state_file)


def _first_backup(plan: DeployPlan, offered: Path) -> Path:
    """The backup of the **first** switch attempt: recorded before the pointers move, reused by every resume (a rollback must restore the
    pointers as they were before the deploy, not as they were before a later retry)."""

    recorded = str(_read_state(plan).get("backup", ""))
    if recorded:
        return Path(recorded)
    _update_state(plan, backup=str(offered))
    return offered


def run_self_checks(checks: Mapping[str, SelfCheck]) -> dict[str, tuple[bool, str]]:
    """Every required check, in order, none skipped after a failure; a check that raises counts as failed."""

    results: dict[str, tuple[bool, str]] = {}
    for name in REQUIRED_SELF_CHECKS:
        try:
            results[name] = checks[name]()
        except Exception as error:  # noqa: BLE001 - a crashing check is a failed check, never an abort that skips the rollback
            results[name] = (False, f"检查本身出错：{error}")
    return results


def deploy(
    plan: DeployPlan,
    *,
    preflight: Preflight,
    ops: ReleaseOpsPort,
    ledger: LedgerPort,
    checks: Mapping[str, SelfCheck],
    backup: Path,
    rollback_command: str,
    background: str,
    necessity: str,
) -> DeployResult:
    """Run the whole deploy; returns on success, raises ``DeployError`` otherwise (and says whether it rolled back)."""

    if not preflight.ok:
        raise DeployError("预检没通过，什么都没写：" + "；".join(f"{c.name}={c.status}" for c in preflight.checks if c.status != "PASS"), pointers_moved=False)
    _ensure_complete(checks)
    require_new_confirmation(plan)
    saved = _read_state(plan)
    if any(saved.get(key, value) != value for key, value in (
        ("release", plan.release_id), ("commit", plan.commit), ("old_release", plan.old_release),
    )):
        raise DeployError("原发布身份与本次计划不一致，不能续办", pointers_moved=_switched_earlier(ops, plan))
    if preflight.resume_after_switch and (
        plan.confirm_ref != preflight.resume_confirmation or plan.approver != preflight.resume_approver
    ):
        raise DeployError("续办必须使用原发布的确认引用与批准人", pointers_moved=True)
    approval_confirmation = str(saved.get("approval_confirmation") or saved.get("confirmation") or plan.confirm_ref)
    _update_state(plan, release=plan.release_id, commit=plan.commit, old_release=plan.old_release,
                  confirmation=plan.confirm_ref, approval_confirmation=approval_confirmation, approver=plan.approver)
    offered_backup = backup
    backup = _first_backup(plan, backup)
    steps: list[str] = []
    try:
        if preflight.resume_after_switch:
            books = Books(change_id=preflight.resume_change_id, steps=["resume after switch"])
            if (
                not books.change_id or saved.get("change_id") != books.change_id
                or not ledger.decision_exists(plan.decision_id)
                or ledger.work_state(plan.work_id) not in ("IN_PROGRESS", "VERIFYING", "ACCEPTED", "CLOSED")
                or ledger.run_state(plan.run_id) not in ("RUNNING", "VERIFYING", "SUCCEEDED")
            ):
                raise LedgerError("原发布账目状态不足以续办，未新建或重开账目")
        else:
            books = open_books(plan, ledger, background=background, necessity=necessity)
    except LedgerError as error:
        raise DeployError(
            f"建账没完成，指针没动（重跑同一条 `main.py release deploy <提交> --no-check-only …`（带同一个确认引用）接着做）：{error}",
            pointers_moved=_switched_earlier(ops, plan),
        ) from error
    steps.extend(books.steps)

    already_switched = ops.active_release() == plan.release_id
    entry: dict[str, Any] = {}
    if not already_switched:
        if not ops.is_built(plan.release_id):
            entry = ops.build()
            steps.append("build")
        try:
            ops.switch(backup)
            steps.append("switch")
        except Exception as error:  # noqa: BLE001 - whatever failed after the pointers may have moved is undone below
            return _undo(plan, ops, backup, steps, f"切换没成功：{error}", ())
    results = run_self_checks(checks)
    failed = tuple(name for name, (good, _detail) in results.items() if not good)
    if failed:
        return _undo(plan, ops, backup, steps, f"切换后自检 {len(failed)} 项没过：" + "；".join(f"{n}（{results[n][1]}）" for n in failed[:5]), failed)
    summary = json.dumps({name: detail for name, (_good, detail) in results.items()}, ensure_ascii=False, sort_keys=True)
    checks_sha = hashlib.sha256(summary.encode("utf-8")).hexdigest()
    entry_sha = str(entry.get("entry_sha256", "")) or ops.manifest_entry_sha256(plan.release_id)  # a resumed or already-built deploy has no build result
    if not entry_sha:
        raise DeployError("读不出清单条目的哈希，回执不能留空；已切换且自检通过，请核对清单后，用原确认引用和批准人重跑原发布命令续办；备份和证据目录见 .auto-pm/reports/release-deploy-<发布号>/", pointers_moved=True)
    try:
        closed = close_books(
            plan, ledger, change_id=books.change_id,
            evidence=[f"release={plan.release_id} commit={plan.commit} manifest_entry_sha256={entry_sha}", f"post_checks sha256={checks_sha}", f"confirmation {plan.confirm_ref}"],
            conclusion=f"验收通过：有效版本 active={plan.release_id}，previous={plan.old_release}；自检 {len(results)} 项全过；确认引用 {plan.confirm_ref}",
        )
    except LedgerError as error:
        raise DeployError(f"已切换且自检通过，但收口没完成；用原确认引用和批准人重跑原发布命令续办，不会重新构建或切换；备份和证据目录见 .auto-pm/reports/release-deploy-<发布号>/：{error}", pointers_moved=True) from error
    steps.extend(closed.steps)
    if backup != offered_backup:
        rollback_command = f"main.py release rollback {backup}"
    try:
        receipt = write_receipt(plan, change_id=books.change_id, backup=str(backup), entry_sha256=entry_sha, checks_sha256=checks_sha, rollback_command=rollback_command)
    except OSError as error:
        raise DeployError(f"发布收口已完成，但回执写入失败：{error}；用原确认引用和批准人重跑原发布命令补写回执", pointers_moved=True) from error
    cleanup = getattr(ledger, "cleanup_station", None)
    if callable(cleanup):
        try:
            cleaned = cleanup(plan.station)
        except Exception:  # noqa: BLE001 - best-effort cleanup after closed books & receipt must never fail the deploy
            cleaned = ""
        if cleaned:
            steps.append(str(cleaned))
    return DeployResult(plan.release_id, books.change_id, str(backup), str(receipt), {n: d for n, (_g, d) in results.items()}, steps)


def _undo(plan: DeployPlan, ops: ReleaseOpsPort, backup: Path, steps: list[str], reason: str, failed: tuple[str, ...]) -> DeployResult:
    """Put the pointers back and verify the identity; the books stay open.  Always raises."""

    try:
        ops.rollback(backup)
    except Exception as error:  # noqa: BLE001
        raise DeployError(f"{reason}；回退也没成功：{error}。手工回退命令见回执或备份目录 {backup}", rolled_back=False, failed=failed, pointers_moved=True) from error
    _update_state(plan, rolled_back_with=plan.confirm_ref, backup="")  # the pointers are back: the next attempt takes a fresh backup
    raise DeployError(f"{reason}；已回退到 {plan.old_release}，账目保持打开。重试需要新的用户确认引用", rolled_back=True, failed=failed, pointers_moved=True)


def _switched_earlier(ops: ReleaseOpsPort, plan: DeployPlan) -> bool:
    """Whether an earlier attempt already switched to this release (a resume): then the pointers did move, only not in this run.

    Unreadable pointers count as moved, so the caller is told to look rather than told that nothing happened.
    """

    try:
        return ops.active_release() == plan.release_id
    except Exception:  # noqa: BLE001 - any failure to read the pointer is "cannot say it did not move"
        return True
