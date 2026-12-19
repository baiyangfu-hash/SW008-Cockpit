"""Regression tests for WBS-15 main-window read-only onboarding wizard and dark readability."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

import auto_pm
from auto_pm.application.core.agent_onboard_service import AgentOnboardService
from auto_pm.application.core.daily_triage_service import DailyTriageService
from auto_pm.application.core.github_integration import save_github_enabled
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui.cli.onboard_summary import checked_guidance
from auto_pm.ui.onboarding_wizard import build_onboarding_report, build_onboarding_summary


def _git(folder: Path, *args: str) -> None:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("GIT_", "AUTO_PM_"))
    }
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    subprocess.run(["git", "-C", str(folder), *args], check=True, env=env, capture_output=True)


def _dir_digest(folder: Path) -> dict[str, str]:
    digest: dict[str, str] = {}
    for path in sorted(folder.rglob("*")):
        rel = str(path.relative_to(folder))
        if path.is_file():
            digest[rel] = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
        elif path.is_dir():
            digest[f"{rel}/"] = "dir"
    return digest


@pytest.fixture()
def isolated_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = tmp_path / "profile"
    profile.mkdir()
    for var in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.setenv(var, str(profile))
    return profile


def _handoff_reader(workspace: Path) -> Any:
    service = AgentOnboardService(workspace)
    return lambda pid: service.build_handoff(
        pid, cli_argv=[sys.executable, "-m", "auto_pm", "--workspace", str(workspace)]
    )


def test_summary_no_git_zero_orders_offline_and_never_fabricates_business_id(
    tmp_path: Path, isolated_profile: Path
) -> None:
    project_dir = tmp_path / "s15a-no-git"
    project_dir.mkdir()
    (project_dir / "README.md").write_text("# No Git Project\n", encoding="utf-8")
    slot = register_personal_workspace(project_dir)
    pid = f"LOCAL-{slot.name[:16].upper()}"
    save_github_enabled(project_dir, False)

    before_project = _dir_digest(project_dir)
    before_slot = _dir_digest(slot)

    cli_report = AgentOnboardService(project_dir).onboard(project_id=pid)
    expected_handoff, expected_hint = checked_guidance(
        cli_report, False, blocked_hint="先核对上方阻断项。"
    )

    summary = build_onboarding_summary(
        pid,
        workspace_root=project_dir,
        control_root=project_dir,
        read_handoff=_handoff_reader(project_dir),
    )
    report = build_onboarding_report(
        pid,
        workspace_root=project_dir,
        control_root=project_dir,
        read_handoff=_handoff_reader(project_dir),
    )

    assert summary["ok"] is True
    assert summary["read_only"] is True
    assert summary["business_id"] == ""
    assert summary["registration_id"] == pid
    assert "无业务编号" in summary["identity_line"]
    assert pid in summary["identity_line"]
    assert summary["stage"] == cli_report["stage"] == "zero_order"
    assert summary["next_action"] == cli_report["next_action"] == "AWAIT_REQUIREMENT"
    assert summary["zero_orders"] is True
    assert summary["handoff_summary"] == expected_handoff == "无交接，当前工程零工单"
    assert summary["next_step"] == expected_hint
    assert summary["git_tone"] == "warn"
    assert "无本地 Git" in summary["git_status"]
    assert summary["spec_tone"] == "unchecked"
    assert "不改工程文件" in summary["read_boundary_note"]
    assert "不要求连 GitHub" in summary["read_boundary_note"]
    assert "不授权 Agent 开工" in summary["read_boundary_note"]

    assert report["ok"] is True
    assert report["read_only"] is True
    assert "# 驾驶舱入门体检报告" in report["markdown"]
    assert "无交接，当前工程零工单" in report["markdown"]
    assert "查看报告不授权 Agent 开工" in report["notice"]

    assert _dir_digest(project_dir) == before_project
    assert _dir_digest(slot) == before_slot
    assert not (project_dir / ".git").exists()


def test_summary_git_no_commit_separates_business_id_and_flags_unbound_spec(
    tmp_path: Path, isolated_profile: Path
) -> None:
    project_dir = tmp_path / "s15b-no-commit"
    project_dir.mkdir()
    (project_dir / "README.md").write_text("# Git No Commit\n", encoding="utf-8")
    (project_dir / ".copier-answers.yml").write_text(
        "project_id: SIM-150\nproject_name: 入门测试B\nstack: python\n",
        encoding="utf-8",
    )
    _git(project_dir, "init", "-q")
    slot = register_personal_workspace(project_dir)
    pid = f"LOCAL-{slot.name[:16].upper()}"
    save_github_enabled(project_dir, False)

    before_project = _dir_digest(project_dir)

    summary = build_onboarding_summary(
        pid,
        workspace_root=project_dir,
        control_root=project_dir,
        read_handoff=_handoff_reader(project_dir),
    )

    assert summary["ok"] is True
    assert summary["business_id"] == "SIM-150"
    assert summary["registration_id"] == pid
    assert "业务编号 SIM-150" in summary["identity_line"]
    assert f"登记编号 {pid}" in summary["identity_line"]
    assert summary["git_tone"] == "warn"
    assert "尚无首次提交" in summary["git_status"]
    assert summary["spec_tone"] == "unchecked"
    assert "python" in summary["spec_missing"]
    assert "缺项" in summary["spec_status"]
    assert _dir_digest(project_dir) == before_project


def test_summary_with_open_triage_note_matches_cli_clarification_stage(
    tmp_path: Path, isolated_profile: Path
) -> None:
    project_dir = tmp_path / "s15c-with-triage"
    project_dir.mkdir()
    (project_dir / "README.md").write_text("# With Triage\n", encoding="utf-8")
    (project_dir / ".copier-answers.yml").write_text(
        "project_id: SIM-151\nproject_name: 入门测试C\nstack: python\n",
        encoding="utf-8",
    )
    _git(project_dir, "init", "-q")
    _git(project_dir, "add", ".")
    _git(project_dir, "commit", "-q", "-m", "init S15C")
    slot = register_personal_workspace(project_dir)
    pid = f"LOCAL-{slot.name[:16].upper()}"
    save_github_enabled(project_dir, False)
    DailyTriageService(project_dir).record(pid, "补充只读入门状态检查", request_id="REQ-S15-01")

    before_project = _dir_digest(project_dir)
    cli_report = AgentOnboardService(project_dir).onboard(project_id=pid)
    expected_handoff, expected_hint = checked_guidance(
        cli_report, False, blocked_hint="先核对上方阻断项。"
    )

    summary = build_onboarding_summary(
        pid,
        workspace_root=project_dir,
        control_root=project_dir,
        read_handoff=_handoff_reader(project_dir),
    )

    assert summary["ok"] is True
    assert summary["stage"] == "clarification"
    assert summary["next_action"] == "CLARIFY_OR_PREPARE_SCOPE"
    assert summary["zero_orders"] is False
    assert summary["handoff_summary"] == expected_handoff
    assert summary["next_step"] == expected_hint
    assert "待整理原话 1" in summary["open_counts_text"]
    assert summary["git_tone"] == "pass"
    assert "已有 Git 基线提交" in summary["git_status"]
    assert _dir_digest(project_dir) == before_project


def test_summary_and_report_fail_closed_on_unknown_project(
    tmp_path: Path, isolated_profile: Path
) -> None:
    project_dir = tmp_path / "s15d-valid"
    project_dir.mkdir()
    (project_dir / "README.md").write_text("# Valid\n", encoding="utf-8")
    register_personal_workspace(project_dir)

    summary = build_onboarding_summary(
        "LOCAL-0000000000000000",
        workspace_root=project_dir,
        control_root=project_dir,
        read_handoff=_handoff_reader(project_dir),
    )
    report = build_onboarding_report(
        "LOCAL-0000000000000000",
        workspace_root=project_dir,
        control_root=project_dir,
        read_handoff=_handoff_reader(project_dir),
    )

    assert summary["ok"] is False
    assert summary["read_only"] is True
    assert summary["handoff_summary"] == "无法核验"
    assert summary["problem"]
    assert report["ok"] is False
    assert "无法核验" in report["markdown"]


def test_onboarding_wizard_qml_guards_and_no_objectname_collisions() -> None:
    qml_root = Path(auto_pm.__file__).resolve().parent / "ui" / "qml"
    card = qml_root / "components" / "OnboardingWizardCard.qml"
    view = qml_root / "views" / "BossCockpitView.qml"
    queue = qml_root / "components" / "DailyIntakeQueue.qml"
    assert card.is_file() and view.is_file() and queue.is_file()

    card_text = card.read_text(encoding="utf-8")
    view_text = view.read_text(encoding="utf-8")
    queue_text = queue.read_text(encoding="utf-8")

    assert 'objectName: "onboardingWizardCard"' in card_text
    assert 'objectName: "openMainOnboardReport"' in card_text
    assert 'objectName: "mainOnboardReportDialog"' in card_text
    assert 'objectName: "mainOnboardReportText"' in card_text
    assert "readOnly: true" in card_text
    assert "Components.OnboardingWizardCard" in view_text
    assert 'import "../theme"' in queue_text
    for existing in (
        "confirmDailyItem",
        "approveScopeButton",
        "acceptMissionButton",
        "focusManualTicketButton",
        "changeReviewButton",
        "copyProjectOnboardButton",
    ):
        assert f'objectName: "{existing}"' not in card_text


_QT_CHILD = r"""
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

