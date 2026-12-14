"""Drive the installed inbox and triage against synthetic checkouts and their private ledgers."""
import hashlib
import json
import subprocess
import uuid

import pytest
from click.testing import CliRunner

from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.application.core.planning_change_service import planning_changes
from auto_pm.application.core.pm_intake_service import PmIntakeError, PmIntakeService
from auto_pm.domain.change.change_service import ChangeService
from auto_pm.infrastructure.intake_store import IntakeStore
from auto_pm.infrastructure.personal_workspace import register_personal_workspace
from auto_pm.ui.cli.__main__ import cli

A = "SW-2099-903"
B = "SW-2099-904"


def git(directory, *args):
    return subprocess.run(
        ["git", "-C", str(directory), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def invoke(selected, control, *args, refusal=""):
    result = CliRunner().invoke(cli, ["-w", str(selected), "--control-root", str(control), "pm", *args])
    if refusal:
        assert result.exit_code != 0 and refusal in result.output, (result.output, result.exception)
        return None
    assert result.exit_code == 0, (result.output, result.exception)
    # Click <8.2 mixes notices on stderr with the JSON response.
    return json.loads(result.output[result.output.index("{"):])


def add(selected, control, pid, request, *evidence, refusal="", note=""):
    return invoke(
        selected, control, "inbox", "add", "--project-id", pid, "--request-id", request, "--title", request,
        "--kind", "iteration", "--original-words", "Synthetic request", "--affects", "local fixture",
        "--duplicate-check", "checked inbox", "--disposition", "after_current", "--rationale", "finish current work",
        "--alternative", "defer", "--cost-risk", "fixture only",
        *(["--from-note", note] if note else []),
        *[arg for entry in evidence for arg in ("--evidence", entry)],
        refusal=refusal,
    )


@pytest.fixture
def studio(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    for key in ("HOME", "USERPROFILE", "LOCALAPPDATA", "XDG_DATA_HOME"):
        monkeypatch.setenv(key, str(profile))
    root = tmp_path / "primary"
    entries = []
    for pid in (A, B):
        project = root / pid
        project.mkdir(parents=True)
        (project / ".copier-answers.yml").write_text(json.dumps({
            "project_id": pid, "project_name": pid, "stack": "python", "business_line": "SW",
        }), encoding="utf-8")
        (project / "sample.txt").write_text(pid, encoding="utf-8")
        entries.append(dict(project_id=pid, project_root=pid, development_root=pid))
    registry = root / REGISTRY
    registry.parent.mkdir()
    registry.write_text(json.dumps({"schema_version": "workspace-registry.v1", "projects": entries}), encoding="utf-8")
    git(root, "init", "-b", "main")
    git(root, "add", ".")
    git(root, "commit", "-m", "Synthetic workspace")
    slot = register_personal_workspace(root)
    return root, slot


def test_cli_linked_checkout_uses_its_registered_project_and_one_private_inbox(studio, tmp_path):
    root, slot = studio
    station = tmp_path / "station"
    git(root, "worktree", "add", "--detach", str(station), "HEAD")
    (station / A / "station-only.txt").write_text("A", encoding="utf-8")
    (root / A / "primary-only.txt").write_text("primary", encoding="utf-8")
    record = invoke(station, root, "inbox", "note", "--project-id", A, "--request-id", "REQ-RAW",
                    "--title", "Raw", "--original-words", "Synthetic request")
    item = add(station, root, A, "REQ-FILED", "file:station-only.txt", "file:sample.txt",
               note=record["note"]["note_id"])["item"]
    assert item["project_id"] == A
    assert invoke(root, root, "triage", A, "--json")["decide_now"][0]["item_id"] == item["item_id"]
    assert invoke(station, root, "inbox", "list", "--project-id", B)["items"] == []
    add(station, root, A, "REQ-BAD", "file:primary-only.txt", refusal="登记工程内没有")
    assert (slot / ".auto-pm" / "continuity.db").is_file()
    assert all(not (d / ".auto-pm" / "continuity.db").exists() for d in (station, root, root / A, root / B))


def test_sibling_file_debt_row_and_commit_cannot_supply_project_evidence(studio):
    root, _ = studio
    debt_id = "TD-SW904-001"
    for pid, row in ((A, "TD-SW903-001"), (B, debt_id)):
        directory = root / pid / "04_监控" / "02_整改项"
        directory.mkdir(parents=True)
        (directory / "rows.md").write_text(f"| {row} | synthetic |", encoding="utf-8")
    (root / A / "sample.txt").unlink()
    git(root, "add", B)
    git(root, "commit", "-m", "Touch only the sibling")
    sibling_commit = git(root, "rev-parse", "HEAD")
    add(root, root, A, "REQ-WRONG-FILE", "file:sample.txt", refusal="登记工程内没有")
    add(root, root, A, "REQ-WRONG-ROW", "ledger:" + debt_id, refusal="没有此台账行")
    add(root, root, A, "REQ-WRONG-COMMIT", "commit:" + sibling_commit, refusal="没有涉及登记工程")
    item = add(root, root, B, "REQ-CORRECT", f"file:{B}/sample.txt", "ledger:" + debt_id, "commit:" + sibling_commit)
    assert item["item"]["project_id"] == B
    assert invoke(root, root, "inbox", "list", "--project-id", A)["items"] == []


def test_change_evidence_is_scoped_and_namesakes_require_an_explicit_source(studio):
    root, _ = studio
    shared = ChangeService(str(root))
    reference = shared.create_change_request(B, "SCPT", "DEF", ["MODULE"], "fixture", "B change", "test")
    cite = "chg:" + reference.change_number
    add(root, root, A, "REQ-WRONG-CHANGE", cite, refusal="没有相符的变更单")
    add(root, root, B, "REQ-SHARED", cite)
    planning_changes(root).create_change_request(B, "SCPT", "DEF", ["MODULE"], "fixture", "private", "test",
                                                 change_number=reference.change_number)
    add(root, root, B, "REQ-AMBIGUOUS", cite, refusal="有多份")


def test_two_clones_with_same_projects_reject_crossed_roots_and_keep_separate_ledgers(studio, tmp_path):
    root, a_slot = studio
    other = tmp_path / "second"
    git(root, "clone", str(root), str(other))
    b_slot = register_personal_workspace(other)
    with pytest.raises(PmIntakeError, match="账本与指定控制根不一致"):
        PmIntakeService(root, store=IntakeStore(other))
    for owner, note in ((root, "First studio"), (other, "Second studio")):
        invoke(owner, owner, "inbox", "note", "--project-id", A, "--request-id", "REQ-SAME",
               "--title", note, "--original-words", note)
    add(other, root, A, "REQ-CROSSED", "file:sample.txt", refusal="无法核实分诊所属工程")
    invoke(other, root, "triage", A, "--json", refusal="无法核实分诊所属工程")
    for owner, note in ((root, "First studio"), (other, "Second studio")):
        inbox = invoke(owner, owner, "inbox", "list", "--project-id", A)
        assert [entry["original_words"] for entry in inbox["notes"]] == [note]
        assert inbox["items"] == []
    assert a_slot != b_slot
    assert all((slot / ".auto-pm" / "continuity.db").is_file() for slot in (a_slot, b_slot))


def test_preexisting_detached_ledger_remains_read_only(studio, tmp_path):
    template, _ = studio
    root = tmp_path / "legacy"
    git(template, "clone", str(template), str(root))
    record = invoke(root, root, "inbox", "note", "--project-id", A, "--request-id", "REQ-LEGACY",
                    "--title", "Existing note", "--original-words", "Keep this note")
    # Model an existing supported legacy binding on this disposable checkout, with the application closed.
    local = root / ".auto-pm" / "continuity.db"
    identity = str(uuid.uuid4())
    external = tmp_path / identity
    external.mkdir()
    detached = external / "continuity.db"
    local.rename(detached)
    (external / "workspace-identity.json").write_text(json.dumps({
        "workspace_id": identity, "workspace_root": str(root.resolve()),
    }), encoding="utf-8")
    (local.parent / "ledger-binding.json").write_text(json.dumps({
        "workspace_id": identity, "state_root": str(external.resolve()),
    }), encoding="utf-8")
    before = hashlib.sha256(detached.read_bytes()).digest()
    inbox = invoke(root, root, "inbox", "list", "--project-id", A)
    assert inbox["notes"][0]["note_id"] == record["note"]["note_id"]
    invoke(root, root, "inbox", "note", "--project-id", A, "--request-id", "REQ-SECOND",
           "--title", "Second", "--original-words", "Synthetic", refusal="仅可读取")
    assert before == hashlib.sha256(detached.read_bytes()).digest()
    assert not local.exists()


def _review_snapshot(*roots):
    return {
        (n, path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        for n, root in enumerate(roots) for path in root.rglob("*")
    }


@pytest.fixture
def review_studio(studio):
    from auto_pm.application.core.pm_facade_service import PmFacadeService
    from auto_pm.contracts.intake import IntakeClassification
    from auto_pm.contracts.plan_checklist import PlanChecklist, parse_acceptance_check
    from auto_pm.contracts.pm_facade import PlanningExecutionGrant, PmIntent
    from auto_pm.infrastructure.continuity_store import ContinuityStore

    root, slot = studio
    specs = root / "00_Obsidian_Base全局规范文件仓库"
    specs.mkdir()
    doc = specs / "sample.md"
    doc.write_text("---\nspec_id: SIM-01\nversion: V1.0.0\n---\n合成规范\n", encoding="utf-8")
    (specs / "spec_registry.json").write_text(json.dumps({"specs": {"SIM-01": {
        "domain": "python", "lifecycle": "stable", "version": "V1.0.0",
        "canonical_path": specs.name + "/" + doc.name,
    }}}), encoding="utf-8")
    ContinuityStore(root).initialize("2099-01-01T00:00:00+00:00", "synthetic")
    objective = "说明交接日期的填写要求"
    card = PmFacadeService(root).create_planning_scope_card(
        PmIntent(subject_project_id=A, request_id="REQ-EXAMPLE-A", objective=objective,
                 acceptance_criteria=("仅增加一条说明",)),
        scope_paths=("report.txt",), risks=("示例可能造成误解",), non_goals=("不改日期格式",),
        execution_grant=PlanningExecutionGrant(
            adapter="manual", approved_model="manual", declared_dirty_paths=("report.txt",),
            plan_checklist=PlanChecklist(
                original_request=objective, safety_circuit="否", rollback="保留原文",
                acceptance_checks=(parse_acceptance_check("git diff --check => 0"),),
            ),
        ),
        classification=IntakeClassification(kind="BUG", domain="SCPT", impact_scope=("MODULE",)),
    )
    private = planning_changes(root)
    for service, project, title in ((private, B, "Only B"), (ChangeService(str(root)), A, "Only shared")):
        service.create_change_request(project, "SCPT", "DEF", ["MODULE"], "fixture", title,
                                      "synthetic", change_number=card.change_id)
    return root, slot, card.change_id, doc


def _review_reader(root):
    from auto_pm.application.core.change_review import review_change
    from auto_pm.application.core.pm_cockpit_service import PmCockpitService
    from auto_pm.application.core.pm_facade_service import PmFacadeService

    service, facade = PmCockpitService(root), PmFacadeService(root)
    service.snapshot()

    def handoff(pid):
        return service.build_agent_handoff(pid, cli_argv=("auto-pm",))

    def read(pid, number="", selection="", *, current=handoff):
        return review_change(pid, number, selection, current, facade)
    return read, handoff


def test_change_review_shared_and_private_have_distinct_sources(review_studio, tmp_path):
    from auto_pm.application.core.change_review import ChangeReviewError
    from auto_pm.infrastructure.continuity_store import ContinuityStore

    root, slot, number, _ = review_studio
    team = tmp_path / "team"
    git(root, "clone", str(root), str(team))
    ContinuityStore(team).initialize("2099-01-01T00:00:00+00:00", "synthetic")
    for pid in (A, B):
        ChangeService(str(team)).create_change_request(
            pid, "SCPT", "DEF", ["MODULE"], "fixture", f"Team {pid}", "test", change_number=number
        )
    second = planning_changes(root).create_change_request(
        A, "SCPT", "DEF", ["MODULE"], "fixture", "Another A", "same project without a scope card"
    )
    before = _review_snapshot(root, slot, team)
    private, handoff = _review_reader(root)
    shared, _ = _review_reader(team)
    for pid in (A, B):
        assert shared(pid)["source"] == "工程共享目录"
        assert private(pid)["source"] == "个人变更柜"
        row, = shared(pid)["rows"]
        assert shared(pid, **row)["background"] == f"Team {pid}"
        with pytest.raises(ChangeReviewError, match="失效"):
            private(pid, **row)
    rows = {item["number"]: item for item in private(A)["rows"]}
    a = rows[number]
    other = private(A, **rows[second.change_number])
    assert other["background"] == "Another A" and set(other["scope"]) == {"problem"}
    with pytest.raises(ChangeReviewError, match="失效"):
        private(B, **a)
    with pytest.raises(ChangeReviewError, match="未核验"):
        private(A, **a, current=lambda pid: {**handoff(pid), "binding_identity": ""})
    with pytest.raises(ChangeReviewError, match="未核验"):
        private(A, **a, current=lambda pid: handoff(B))
    missing = {**handoff(A), "control_root": ""}
    with pytest.raises(ChangeReviewError, match="来源未核验"):
        private(A, current=lambda pid: missing)
    assert _review_snapshot(root, slot, team) == before


def test_change_review_rejects_stale_ambiguous_and_unproven_rows(review_studio):
    from pathlib import Path

    from auto_pm.application.core.change_review import ChangeReviewError

    root, slot, number, doc = review_studio
    read, _ = _review_reader(root)
    service = planning_changes(root)
    file = Path(service.get_change_request(number, project_id=A).file_path)
    text = file.read_text(encoding="utf-8")
    row, = read(A)["rows"]
    doc.unlink()
    before = _review_snapshot(root, slot)
    assert "规范原文未核验" in read(A, **row)["scope"]["specNote"]
    assert _review_snapshot(root, slot) == before
    file.write_text(text.replace("REQ-EXAMPLE-A", "REQ-OTHER"), encoding="utf-8")
    before = _review_snapshot(root, slot)
    with pytest.raises(ChangeReviewError, match="失效"):
        read(A, **row)
    fresh, = read(A)["rows"]
    assert "未核验" in read(A, **fresh)["scope"]["problem"]
    assert _review_snapshot(root, slot) == before
    for old, replacement in ((A, B), (f"| 变更编号 | {number} |", ""),
                             ("| 项目编号 |", f"| 项目编号 | {B} |\n| 项目编号 |")):
        assert old in text
        file.write_text(text.replace(old, replacement), encoding="utf-8")
        before = _review_snapshot(root, slot)
        with pytest.raises(ChangeReviewError, match="未核验"):
            read(A, **read(A)["rows"][0])
        assert _review_snapshot(root, slot) == before
    file.write_text(text.replace("| 变更状态 | draft |", ""), encoding="utf-8")
    missing = read(A, **read(A)["rows"][0])
    assert missing["status"] == "未核验" and "stage" not in missing["scope"]
    file.write_text(text, encoding="utf-8")
    duplicate = file.parents[4] / "11_监控" / file.name
    duplicate.parent.mkdir()
    duplicate.write_text(text, encoding="utf-8")
    before = _review_snapshot(root, slot)
    with pytest.raises(ChangeReviewError, match="歧义"):
        read(A, **read(A)["rows"][0])
    assert _review_snapshot(root, slot) == before


def test_change_review_unique_sections_and_explicit_status(review_studio):
    from pathlib import Path

    from auto_pm.application.core.change_review import ChangeReviewError

    root, slot, number, _ = review_studio
    read, _ = _review_reader(root)
    file = Path(planning_changes(root).get_change_request(number, project_id=A).file_path)
    original = file.read_text(encoding="utf-8")
    main, ids, domain, application, end = (
        original.index(title) for title in ("## 3.", "### 3.0 ", "### 3.1 ", "### 3.4 ", "## 4.")
    )
    pid = f"| 项目编号 | {A} |"
    other = f"| 项目编号 | {B} |"
    assert main < ids < domain < application < end and original.count(pid) == 1
    approved = "| 变更状态 | approved |\n"
    draft = "| 变更状态 | draft |\n"
    assert original.count(draft) == 1

    def read_body(body):
        file.write_text(body, encoding="utf-8")
        before = _review_snapshot(root, slot)
        try:
            row, = read(A)["rows"]
            return read(A, **row)
        finally:
            assert _review_snapshot(root, slot) == before

    good = read_body(original)
    assert good["status"] == "草稿" and good["scope"]["request"] == "REQ-EXAMPLE-A"
    assert good["scope"]["paths"] == ["report.txt"] and good["scope"]["stage"] == "待本人审批"
    for ambiguous in (
        original.replace(pid, other + "\n" + pid),
        original[:domain] + original[ids:domain].replace(pid, other) + original[domain:],
        original[:main] + original[main:end].replace(pid, other) + original[main:],
        original.replace(pid, pid + "\n" + pid),
        original.replace(f"| 变更编号 | {number} |", f"| 变更编号 | {number} |\n| 变更编号 | {number} |"),
    ):
        with pytest.raises(ChangeReviewError, match="未核验"):
            read_body(ambiguous)
    for unverified in (
        original[:domain] + approved + original[domain:application] + original[end:],
        original[:domain] + approved + original[domain:],
        original[:end] + "### 3.4 申请信息\n" + original[end:],
        original.replace(draft, approved + draft),
        original.replace(draft, "| 变更状态 | unknown |\n"),
    ):
        result = read_body(unverified)
        assert result["status"] == "未核验" and set(result["scope"]) == {"problem"}


_REVIEW_WINDOW = r"""
import sys
from pathlib import Path

from PySide6.QtCore import QObject, QPointF, Qt, QUrl
from PySide6.QtQml import QQmlApplicationEngine
from PySide6.QtQuick import QQuickItem
from PySide6.QtQuickControls2 import QQuickStyle
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

import auto_pm
from auto_pm.ui.boss_qml_window import build_cockpit_bridge, shutdown_cockpit

root, a, b, number = sys.argv[1:]
app = QApplication([])
QQuickStyle.setStyle("Basic")
bridge = build_cockpit_bridge(root, control_root=root)
engine = QQmlApplicationEngine()
engine.rootContext().setContextProperty("pmCockpitBridge", bridge)
try:
    engine.load(QUrl.fromLocalFile(str(Path(auto_pm.__file__).parent / "ui/qml/boss_main.qml")))
    window, = engine.rootObjects()
    window.setProperty("snapshot", bridge.loadSnapshot()["snapshot"])

    def get(name):
        return window.findChild(QObject, name)

    def content(item):
        if item.isVisible():
            if item.property("text"):
                yield item.property("text")
            for child in item.childItems():
                yield from content(child)

    def open_review(project):
        window.selectRegisteredProject(project)
        QTest.qWait(50)
        button = get("changeReviewButton")
        assert isinstance(button, QQuickItem) and button.isEnabled()
        center = button.mapToScene(QPointF(button.width()/2, button.height()/2)).toPoint()
        QTest.mouseClick(window, Qt.LeftButton, Qt.NoModifier, center)
        QTest.qWait(50)
        assert dialog.property("visible") and selector.property("currentIndex") == -1
        assert project in get("reviewSource").property("text")
        assert "个人变更柜" in get("reviewSource").property("text")
        assert not sheet.isVisible() and "选择变更编号" in get("reviewMessage").property("text")
        selector.forceActiveFocus()
        QTest.keyClick(window, Qt.Key_Down)
        QTest.qWait(50)
        assert selector.property("currentText") == number and sheet.isVisible()
        assert sheet.property("reviewOnly")
        timeline = sheet.property("timeline")
        assert (timeline.toVariant() if hasattr(timeline, "toVariant") else timeline) == []
        return "\n".join(content(sheet))

    dialog, selector, sheet = get("changeReviewDialog"), get("reviewChangeNumber"), get("reviewSheet")
    app.clipboard().setText("unchanged")
    a_text = open_review(a)
    assert all(s in a_text for s in ("说明交接日期", "report.txt", "不改日期格式", "仅增加一条说明"))
    assert not any(s in a_text for s in ("Only B", "Only shared", "编辑", "→", "全部通过"))
    assert "业务理由待核对" in a_text
    assert "待本人审批" in get("reviewStatus").property("text")
    assert "REQ-EXAMPLE-A" in get("reviewTimeline").property("bodyText")
    specs = get("reviewSpecifications").property("bodyText")
    assert "SIM-01" in specs and "V1.0.0" in specs and "未核验" in specs
    assert "problem" in bridge.readChangeReview(b, "", "")
    window.selectRegisteredProject(b)
    QTest.qWait(50)
    assert not dialog.property("visible") and not sheet.property("changeNumber")
    window.resize(900, 600)
    b_text = open_review(b)
    assert "Only B" in b_text and "report.txt" not in b_text and "说明交接日期" not in b_text
    assert "未核验" in get("reviewStatus").property("text")
    assert "REQ-EXAMPLE-A" not in get("reviewTimeline").property("bodyText")
    stop = get("reviewStop")
    assert stop.isVisible() and "Agent 不得开工" in stop.property("text")
    assert 0 < stop.mapToScene(QPointF(0, stop.height())).y() < window.height()
    get("reviewReload").click()
    assert selector.property("currentIndex") == -1 and not sheet.isVisible()
    get("reviewClose").click()
    assert get("copyProjectOnboardButton").isEnabled() and app.clipboard().text() == "unchanged"
finally:
    assert shutdown_cockpit(engine, bridge)
"""


def test_change_review_qml_explicit_selection_and_switch(review_studio):
    import os
    import sys
    from pathlib import Path

    import auto_pm

    pytest.importorskip("PySide6")
    root, slot, number, _ = review_studio
    before = _review_snapshot(root, slot)
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QT_QUICK_BACKEND="software",
               QML_DISABLE_DISK_CACHE="1", PYTHONPATH=str(Path(auto_pm.__file__).resolve().parents[1]))
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", _REVIEW_WINDOW, str(root), A, B, number],
        cwd=root.parent, env=env, capture_output=True, timeout=40,
    )
    assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
    assert _review_snapshot(root, slot) == before
