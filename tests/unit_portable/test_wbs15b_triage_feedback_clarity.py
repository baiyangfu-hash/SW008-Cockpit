"""Regression tests for WBS-15B daily triage load-vs-submit clarity, discard guard, and feedback chain."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import auto_pm


def test_wbs15b_triage_qml_distinguishes_load_and_submit_with_unique_objectnames() -> None:
    qml_root = Path(auto_pm.__file__).resolve().parent / "ui" / "qml"
    queue_text = (qml_root / "components" / "DailyIntakeQueue.qml").read_text(encoding="utf-8")
    view_text = (qml_root / "views" / "BossCockpitView.qml").read_text(encoding="utf-8")
    routing_text = (qml_root / "components" / "DailyRoutingOptions.qml").read_text(encoding="utf-8")
    strip_text = (qml_root / "components" / "BossAttentionStrip.qml").read_text(encoding="utf-8")

    # Inbox reload button must no longer share ambiguous "继续分诊" wording with form submission.
    assert 'text: "继续分诊"' not in queue_text
    assert "载入原需求" in queue_text
    assert 'objectName: "resumeDailyNote"' in queue_text
    assert "继续提交分诊" in view_text
    assert "载入原需求" in strip_text

    assert 'objectName: "activeRawNoteBanner"' in view_text
    assert 'objectName: "discardDailyDialog"' in view_text
    assert 'objectName: "discardDailyMessage"' in view_text
    assert 'objectName: "discardDailyCancel"' in view_text
    assert 'objectName: "discardDailyConfirm"' in view_text
    assert 'objectName: "dailyReceiptBanner"' in view_text
    assert 'objectName: "dailyReceipt"' in view_text
    assert "signal inputEdited()" in routing_text


_QT_CHILD = r"""
import hashlib
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from PySide6.QtCore import QPoint, Qt, QUrl
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtTest import QTest

from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.daily_triage_service import DailyTriageService
from auto_pm.application.core.github_integration import save_github_enabled
from auto_pm.application.core.lease_handover_service import AGENT_MARKERS
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui import boss_qml_window

base = Path(sys.argv[1])
for marker in (*AGENT_MARKERS, "GEMINI_CLI", "GEMINI_CLI_SESSION_ID"):
    os.environ.pop(marker, None)
for key in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
    os.environ[key] = str(base / "profile")

proj = base / "triage-unknown-stack"
proj.mkdir(parents=True)
(proj / "README.md").write_text("# Unknown stack project\n", encoding="utf-8")
(proj / "sample.txt").write_text("line1\n", encoding="utf-8")


def git(*args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "AUTO_PM_"))}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="Fixture",
        GIT_AUTHOR_EMAIL="fixture@example.invalid",
        GIT_COMMITTER_NAME="Fixture",
        GIT_COMMITTER_EMAIL="fixture@example.invalid",
    )
    subprocess.run(["git", "-C", str(proj), *args], check=True, env=env, capture_output=True)


def dir_digest(folder: Path) -> dict[str, str]:
    digest = {}
    for p in sorted(folder.rglob("*")):
        rel = str(p.relative_to(folder))
        if p.is_file():
            digest[rel] = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
        elif p.is_dir():
            digest[f"{rel}/"] = "dir"
    return digest


git("init", "-q", "-b", "main")
pin = secrets.token_urlsafe(24)
ApprovalProofService(proj).write_working_keys([make_key("Synthetic owner", pin, n=1024)])
git("add", ".")
git("commit", "-qm", "init unknown-stack triage project")
slot = register_personal_workspace(proj)
pid = f"LOCAL-{slot.name[:16].upper()}"
save_github_enabled(proj, False)
before_project = dir_digest(proj)

app = QGuiApplication([])
QQuickStyle.setStyle("Basic")
engine = QQmlApplicationEngine()
bridge = boss_qml_window.build_cockpit_bridge(str(proj))
engine.rootContext().setContextProperty("pmCockpitBridge", bridge)
qml = Path(boss_qml_window.__file__).parent / "qml" / "boss_main.qml"
engine.load(QUrl.fromLocalFile(str(qml)))
window, = engine.rootObjects()
bridge.open_studio_window()


def find_all(name: str):
    hits = []
    def visit(item):
        if item.objectName() == name and item.isVisible() and item.width() > 0:
            hits.append(item)
        for child in item.childItems():
            visit(child)
    visit(window.contentItem())
    return hits


def find(name: str):
    hits = find_all(name)
    return hits[0] if hits else None


def find_any_object(name: str):
    from PySide6.QtCore import QObject
    return window.findChild(QObject, name)