from PySide6.QtCore import QMetaObject, QObject, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication

from auto_pm.application.core.daily_triage_service import DailyTriageService
from auto_pm.application.core.github_integration import save_github_enabled
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui.boss_qml_window import shutdown_cockpit
from auto_pm.ui.personal_cockpit import PersonalCockpit

workdir = Path(sys.argv[1])
app = QApplication([])
app.setQuitOnLastWindowClosed(False)


def git(folder: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("GIT_", "AUTO_PM_"))}
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_AUTHOR_NAME="Test",
        GIT_AUTHOR_EMAIL="test@example.com",
        GIT_COMMITTER_NAME="Test",
        GIT_COMMITTER_EMAIL="test@example.com",
    )
    subprocess.run(["git", "-C", str(folder), *args], check=True, env=env, capture_output=True)


def dir_digest(folder: Path) -> dict[str, str]:
    result = {}
    for path in sorted(folder.rglob("*")):
        rel = str(path.relative_to(folder))
        if path.is_file():
            result[rel] = hashlib.sha256(path.read_bytes()).hexdigest()[:16]
        elif path.is_dir():
            result[f"{rel}/"] = "dir"
    return result


def luminance(color_val) -> float:
    c = QColor(color_val)
    return 0.2126 * c.red() + 0.7152 * c.green() + 0.0722 * c.blue()


