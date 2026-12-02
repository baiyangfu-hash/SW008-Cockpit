"""One command for a release: ``release ship <commit>`` (CHG-SCPT-2026-706).

``release deploy`` already does preflight → books → build → switch → self-checks → automatic rollback, but it needs six arguments and
the person running it had to fetch the cloud gate verdict by hand, find the audit signoff, and know where the event-chain drill script
and the precheck card live.  ``ship`` gathers all of that for one commit and hands it to the same preflight and the same real deploy:

* the gate verdict is downloaded from the cloud ``gate-full`` run of that exact commit (artifact ``gate-verdict-<sha12>``, or the older
  ``gate-verdict``) into ``.auto-pm/release-candidates/<release id>/gate_verdict.json``;
* the audit signoff is read from ``.auto-pm/release-candidates/<release id>/audit_signoff.md`` (the audit puts it there);
* the drill script is a fixed file in the repository; the intake card is generated for this release by the real deploy
  (``release_card``: ``.auto-pm/release-candidates/<release id>/release_card.md``, CHG-SCPT-2026-709).

Without ``confirm_ref`` the releases, pointers and ledger are not touched (only the verdict is cached in the candidate folder): a look
the dashboard's release page can show.  The output dictionary is the contract in ``.auto-pm/reports/release_ship_接口约定_20261117.md``.
Opening the release-intake pull requests stays a separate step (``release_intake`` plans the slices; its git/GitHub adapter is a later card).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from auto_pm.application.core import release_deploy_check as check
from auto_pm.application.core.github_integration import DISABLED
from auto_pm.application.core import release_ops as ops

CANDIDATES_DIR = Path(".auto-pm") / "release-candidates"
DRILL_SCRIPT = Path(check.PROJECT_DIR) / "scripts" / "release_event_chain_drill.py"
GATE_WORKFLOW = "gate-full.yml"
_MERGE_PR = re.compile(r"^Merge pull request #(\d+) from \S+\s*(.*)$")


class GitHubPort(Protocol):
    def gate_runs(self, commit: str) -> list[dict[str, Any]]: ...

    def download_verdict(self, run_id: int, commit: str, dest: Path, *, attempt: int = 1) -> Path | None: ...


@dataclass
class ShipReport:
    commit: str
    release_id: str
    active_release: str
    gate: dict[str, Any]
    audit: dict[str, Any]
    preflight: dict[str, Any]
    changes: list[dict[str, Any]] = field(default_factory=list)
    deployed: bool = False
    result: dict[str, Any] | None = None

    @property
    def can_switch(self) -> bool:
        return (
            bool(self.preflight.get("ok"))
            and self.gate.get("state") == "pass"
            and self.audit.get("state") == "present"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "commit": self.commit,
            "release_id": self.release_id,
            "active_release": self.active_release,
            "gate": self.gate,
            "audit": self.audit,
            "preflight": self.preflight,
            "changes": self.changes,
            "can_switch": self.can_switch,
            "deployed": self.deployed,
            "result": self.result,
        }


def candidate_dir(root: Path, release_id: str) -> Path:
    return Path(root) / CANDIDATES_DIR / release_id


def _full_gate(content: bytes, commit: str) -> tuple[bool, str]:
    verdict = json.loads(content.decode("utf-8"))
    if not isinstance(verdict, dict):
        return False, "判决文件的顶层不是 JSON 对象"
    return check.validate_full_gate_verdict(verdict, commit)


def _gate(
    root: Path, commit: str, release_id: str, github: GitHubPort
) -> tuple[dict[str, Any], Path | None]:
    folder = candidate_dir(root, release_id)
    target = folder / "gate_verdict.json"
    marker = folder / "gate_verdict.run"
    retry = f"auto-pm release ship {commit} --check-only"
    info: dict[str, Any] = {
        "state": "error", "run_id": None, "run_attempt": None, "run_url": "",
        "verdict_path": "", "verdict_sha256": "", "next_step": retry,
    }

    def blocked(state: str, reason: str) -> tuple[dict[str, Any], None]:
        info.update(state=state, detail=f"{reason}。下一步：{retry}")
        return info, None

    try:
        runs = github.gate_runs(commit)
        if not runs:
            return blocked("missing", f"未找到提交 {commit[:12]} 的 gate-full 运行，请先完成该提交的全量门禁")
        run = runs[0]  # The port returns the most recent run first.
        run_id, attempt = run["id"], run["attempt"]
        if type(run_id) is not int or run_id < 1 or type(attempt) is not int or attempt < 1:
            return blocked("error", "无法核实 gate-full 的运行编号或尝试次数")
        info.update(run_id=run_id, run_attempt=attempt, run_url=run.get("url", ""))
        if run.get("commit") != commit:
            return blocked("error", "云端运行的提交与候选提交不一致")
        if run.get("status") != "completed":
            return blocked("running", "等待当前 gate-full 运行结束")
        if run.get("conclusion") != "success":
            return blocked("fail", f"本次 gate-full 结论为 {run.get('conclusion') or '未知'}，请先处理门禁结果")

        identity = {"commit": commit, "run_id": run_id, "attempt": attempt}
        objects = folder / "gate-evidence"

        def evidence_path(digest: str) -> Path:
            return objects / f"{run_id}-{attempt}-{digest}.json"

        receipt = check._json(marker)
        digest = (receipt or {}).get("sha256")
        content = None
        if (isinstance(digest, str) and re.fullmatch("[0-9a-f]{64}", digest)
                and receipt == {**identity, "sha256": digest}):
            try:
                cached = evidence_path(digest).read_bytes()
            except OSError:
                pass
            else:
                if hashlib.sha256(cached).hexdigest() == digest:
                    try:
                        valid, detail = _full_gate(cached, commit)
                    except ValueError:
                        valid, detail = False, ""
                    if valid:
                        content = cached
                        if target.is_file() and target.read_bytes() == cached:
                            immutable = evidence_path(digest)
                            info.update(state="pass", detail=detail, verdict_path=str(immutable), verdict_sha256=digest, next_step="")
                            return info, immutable

        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=folder, prefix=".gate-") as area:
            scratch = Path(area)
            if content is None:
                if attempt == 1:
                    download = github.download_verdict(run_id, commit, scratch)
                else:
                    download = github.download_verdict(run_id, commit, scratch, attempt=attempt)
                if download is None:
                    return blocked("missing", "本次 gate-full 缺少可验证的判决产物，请核对运行工件")
                try:
                    source = download.resolve(strict=True)
                except RuntimeError as error:
                    raise ValueError("本次工件下载路径无效") from error
                if not source.is_relative_to(scratch.resolve()) or not source.is_file():
                    return blocked("error", "下载没有返回本次暂存目录中的判决文件")
                content = source.read_bytes()
                # A rerun may have started or a different run may have completed during the download.
                latest = github.gate_runs(commit)
                if not latest or latest[0] != run:
                    return blocked("error", "下载期间 gate-full 的运行状态发生变化，请核对当前运行")

            valid, detail = _full_gate(content, commit)
            if not valid:
                return blocked("fail", detail)
            digest = hashlib.sha256(content).hexdigest()
            immutable = evidence_path(digest)
            objects.mkdir(exist_ok=True)

            def publish(path: Path, payload: bytes) -> None:
                try:
                    if path.read_bytes() == payload:
                        return
                except FileNotFoundError:
                    pass
                staged = scratch / "publish.tmp"
                staged.write_bytes(payload)
                os.replace(staged, path)

            # The preflight and audit always consume these exact bytes, even across concurrent runs.
            publish(immutable, content)
            publish(marker, json.dumps({**identity, "sha256": digest}).encode("utf-8"))
            publish(target, content)  # Preserve the conventional filename for other readers.
            info.update(state="pass", detail=detail, verdict_path=str(immutable), verdict_sha256=digest, next_step="")
            return info, immutable
    except subprocess.TimeoutExpired:
        return blocked("error", "获取本次 gate-full 证据超时，请确认 GitHub 可访问后重试")
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError) as error:
        return blocked("error", f"无法核实本次 gate-full 证据：{error}")


def _audit(root: Path, release_id: str) -> tuple[dict[str, Any], Path | None]:
    path = candidate_dir(root, release_id) / "audit_signoff.md"
    if path.is_file():
        return {
            "state": "present",
            "path": str(path),
            "detail": "审计签字在，内容由预检逐字核",
        }, path
    return {
        "state": "missing",
        "path": str(path),
        "detail": "还没有审计签字（审计把放行记录放到这个位置）",
    }, None


def _changes(root: Path, active_release: str, commit: str) -> list[dict[str, Any]]:
    base = active_release.rsplit("-", 1)[-1] if active_release else ""
    if not base or not commit:
        return []
    out = check._git(
        root, "log", "--first-parent", "--merges", "--format=%s%x09%b", f"{base}..{commit}"
    )  # noqa: SLF001
    changes: list[dict[str, Any]] = []
    for line in (out or "").splitlines():
        subject, _, body = line.partition("\t")
        found = _MERGE_PR.match(subject)
        if found:
            changes.append(
                {"pr": int(found.group(1)), "title": body.strip() or found.group(2).strip()}
            )
    return changes


def _configured_release(root: Path) -> str:
    try:
        return ops.pointer_release(ops.container_of(root), "active_release.json")
    except ops.ReleaseOpsError:
        return ""  # Preflight reports the missing or unreadable configured pointer.


def ship(
    root: Path,
    commit_spec: str,
    *,
    github: GitHubPort | None,
    confirm_ref: str = "",
    approver: str = "",
    deploy: Callable[..., Any] | None = None,
) -> ShipReport:
    """Gather the verdict and the signoff for ``commit_spec`` and run the preflight; with ``confirm_ref`` also run the real deploy."""

    root = Path(root)
    first = check.preflight(root, commit_spec)  # only to resolve the commit and the release id
    commit, release_id = first.commit, first.release_id
    active = _configured_release(root)
    if github is not None and commit and release_id:
        gate, verdict_path = _gate(root, commit, release_id, github)
    else:
        reason = DISABLED if github is None else "提交认不出"
        gate, verdict_path = {
            "state": "disabled" if github is None else "missing",
            "run_id": None,
            "run_url": "",
            "verdict_path": "",
            "verdict_sha256": "",
            "detail": reason,
            "next_step": reason,
        }, None
    audit, signoff_path = (
        _audit(root, release_id)
        if release_id
        else ({"state": "missing", "path": "", "detail": "发布号认不出"}, None)
    )
    report = check.preflight(
        root, commit_spec, gate_verdict=verdict_path, audit_signoff=signoff_path
    )
    ship_report = ShipReport(
        commit=commit,
        release_id=release_id,
        active_release=active,
        gate=gate,
        audit=audit,
        preflight={
            "ok": report.ok,
            "checks": [
                {"name": c.name, "ok": c.status == check.PASS, "detail": c.detail}
                for c in report.checks
            ],
        },
        changes=_changes(root, active, commit),
    )
    if not confirm_ref:
        return ship_report
    if not ship_report.can_switch:
        ship_report.result = {
            "ok": False,
            "rolled_back": False,
            "pointers_moved": False,
            "receipt": "",
            "backup": "",
            "change_id": "",
            "message": f"预检未通过，当前配置为 {active or '未知'}。请处理未通过项后重新运行 auto-pm release ship {commit} --check-only",
        }
        return ship_report
    from auto_pm.application.core import release_wiring as wiring
    from auto_pm.application.core.release_deploy import DeployError

    run_deploy = deploy or wiring.real_deploy
    ship_report.deployed = True
    try:
        done = run_deploy(
            root,
            report,
            approver=approver,
            confirm_ref=confirm_ref,
            card_file=None,  # the deploy writes this release's own intake card (CHG-SCPT-2026-709)
            drill_script=root / DRILL_SCRIPT,
        )
    except DeployError as error:
        ship_report.result = {
            "ok": False,
            "rolled_back": error.rolled_back,
            # CHG-SCPT-2026-709: whether the pointers may have moved, the same rule ``release deploy`` exits by (2 / 3 / 4)
            "pointers_moved": error.pointers_moved,
            "receipt": "",
            "backup": "",
            "change_id": "",
            "message": f"{error}。请运行 auto-pm release status --json 查看当前配置与续办步骤。",
        }
        return ship_report
    finally:
        ship_report.active_release = _configured_release(root)
    ship_report.result = {
        "ok": True,
        "rolled_back": False,
        "pointers_moved": True,
        "receipt": str(done.receipt),
        "backup": str(done.backup),
        "change_id": done.change_id,
        "message": f"已部署 {done.release_id}；发布记录（指针、清单、发布目录）还要开入账 PR",
    }
    return ship_report


class GhCli:
    """The real :class:`GitHubPort`: the ``gh`` command line, which the control root already uses for pull requests."""

    def __init__(
        self, root: Path, run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run
    ) -> None:
        self._root = Path(root)
        self._run = run

    def _gh(self, *args: str) -> str:
        done = self._run(
            ["gh", *args],
            cwd=self._root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )  # lenient-decode: gh 输出只用来解析 JSON 和路径
        if done.returncode != 0:
            raise OSError((done.stderr or done.stdout or "gh 出错").strip()[-200:])
        return done.stdout

    def gate_runs(self, commit: str) -> list[dict[str, Any]]:
        data = json.loads(
            self._gh(
                "run",
                "list",
                "--workflow",
                GATE_WORKFLOW,
                "--commit",
                commit,
                "--limit",
                "5",
                "--json",
                "databaseId,attempt,headSha,status,conclusion,url,createdAt",
            )
        )
        if not isinstance(data, list) or any(not isinstance(run, dict) for run in data):
            raise ValueError("GitHub 未返回有效的门禁运行列表")
        runs = sorted(data, key=lambda r: (str(r.get("createdAt", "")), int(r["databaseId"])), reverse=True)
        return [
            {
                "id": r["databaseId"],
                "attempt": r["attempt"],
                "commit": r["headSha"],
                "status": r.get("status"),
                "conclusion": r.get("conclusion"),
                "url": r.get("url", ""),
            }
            for r in runs
        ]

    def _rerun_artifacts(self, run_id: int, commit: str, attempt: int) -> set[str]:
        # gh run download selects an artifact by run and name, not by attempt. A rerun
        # can leave an older same-name artifact behind. Check its server-side creation time.
        endpoint = f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}"
        run = json.loads(self._gh("api", f"{endpoint}/attempts/{attempt}"))
        if run["id"] != run_id or run["head_sha"] != commit or run["run_attempt"] != attempt:
            raise ValueError("无法核实重新运行的提交与尝试编号")
        started = datetime.fromisoformat(run["run_started_at"])
        pages = json.loads(self._gh("api", "--paginate", "--slurp", f"{endpoint}/artifacts?per_page=100"))
        by_name: dict[str, list[dict[str, Any]]] = {}
        for page in pages:
            for artifact in page["artifacts"]:
                if artifact["expired"] is False:
                    by_name.setdefault(artifact["name"], []).append(artifact)
        return {
            name for name, matches in by_name.items() if len(matches) == 1
            and datetime.fromisoformat(matches[0]["created_at"]) > started
        }

    def download_verdict(self, run_id: int, commit: str, dest: Path, *, attempt: int = 1) -> Path | None:
        dest.mkdir(parents=True, exist_ok=True)
        allowed = self._rerun_artifacts(run_id, commit, attempt) if attempt > 1 else None
        for name in (f"gate-verdict-{commit[:12]}", "gate-verdict"):
            if allowed is not None and name not in allowed:
                continue
            with tempfile.TemporaryDirectory(dir=dest, prefix=".artifact-") as area:
                try:
                    self._gh("run", "download", str(run_id), "-n", name, "-D", area)
                except OSError as error:
                    if re.search(r"no (?:matching |valid )?artifacts? (?:(?:were )?found|match)", str(error), re.I):
                        continue
                    raise
                summary = Path(area) / "gate_summary.json"
                if summary.is_symlink() or not summary.is_file():
                    raise ValueError(f"工件 {name} 缺少有效的 gate_summary.json")
                if not summary.resolve().is_relative_to(Path(area).resolve()):
                    raise ValueError("门禁工件超出本次下载目录")
                target = dest / "gate_verdict.json"
                shutil.copyfile(summary, target)
                return target
        return None