def wait(probe, timeout_s: float = 8.0, label: str = ""):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        val = probe()
        if val:
            return val
        QTest.qWait(25)
        time.sleep(0.01)
    receipt = find("dailyReceipt")
    raise AssertionError(
        f"Timed out waiting for {label or probe}: "
        f"receipt={receipt.property('text') if receipt else None!r} "
        f"queue={service.queue(pid)!r} "
        f"pending={bridge.pending_tasks()!r}"
    )


def click_item(control) -> None:
    point = control.mapToScene(control.boundingRect().center())
    if point.y() > window.height() - 16 or point.y() < 40:
        ancestor = control.parentItem()
        while ancestor and ancestor.metaObject().indexOfProperty("contentY") < 0:
            ancestor = ancestor.parentItem()
        if ancestor:
            ancestor.setProperty("contentY", max(0, ancestor.property("contentY") + point.y() - window.height() / 2))
            QTest.qWait(40)
            point = control.mapToScene(control.boundingRect().center())
    assert 0 <= point.y() < window.height(), (control.objectName(), point, window.height())
    QTest.mouseClick(
        window,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
        QPoint(round(point.x()), round(point.y())),
    )
    QTest.qWait(50)


def click(name: str, index: int = 0) -> None:
    QTest.qWait(120)
    ctrl = wait(lambda: btns[index] if len(btns := find_all(name)) > index and btns[index].isEnabled() else None)
    click_item(ctrl)


def luma(color_val) -> float:
    c = QColor(color_val)
    return 0.2126 * c.red() + 0.7152 * c.green() + 0.0722 * c.blue()


service = DailyTriageService(proj)
store = ContinuityStore(proj)
results = {}