def inspect_window(folder: Path, *, check_inbox_labels: bool = False) -> dict:
    before = dir_digest(folder)
    session = PersonalCockpit(workdir / "demo", lambda: None)
    session.open_folder(folder, restore=True)
    try:
        idle_ticks = 0
        for _ in range(100):
            app.processEvents()
            win = session.engine.rootObjects()[0]
            busy = bool(session.bridge and session.bridge.pending_tasks())
            has_project = bool(win.property("currentProjectId"))
            if not busy and has_project:
                idle_ticks += 1
                if idle_ticks >= 3:
                    break
            else:
                idle_ticks = 0
            QTimer.singleShot(40, app.quit)
            app.exec()
        QTimer.singleShot(80, app.quit)
        app.exec()
        win = session.engine.rootObjects()[0]
        strip = win.findChild(QObject, "bossAttentionStrip")
        card = win.findChild(QObject, "onboardingWizardCard")
        ident = win.findChild(QObject, "onboardingIdentityLine")
        headline = win.findChild(QObject, "onboardingHandoffHeadline")
        next_step = win.findChild(QObject, "onboardingNextStep")
        git_chip = win.findChild(QObject, "onboardingGitStatus")
        spec_chip = win.findChild(QObject, "onboardingSpecStatus")
        warn_txt = win.findChild(QObject, "onboardingWarningText")
        boundary = win.findChild(QObject, "onboardingBoundaryNote")
        gh_lbl = win.findChild(QObject, "githubConnectionStatus")
        daily_opt = win.findChild(QObject, "dailyOptions")
        daily_receipt = win.findChild(QObject, "dailyReceipt")

        # Open read-only report dialog from the main window card
        QMetaObject.invokeMethod(card, "openReport")
        QTimer.singleShot(60, app.quit)
        app.exec()
        dialog = win.findChild(QObject, "mainOnboardReportDialog")
        report_text = win.findChild(QObject, "mainOnboardReportText")
        report_notice = win.findChild(QObject, "mainOnboardReportNotice")
        dialog_visible = bool(dialog.property("visible")) if dialog else False
        report_readonly = bool(report_text.property("readOnly")) if report_text else False
        report_markdown = str(report_text.property("text") or "") if report_text else ""
        report_notice_str = str(report_notice.property("text") or "") if report_notice else ""
        if dialog:
            QMetaObject.invokeMethod(dialog, "close")
            app.processEvents()

        # Verify mismatch rejection on bridge
        mismatch = session.bridge.readOnboardingSummary("LOCAL-0000000000000000")

        inbox_light_colors = []
        if check_inbox_labels:
            for obj in win.findChildren(QObject):
                txt = obj.property("text")
                if isinstance(txt, str) and ("本工程收件箱" in txt or "待分诊 ·" in txt):
                    inbox_light_colors.append(round(luminance(obj.property("color")), 1))

        opt_content = daily_opt.property("contentItem") if daily_opt else None
        return {
            "attentionStripVisible": bool(strip.property("visible")) if strip else None,
            "cardVisible": bool(card.property("visible")) if card else None,
            "identityLine": str(ident.property("text") or "") if ident else "",
            "headline": str(headline.property("text") or "") if headline else "",
            "nextStep": str(next_step.property("text") or "") if next_step else "",
            "gitChip": str(git_chip.property("labelText") or "") if git_chip else "",
            "specChip": str(spec_chip.property("labelText") or "") if spec_chip else "",
            "warningVisible": bool(warn_txt.property("visible")) if warn_txt else False,
            "boundary": str(boundary.property("text") or "") if boundary else "",
            "dialogVisible": dialog_visible,
            "reportReadOnly": report_readonly,
            "reportHasHeader": "# 驾驶舱入门体检报告" in report_markdown,
            "reportNotice": report_notice_str,
            "mismatchOk": mismatch.get("ok"),
            "githubStatusLuma": round(luminance(gh_lbl.property("color")), 1) if gh_lbl else 0.0,
            "dailyOptionsLuma": round(luminance(opt_content.property("color")), 1) if opt_content else 0.0,
            "dailyReceiptLuma": round(luminance(daily_receipt.property("color")), 1) if daily_receipt else 0.0,
            "inboxLabelLumas": inbox_light_colors,
            "projectUnchanged": before == dir_digest(folder),
        }
    finally:
        if session.engine is not None and session.bridge is not None:
            shutdown_cockpit(session.engine, session.bridge)


