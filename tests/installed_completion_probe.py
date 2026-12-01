"""Check terminal actions from an installed cockpit using disposable Git projects."""

from __future__ import annotations

import hashlib
import importlib.metadata
import json
import os
import runpy
import sqlite3
import subprocess
import sys
import tempfile
import traceback
from contextlib import closing
from pathlib import Path

PID = "SW-2099-951"
PROJECT_NAME = PID + "_完成验收"
FIRST = "CHG-SCPT-2099-951"
SECOND = "CHG-SCPT-2099-952"
DRAFT = "CHG-SCPT-2099-953"
PENDING = "CHG-SCPT-2099-954"
UNRECORDED = "CHG-SCPT-2099-955"


def card_file(root: Path, number: str) -> Path:
    return (
        root
        / PROJECT_NAME
        / "04_监控"
        / "01_变更管理"
        / "01_变更单"
        / "CHG-SCPT"
        / (number + ".md")
    )


def init_repo(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    for args in (
        ["init", "--quiet"],
        ["config", "user.name", "Synthetic CI"],
        ["config", "user.email", "synthetic@example.invalid"],
        ["config", "core.autocrlf", "false"],
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True)


def register_project(root: Path, project_id: str, name: str) -> None:
    folder = root / name
    folder.mkdir(exist_ok=True)
    (folder / ".copier-answers.yml").write_text(
        json.dumps(
            {
                "project_id": project_id,
                "project_name": "合成验收",
                "stack": "python",
                "business_line": "SW",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    registry = root / "SYS-2026-001_WorkspaceGovernance" / "workspace_registry.json"
    registry.parent.mkdir(exist_ok=True)
    registry.write_text(
        json.dumps(
            {
                "projects": [
                    {"project_id": project_id, "project_root": name, "development_root": name}
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def commit_fixture(root: Path) -> None:
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(root), "commit", "--quiet", "-m", "Synthetic acceptance fixture"],
        check=True,
    )


def prepare(root: Path) -> None:
    from auto_pm.change.constants import ChangeRequest
    from auto_pm.change.generator import ChgGenerator

    init_repo(root)
    register_project(root, PID, PROJECT_NAME)
    card_file(root, FIRST).parent.mkdir(parents=True)
    for number in (FIRST, SECOND, DRAFT, PENDING, UNRECORDED):
        raw = ChgGenerator().render(
            ChangeRequest(
                change_number=number,
                project_id=PID,
                project_name="合成验收",
                status={DRAFT: "draft", UNRECORDED: "completed"}.get(number, "accepting"),
                domain="SCPT",
                business_nature="OPT",
                applicant="合成人员",
                background="合成测试",
                necessity="核对安装版完成操作",
            )
        )
        empty_row = "| | | | | | | | |"
        assert raw.count(empty_row) == 1
        check = "未通过" if number == PENDING else "通过"
        raw = raw.replace(
            empty_row,
            f"| 1 | 合成检查 | 预期结果 | 预期结果 | 实测结果 | {check} | 测试 | 2099-01-01 |",
        )
        card_file(root, number).write_text(raw, encoding="utf-8")
    commit_fixture(root)


def state(root: Path, number: str) -> dict:
    from auto_pm.domain.change.parser import ChgParser

    document = card_file(root, number)
    journal = root / ".auto-pm" / "status_journal.db"
    records = []
    if journal.is_file():
        with closing(sqlite3.connect(journal.as_uri() + "?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            records = [
                dict(row)
                for row in conn.execute(
                    "SELECT * FROM status_journal WHERE project_id=? AND change_number=? ORDER BY id",
                    (PID, number),
                )
            ]
    audit_path = Path(os.environ["AUTO_PM_AUDIT_DIR"]) / "audit.log"
    audit = (
        [
            line
            for line in audit_path.read_text(encoding="utf-8").splitlines()
            if "ACTION=change_transition " in line and f"change_number={number}" in line
        ]
        if audit_path.is_file()
        else []
    )
    return {
        "status": ChgParser().parse(str(document)).status,
        "journal": records,
        "document_sha256": hashlib.sha256(document.read_bytes()).hexdigest(),
        "document_mtime_ns": document.stat().st_mtime_ns,
        "audit": audit,
    }


def run_cli(console: Path, root: Path, *args: str, code: int = 0, agent: bool = False) -> str:
    env = {**os.environ, "COLUMNS": "240"}
    if agent:
        env["AI_AGENT"] = "1"
    result = subprocess.run(
        [str(console), "--workspace", str(root), "--control-root", str(root), *args],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=60,
    )
    assert result.returncode == code, (args, code, result.returncode, result.stdout, result.stderr)
    return result.stdout + ("\n" + result.stderr if code else "")


def transition(
    console: Path,
    root: Path,
    number: str,
    target: str,
    who: str,
    *,
    code: int = 0,
    agent: bool = False,
) -> str:
    return run_cli(
        console,
        root,
        "change",
        "transition",
        number,
        "--pid",
        PID,
        "--to",
        target,
        "--approver",
        who,
        code=code,
        agent=agent,
    )


def gui_changes(root: Path, evidence: Path, agent: bool = False) -> None:
    from PySide6.QtCore import QObject, QTimer
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import qmlContext
    from PySide6.QtQuick import QQuickItem

    errors = []
    results = {}
    app = QGuiApplication(["installed-completion"])

    def operate():
        try:
            (window,) = [w for w in app.topLevelWindows() if w.isVisible()]
            context = qmlContext(window)
            window.navigateToPage("changeCenter")
            center = context.objectForName("changeCenterView")
            center.loadChangeDetail(FIRST, PID)
            app.processEvents()
            panel = center.findChild(QObject, "changeDetailPanel")
            editor = panel.findChild(QObject, "transitionOperator")
            assert panel.property("visible"), "Selected card panel is hidden"
            editor.setProperty("text", "合成 GUI 首次操作人")
            assert editor.property("text") == "合成 GUI 首次操作人"
            before = state(root, FIRST)
            assert before["status"] == "accepting" and not before["journal"], before

            def complete_button(item: QQuickItem):
                if item.property("text") == "→已完成" and hasattr(item, "clicked"):
                    return item
                for child in item.childItems():
                    found = complete_button(child)
                    if found is not None:
                        return found
                return None

            button = complete_button(panel)
            assert button is not None and button.property("enabled"), (
                "No enabled completion action on the accepting card"
            )
            button.clicked.emit()
            message = panel.property("transitionMessage")
            if agent:
                assert panel.property("transitionSucceeded") is False and "用户" in message, message
                assert state(root, FIRST) == before, "Unapproved GUI action wrote to the card"
                results["refusal"] = message
                return
            assert panel.property("transitionSucceeded") is True and "已完成" in message, message
            original = state(root, FIRST)
            (receipt,) = original["journal"]
            assert (
                original["status"] == "completed"
                and receipt["from_status"] == "accepting"
                and receipt["to_status"] == "completed"
            ), original
            assert (
                receipt["approver"] == "合成 GUI 首次操作人" and f"#{receipt['id']}" in message
            ), message
            assert original["document_sha256"] != before["document_sha256"]
            assert (
                len(original["audit"]) == 1
                and f"receipt_id={receipt['id']}" in original["audit"][0]
            )
            results["initial"] = {"message": message, "state": original}
            # Deliver the same user's action again, as a stale queued click would do after refresh.
            editor.setProperty("text", "另一合成操作人")
            panel._doTransition("completed")
            replay = panel.property("transitionMessage")
            assert (
                panel.property("transitionSucceeded") is True
                and "此前已完成" in replay
                and f"#{receipt['id']}" in replay
            ), replay
            assert state(root, FIRST) == original, (
                "Repeating the GUI action changed the card or its audit"
            )
            results["replay"] = {"message": replay, "state": state(root, FIRST)}
            image = window.grabWindow()
            assert not image.isNull() and image.save(str(evidence / "completion-feedback.png"))
        except Exception:
            errors.append(traceback.format_exc())
        finally:
            app.quit()

    QTimer.singleShot(400, operate)
    entry = next(
        e for e in importlib.metadata.distribution("auto-pm").entry_points if e.name == "auto-pm"
    )
    code = entry.load().main(
        args=["--workspace", str(root), "--control-root", str(root), "gui", "--advanced"],
        standalone_mode=False,
    )
    assert not errors and code in (None, 0), "\n".join(errors)
    destination = "completion-gui-denied.json" if agent else "completion-gui.json"
    (evidence / destination).write_text(
        json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def check_changes(root: Path, console: Path, evidence: Path) -> dict:
    prepare(root)
    for action in ("gui-denied", "gui"):
        subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", __file__, action, str(root), str(evidence)],
            env={**os.environ, "AI_AGENT": "1"} if action == "gui-denied" else None,
            check=True,
            timeout=90,
        )
    gui = json.loads((evidence / "completion-gui.json").read_text(encoding="utf-8"))
    original = gui["initial"]["state"]
    gui_retry = transition(console, root, FIRST, "completed", "合成跨进程重试")
    assert "此前已完成" in gui_retry and f"#{original['journal'][0]['id']}" in gui_retry, gui_retry
    assert state(root, FIRST) == original
    initial = transition(console, root, SECOND, "completed", "合成 CLI 首次操作人")
    completed = state(root, SECOND)
    (receipt,) = completed["journal"]
    assert (
        "已完成" in initial
        and f"#{receipt['id']}" in initial
        and completed["status"] == "completed"
    ), (initial, completed)
    assert len(completed["audit"]) == 1, completed
    replay = transition(console, root, SECOND, "completed", "合成 CLI 重试人")
    assert (
        "此前已完成" in replay
        and f"#{receipt['id']}" in replay
        and state(root, SECOND) == completed
    ), replay
    refusals = {}
    for number, target, reason, is_agent in (
        (DRAFT, "completed", "流转", False),
        (PENDING, "completed", "10.1", False),
        (UNRECORDED, "completed", "无法核实", False),
        (SECOND, "completed", "用户", True),
        (DRAFT, "approved", "用户", True),
    ):
        old = state(root, number)
        denied = transition(console, root, number, target, "合成拒绝用例", code=1, agent=is_agent)
        assert reason in denied and state(root, number) == old, denied
        refusals[f"{number}-{target}-{is_agent}"] = denied
    return {
        "gui_receipt": original["journal"][0],
        "cross_process_retry": gui_retry,
        "cli_initial": initial,
        "cli_retry": replay,
        "cli_final_state": completed,
        "refusals": refusals,
    }


def pm_window(root: Path, mission_id: str, evidence: Path) -> None:
    from PySide6.QtCore import QTimer
    from PySide6.QtGui import QGuiApplication
    from PySide6.QtQml import qmlContext

    app = QGuiApplication(["installed-mission-replay"])
    messages, errors = [], []

    def operate():
        try:
            (window,) = [w for w in app.topLevelWindows() if w.isVisible()]
            context = qmlContext(window)
            view = context.objectForName("cockpitView")
            bridge = context.contextProperty("pmCockpitBridge")
            receipt = bridge.confirmAcceptance(mission_id)
            assert (
                receipt["success"] and not receipt["closing"] and "收口回执" in receipt["message"]
            ), receipt
            view.acceptanceConfirmed.emit(mission_id)
            text = window.property("statusMessage")
            alert = window.property("actionAlert")
            assert "收口回执" in text and not alert, (text, alert)
            messages.append({"status": text, "response": receipt})
        except Exception:
            errors.append(traceback.format_exc())
        finally:
            app.quit()

    QTimer.singleShot(450, operate)
    entry = next(
        e for e in importlib.metadata.distribution("auto-pm").entry_points if e.name == "auto-pm"
    )
    code = entry.load().main(
        args=["--workspace", str(root), "--control-root", str(root), "gui"], standalone_mode=False
    )
    assert not errors and code in (None, 0), "\n".join(errors)
    (evidence / "mission-gui.json").write_text(
        json.dumps(messages[0], ensure_ascii=False, indent=2), encoding="utf-8"
    )


def check_missions(work: Path, console: Path, evidence: Path) -> dict:
    from auto_pm.application.core.mission_service import MissionService
    from auto_pm.infrastructure.continuity_store import ContinuityStore

    setup = runpy.run_path(str(Path(__file__).with_name("mission_completion_fixture.py")))
    root = work / "收口凭据"
    pid = setup["PROJECT_ID"]
    init_repo(root)
    register_project(root, pid, pid + "_合成收口")
    commit_fixture(root)
    mission = setup["seed_completed_mission"](root)
    store = ContinuityStore(root)

    def ledger_digest() -> str:
        with closing(sqlite3.connect(store.db_path.as_uri() + "?mode=ro", uri=True)) as db:
            return hashlib.sha256("\n".join(db.iterdump()).encode()).hexdigest()

    expected = ledger_digest()
    first = json.loads(run_cli(console, root, "pm", "close", "--mission-id", mission))
    second = json.loads(run_cli(console, root, "pm", "close", "--mission-id", mission))
    accepted = json.loads(run_cli(console, root, "pm", "accept", "--mission-id", mission))
    assert first == second and first["state"] == "COMPLETED" and "收口回执" in first["message"], (
        first
    )
    assert (
        accepted["mission_state"] == "CLOSED"
        and not accepted["next_actions"]
        and "收口回执" in accepted["summary"]
    ), accepted
    subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            __file__,
            "pm-gui",
            str(root),
            mission,
            str(evidence),
        ],
        check=True,
        timeout=60,
    )
    assert ledger_digest() == expected, (
        "Replaying acceptance or closure changed the synthetic ledger"
    )

    pending = MissionService(root).create(
        mission_id="MISSION-DRAFT-906",
        subject_project_id=pid,
        title="合成待批准",
        objective="供专项拒绝检查",
        acceptance_criteria=["合成要求"],
        authority=store.get_mission(mission).authority,
        created_by="fixture",
        idempotency_key="draft-not-accepted",
    )
    before = ledger_digest()
    not_accepted = run_cli(console, root, "pm", "close", "--mission-id", pending.mission_id, code=1)
    assert "尚未验收" in not_accepted and ledger_digest() == before, not_accepted
    # Model a legacy closed state with no durable closure receipt, only in this disposable fixture.
    with closing(sqlite3.connect(store.db_path)) as db, db:
        deleted = db.execute("DELETE FROM events WHERE event_type='CLOSURE_COMPLETED'").rowcount
        assert deleted == 1
    before = ledger_digest()
    unverified = run_cli(console, root, "pm", "close", "--mission-id", mission, code=1)
    assert "回执" in unverified and "核对" in unverified and ledger_digest() == before, unverified
    return {
        "mission": mission,
        "first_close": first,
        "replayed_close": second,
        "accepted": accepted,
        "unchanged_ledger": expected,
        "unaccepted": not_accepted,
        "missing_receipt": unverified,
    }


def main(evidence: Path, console: Path) -> None:
    import auto_pm

    assert Path(auto_pm.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()), (
        "Not running from the installed wheel"
    )
    evidence.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="sw008-complete-") as tmp:
        root = Path(tmp)
        os.environ["AUTO_PM_AUDIT_DIR"] = str(root / "audit")
        os.environ["GIT_CONFIG_GLOBAL"] = str(root / "synthetic.gitconfig")
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        os.environ["AUTO_PM_COCKPIT_APPROVER"] = "合成验收人"
        results = {
            "change_orders": check_changes(root / "合成治理", console, evidence),
            "missions": check_missions(root, console, evidence),
        }
        (evidence / "completion-evidence.json").write_text(
            json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print("Installed GUI and CLI completion receipts verified.")


if __name__ == "__main__":
    if sys.argv[1] in {"gui", "gui-denied"}:
        gui_changes(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[1] == "gui-denied")
    elif sys.argv[1] == "pm-gui":
        pm_window(Path(sys.argv[2]), sys.argv[3], Path(sys.argv[4]))
    else:
        main(Path(sys.argv[1]), Path(sys.argv[2]))