try:
    wait(lambda: window.property("currentProjectId") == pid)
    view = next(
        obj for obj in window.findChildren(type(window.contentItem()))
        if obj.property("dailyReceiptTone") is not None
    )

    # 1. Submit on unknown-stack project without domain -> note retained, clear error feedback
    obj_field = wait(lambda: find("planningObjective"))
    obj_field.setProperty("text", "补充温控联锁说明")
    click("submitDailyNote")

    err_receipt = wait(lambda: r.property("text") if (r := find("dailyReceipt")) and r.property("text") else "")
    results["step1_error_receipt"] = err_receipt
    results["step1_tone"] = str(view.property("dailyReceiptTone"))
    results["step1_receipt_luma"] = round(luma(find("dailyReceipt").property("color")), 1)
    results["step1_objective_luma"] = round(luma(find("planningObjective").property("color")), 1)
    results["step1_files_luma"] = round(luma(find("dailyFiles").property("color")), 1)
    results["step1_banner_visible"] = bool(find("activeRawNoteBanner"))
    results["step1_submit_text"] = str(find("submitDailyNote").property("text"))
    resume_btn = wait(lambda: find("resumeDailyNote"), timeout_s=2.0, label="immediate_raw_note_in_inbox")
    results["step1_inbox_btn_text"] = str(resume_btn.property("text"))
    q1 = service.queue(pid)
    results["step1_queue_counts"] = {"notes": len(q1["notes"]), "items": len(q1["items"])}

    # 2. Editing a supplementary field immediately clears stale error receipt
    domain_field = wait(lambda: find("dailyDomain"))
    domain_field.setProperty("text", "SCPT")
    QTest.qWait(40)
    results["step2_receipt_after_domain_edit"] = str(view.property("dailyReceipt"))

    files_field = wait(lambda: find("dailyFiles"))
    files_field.setProperty("text", "sample.txt")
    acc_field = wait(lambda: find("planningAcceptance"))
    acc_field.setProperty("text", "温控联锁说明清晰可读")
    QTest.qWait(40)
    results["step2_receipt_after_more_edits"] = str(view.property("dailyReceipt"))

    # 3. Clicking inbox reload button with unsaved inputs opens discard guard; Cancel preserves all inputs
    click("resumeDailyNote")
    discard_dlg = find_any_object("discardDailyDialog")
    wait(lambda: bool(discard_dlg and discard_dlg.property("visible")))
    discard_msg = str(find_any_object("discardDailyMessage").property("text"))
    results["step3_guard_opened"] = True
    results["step3_guard_message"] = discard_msg
    cancel_btn = find_any_object("discardDailyCancel")
    cancel_btn.click()
    QTest.qWait(50)
    results["step3_guard_closed_after_cancel"] = not bool(discard_dlg.property("visible"))
    results["step3_preserved_inputs"] = {
        "domain": str(find("dailyDomain").property("text")),
        "files": str(find("dailyFiles").property("text")),
        "acceptance": str(find("planningAcceptance").property("text")),
        "rawNoteId_nonempty": bool(view.property("rawNoteId")),
    }

    # 4. Click "继续提交分诊" -> single PROPOSED item on same request_id, clear success receipt, no duplicate
    click("submitDailyNote")
    ok_receipt = wait(lambda: r.property("text") if (r := find("dailyReceipt")) and "已提出分诊建议" in str(r.property("text")) else "")
    results["step4_success_receipt"] = ok_receipt
    results["step4_tone"] = str(view.property("dailyReceiptTone"))
    results["step4_banner_hidden"] = find("activeRawNoteBanner") is None
    wait(lambda: find("resumeDailyNote") is None, timeout_s=2.0, label="stale_raw_note_cleared_immediately")
    q4 = wait(lambda: q if len((q := service.queue(pid))["items"]) == 1 and len(q["notes"]) == 0 else None)
    results["step4_queue_counts"] = {"notes": len(q4["notes"]), "items": len(q4["items"])}
    results["step4_same_request_id"] = q4["items"][0]["request_id"] == q1["notes"][0]["request_id"]

    # 5. Second missing-domain note -> "另提一件事" triggers discard guard -> Confirm clears form, note stays in inbox -> load cleanly
    find("planningObjective").setProperty("text", "第二条待补分诊原话")
    click("submitDailyNote")
    wait(lambda: "原话已保留" in str(view.property("dailyReceipt")))
    find("planningAcceptance").setProperty("text", "临时未提交验收")
    QTest.qWait(40)
    click("clearDailyNoteButton")
    wait(lambda: bool(discard_dlg.property("visible")))
    find_any_object("discardDailyConfirm").click()
    QTest.qWait(60)
    results["step5_cleared_after_confirm"] = {
        "rawNoteId": str(view.property("rawNoteId")),
        "objective": str(find("planningObjective").property("text")),
        "note_still_in_inbox": len(service.queue(pid)["notes"]) == 1,
    }
    # Load from inbox when form is empty -> no discard dialog, loads with info receipt
    QTest.qWait(120)
    resume_btn2 = wait(lambda: find("resumeDailyNote"))
    results["step5_unloaded_inbox_btn_text"] = str(resume_btn2.property("text"))
    click("resumeDailyNote")
    QTest.qWait(60)
    results["step5_no_guard_when_empty"] = not bool(discard_dlg.property("visible"))
    results["step5_loaded_tone"] = str(view.property("dailyReceiptTone"))
    results["step5_loaded_receipt"] = str(view.property("dailyReceipt"))

    # Supplement & submit note #2 -> item #2 PROPOSED
    wait(lambda: find("dailyDomain")).setProperty("text", "SCPT")
    wait(lambda: find("dailyFiles")).setProperty("text", "sample.txt")
    click("submitDailyNote")
    wait(lambda: len(service.queue(pid)["items"]) == 2 and len(service.queue(pid)["notes"]) == 0)

    # 6. Complete feedback chain: reject item #2 + wrong PIN error on item #1 + confirm item #1
    wait(lambda: len(find_all("rejectDailyItem")) == 2)
    click("rejectDailyItem", 1)
    pin_field = wait(lambda: find("humanProofInput"))
    pin_field.setProperty("text", pin)
    click("humanProofSubmit")
    wait(lambda: not find("humanProofInput"))
    rej_receipt = wait(lambda: str(view.property("dailyReceipt")) if "已退回" in str(view.property("dailyReceipt")) else "")
    results["step6_reject_receipt"] = rej_receipt
    results["step6_reject_tone"] = str(view.property("dailyReceiptTone"))

    # Wrong PIN on remaining item -> error tone, stays PROPOSED
    click("confirmDailyItem")
    pin_field = wait(lambda: find("humanProofInput"))
    pin_field.setProperty("text", "wrong-pin-value")
    click("humanProofSubmit")
    wait(lambda: not find("humanProofInput"))
    QTest.qWait(80)
    results["step6_wrong_pin_tone"] = str(view.property("dailyReceiptTone"))
    results["step6_wrong_pin_receipt"] = str(view.property("dailyReceipt"))

    # Valid PIN on remaining item -> CONFIRMED, success tone
    click("confirmDailyItem")
    pin_field = wait(lambda: find("humanProofInput"))
    pin_field.setProperty("text", pin)
    click("humanProofSubmit")
    wait(lambda: not find("humanProofInput"))
    conf_receipt = wait(lambda: str(view.property("dailyReceipt")) if "已确认办理方式" in str(view.property("dailyReceipt")) else "")
    results["step6_confirm_receipt"] = conf_receipt
    results["step6_confirm_tone"] = str(view.property("dailyReceiptTone"))

    final_items = service.queue(pid)["items"]
    results["final_statuses"] = sorted(item["status"] for item in final_items)
    results["missions_created"] = len(store.list_missions(pid))
    after_project = dir_digest(proj)
    added = sorted(set(after_project) - set(before_project))
    removed = sorted(set(before_project) - set(after_project))
    changed = sorted(k for k in set(after_project) & set(before_project) if after_project[k] != before_project[k])
    non_runtime_added = [p for p in added if not p.replace("\\", "/").startswith(".auto-pm/")]
    results["project_files_unchanged"] = not non_runtime_added and not removed and not changed
    results["project_diff"] = {"added": added, "removed": removed, "changed": changed}

    print("WBS15B_RESULT:" + json.dumps(results, ensure_ascii=False))