out = {}

# 15-A: No-Git folder, zero orders
p_a = workdir / "s15a-no-git"
p_a.mkdir(parents=True)
(p_a / "README.md").write_text("# S15A\n", encoding="utf-8")
register_personal_workspace(p_a)
save_github_enabled(p_a, False)
out["15A"] = inspect_window(p_a)
out["15A"]["noGitCreated"] = not (p_a / ".git").exists()

# 15-B: Git init, no commit, SIM-150, unbound spec
p_b = workdir / "s15b-no-commit"
p_b.mkdir(parents=True)
(p_b / "README.md").write_text("# S15B\n", encoding="utf-8")
(p_b / ".copier-answers.yml").write_text("project_id: SIM-150\nproject_name: 入门测试B\nstack: python\n", encoding="utf-8")
git(p_b, "init", "-q")
register_personal_workspace(p_b)
save_github_enabled(p_b, False)
out["15B"] = inspect_window(p_b)

# 15-C: Git with commit + open raw triage note
p_c = workdir / "s15c-with-triage"
p_c.mkdir(parents=True)
(p_c / "README.md").write_text("# S15C\n", encoding="utf-8")
(p_c / ".copier-answers.yml").write_text("project_id: SIM-151\nproject_name: 入门测试C\nstack: python\n", encoding="utf-8")
git(p_c, "init", "-q")
git(p_c, "add", ".")
git(p_c, "commit", "-q", "-m", "init S15C")
slot_c = register_personal_workspace(p_c)
pid_c = f"LOCAL-{slot_c.name[:16].upper()}"
save_github_enabled(p_c, False)
DailyTriageService(p_c).record(pid_c, "补充只读入门状态检查", request_id="REQ-S15-01")
out["15C"] = inspect_window(p_c, check_inbox_labels=True)

print("WBS15_QT:" + json.dumps(out, ensure_ascii=False))
"""


def test_main_window_onboarding_wizard_card_report_dialog_and_dark_readability(
    tmp_path: Path,
) -> None:
    profile = tmp_path / "profile"
    workdir = tmp_path / "work"
    profile.mkdir()
    workdir.mkdir()
    repo_root = Path(auto_pm.__file__).resolve().parent.parent
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.upper().startswith(("GIT_", "AUTO_PM_", "GEMINI_"))
    }
    env.update(
        HOME=str(profile),
        USERPROFILE=str(profile),
        APPDATA=str(profile),
        LOCALAPPDATA=str(profile),
        XDG_CONFIG_HOME=str(profile),
        XDG_DATA_HOME=str(profile),
        QT_QPA_PLATFORM="offscreen",
        PYTHONIOENCODING="utf-8",
        PYTHONPATH=str(repo_root),
    )
    proc = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", _QT_CHILD, str(workdir)],
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=90,
        check=False,
    )
    assert proc.returncode == 0, f"Qt child failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    payload = None
    for line in reversed(proc.stdout.splitlines()):
        if line.startswith("WBS15_QT:"):
            payload = json.loads(line[len("WBS15_QT:") :])
            break
    assert payload is not None, f"Missing WBS15_QT payload:\n{proc.stdout}"

    s15a = payload["15A"]
    assert s15a["attentionStripVisible"] is False
    assert s15a["cardVisible"] is True
    assert "无业务编号" in s15a["identityLine"]
    assert "LOCAL-" in s15a["identityLine"]
    assert "无交接，当前工程零工单" in s15a["headline"]
    assert s15a["headline"].count("当前工程零工单") == 1
    assert "等负责人提出需求" in s15a["nextStep"]
    assert "无本地 Git" in s15a["gitChip"]
    assert s15a["warningVisible"] is True
    assert "不要求连 GitHub" in s15a["boundary"]
    assert s15a["dialogVisible"] is True
    assert s15a["reportReadOnly"] is True
    assert s15a["reportHasHeader"] is True
    assert "查看报告不授权 Agent 开工" in s15a["reportNotice"]
    assert s15a["mismatchOk"] is False
    assert s15a["githubStatusLuma"] > 180.0
    assert s15a["dailyOptionsLuma"] > 200.0
    assert s15a["dailyReceiptLuma"] > 200.0
    assert s15a["projectUnchanged"] is True
    assert s15a["noGitCreated"] is True

    s15b = payload["15B"]
    assert s15b["cardVisible"] is True
    assert "业务编号 SIM-150" in s15b["identityLine"]
    assert "登记编号 LOCAL-" in s15b["identityLine"]
    assert "尚无首次提交" in s15b["gitChip"]
    assert "缺项" in s15b["specChip"]
    assert "python" in s15b["specChip"]
    assert s15b["projectUnchanged"] is True

    s15c = payload["15C"]
    assert s15c["attentionStripVisible"] is True
    assert s15c["cardVisible"] is True
    assert "待澄清或分诊" in s15c["headline"]
    assert "待整理原话 1" in s15c["headline"]
    assert "已有 Git 基线提交" in s15c["gitChip"]
    assert s15c["dialogVisible"] is True
    assert s15c["reportReadOnly"] is True
    assert s15c["inboxLabelLumas"] and all(val > 200.0 for val in s15c["inboxLabelLumas"])
    assert s15c["projectUnchanged"] is True