finally:
    window.close()
    assert boss_qml_window.shutdown_cockpit(engine, bridge)
"""


def test_wbs15b_triage_load_vs_submit_discard_guard_stale_clear_and_confirm_reject(
    tmp_path: Path,
) -> None:
    repo_root = Path(auto_pm.__file__).resolve().parent.parent
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("GIT_", "AUTO_PM_", "GEMINI_"))
    }
    env.update(
        QT_QPA_PLATFORM="offscreen",
        QT_QUICK_BACKEND="software",
        QML_DISABLE_DISK_CACHE="1",
        PYTHONIOENCODING="utf-8",
        PYTHONPATH=str(repo_root),
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", _QT_CHILD, str(tmp_path)],
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=90,
        check=False,
    )
    assert proc.returncode == 0, f"WBS-15B Qt child failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    payload = None
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("WBS15B_RESULT:"):
            payload = json.loads(line[len("WBS15B_RESULT:") :])
            break
    assert payload is not None, f"Missing WBS15B_RESULT:\n{proc.stdout}"

    assert "原话已保留（尚未生成分诊单）" in payload["step1_error_receipt"]
    assert payload["step1_tone"] == "error"
    assert payload["step1_receipt_luma"] > 200.0
    assert payload["step1_objective_luma"] > 200.0
    assert payload["step1_files_luma"] > 200.0
    assert payload["step1_banner_visible"] is True
    assert payload["step1_submit_text"] == "继续提交分诊"
    assert payload["step1_inbox_btn_text"] == "重新载入原需求"
    assert payload["step1_queue_counts"] == {"notes": 1, "items": 0}

    assert payload["step2_receipt_after_domain_edit"] == ""
    assert payload["step2_receipt_after_more_edits"] == ""

    assert payload["step3_guard_opened"] is True
    for field_name in ("验收条件", "技术域", "拟改文件", "继续提交分诊"):
        assert field_name in payload["step3_guard_message"]
    assert payload["step3_guard_closed_after_cancel"] is True
    assert payload["step3_preserved_inputs"] == {
        "domain": "SCPT",
        "files": "sample.txt",
        "acceptance": "温控联锁说明清晰可读",
        "rawNoteId_nonempty": True,
    }

    assert "已提出分诊建议" in payload["step4_success_receipt"]
    assert payload["step4_tone"] == "success"
    assert payload["step4_banner_hidden"] is True
    assert payload["step4_queue_counts"] == {"notes": 0, "items": 1}
    assert payload["step4_same_request_id"] is True

    assert payload["step5_cleared_after_confirm"] == {
        "rawNoteId": "",
        "objective": "",
        "note_still_in_inbox": True,
    }
    assert payload["step5_unloaded_inbox_btn_text"] == "载入原需求"
    assert payload["step5_no_guard_when_empty"] is True
    assert payload["step5_loaded_tone"] == "info"
    assert "已载入原话" in payload["step5_loaded_receipt"] and "尚未提交" in payload["step5_loaded_receipt"]

    assert "已退回，不会建工单" in payload["step6_reject_receipt"]
    assert payload["step6_reject_tone"] == "success"
    assert payload["step6_wrong_pin_tone"] == "error"
    assert payload["step6_wrong_pin_receipt"]
    assert "已确认办理方式" in payload["step6_confirm_receipt"]
    assert payload["step6_confirm_tone"] == "success"

    assert payload["final_statuses"] == ["CONFIRMED", "REJECTED"]
    assert payload["missions_created"] == 0
    assert payload["project_files_unchanged"] is True, payload.get("project_diff")
