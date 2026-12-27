"""In-memory checks at both agent onboard text output boundaries. No CLI startup."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

import pytest

from auto_pm.application.core.agent_onboard_service import SCHEMA_VERSION
from auto_pm.ui.cli.onboard_report import render_report
from auto_pm.ui.cli.onboard_summary import render_onboard_text

_CONFIRM = "CONFIRM_ORIGINAL_MISSION"


def _candidate(key: str, state: str) -> dict[str, Any]:
    return {
        "mission_id": f"MIS-{key}",
        "request_id": f"REQ-{key}",
        "change_id": f"CHG-{key}",
        "state": state,
        "run_id": f"RUN-{key}",
        "checkpoint_id": f"CP-{key}",
        "checkpoint_summary": f"历史记录 {key}",
        "approved_specifications": [{"spec_id": "EXAMPLE", "version": "1"}],
        "specification_verification": "verified",
        "scope_paths": ["demo.md"],
        "declared_dirty_paths": [],
        "acceptance_criteria": ["核对说明"],
        "workstation_path": "",
        "workstation_owner": "example",
        "workstation_status": "工位已搁置" if state == "PARKED" else "工位已开",
        "resume_action": _CONFIRM,
    }


def _report() -> dict[str, Any]:
    current = _candidate("A", "ACTIVE")
    parked = _candidate("B", "PARKED")
    checks = {
        "project_binding": "pass",
        "control_root_identity": "pass",
        "git_isolation_readiness": "pass",
        "ledger_and_orders": "warn",
        "approval_proof": "unchecked",
        "spec_vault": "unchecked",
        "remote_gates": "unchecked",
    }
    specs = {
        "source_status": "unbound",
        "verification": "unverified",
        "applicable": [],
        "missing": [],
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "read_only": True,
        "zero_orders": False,
        "stage": "handoff_review",
        "next_action": _CONFIRM,
        "handoff_source": "ledger",
        "read_boundary": {
            "ledger_present": True,
            "mode": "ephemeral_temp_snapshot_cleaned",
            "workspace_and_ledger_mutated": False,
            "ephemeral_temp_snapshot_cleaned": True,
            "summary": "仅读取",
        },
        "role": {
            "role_id": "product-pm",
            "selection_basis": "confirm_original_mission",
            "stack_execution_role": "unresolved",
        },
        "project": {
            "project_id": "EXAMPLE",
            "name": "合成",
            "binding_identity": "example",
            "stack": "unknown",
            "source": "personal-workspace",
            "approval_readiness": "BLOCKED",
        },
        "orders": {
            "zero_orders": False,
            "active_missions": [dict(current, title="A")],
            "parked_missions": [dict(parked, title="B")],
            "waiting_missions": [],
            "acceptance_pending_missions": [],
        },
        "resume_pointers": {
            "missions": deepcopy([current, parked]),
            "open_notes": [],
            "pending_scope_cards": [],
            "open_triage_items": [],
        },
        "observed_at": "T",
        "conflicts": [],
        "suggested_docs": [],
        "specifications": specs,
        "handoff_specifications": specs,
        "checks": [
            {"id": key, "label": key, "status": value, "summary": "示例", "observed_at": "T"}
            for key, value in checks.items()
        ],
    }


def _outputs(report: dict[str, Any]) -> tuple[str, str]:
    before = deepcopy(report)
    texts = render_onboard_text(report), render_report(report)
    assert before == report
    for text in texts:
        assert text.count("下一步：") == 1
        assert not any(
            token in text
            for token in (
                "交接可核验",
                "续办指引",
                "continuity checkpoint create",
                "agent desk submit",
                "/station",
            )
        )
    return texts


def test_both_outputs_distinguish_candidates_without_choosing() -> None:
    report = _report()
    report["resume_pointers"]["missions"].reverse()
    for text in _outputs(report):
        assert "有多个原工单，待本人确认" in text
        assert "请本人从候选中确认要核对的原工单。" in text
        assert "当前候选" in text and "搁置候选" in text
        assert "Work 编号未提供" in text and "不按更新时间" in text
        assert "不新建同名单" in text and "不授予执行权限" in text
        for suffix in "AB":
            for key in ("REQ", "MIS", "RUN", "CP"):
                assert f"{key}-{suffix}" in text


def test_evidence_gap_is_local_and_stops_both_outputs() -> None:
    report = _report()
    for row in (report["orders"]["active_missions"][0], report["resume_pointers"]["missions"][0]):
        row.update(
            resume_action="REVIEW_HANDOFF_EVIDENCE",
            workstation_status="原审批或范围绑定无法核验",
            scope_paths=[],
            acceptance_criteria=[],
        )
    report["checks"][3]["status"] = "blocked"
    for text in _outputs(report):
        assert "当前候选 · 交接证据不全" in text and "搁置候选" in text
        assert "停止续办" in text and "原审批或范围绑定无法核验" in text
        assert "MIS-A" in text and "MIS-B" in text


@pytest.mark.parametrize("key", ["run_id", "checkpoint_id", "request_id", "checkpoint_summary"])
def test_blank_evidence_never_becomes_a_resume_instruction(key: str) -> None:
    report = _report()
    for row in (report["orders"]["parked_missions"][0], report["resume_pointers"]["missions"][1]):
        row[key] = ""
    for text in _outputs(report):
        assert "搁置候选 · 交接证据不全" in text and "停止续办" in text


@pytest.mark.parametrize(
    "case",
    [
        "hidden",
        "extra",
        "duplicate",
        "bucket",
        "wrong-action",
        "stale-action",
        "missing",
        "request_id",
        "run_id",
        "checkpoint_id",
        "checkpoint_summary",
        "approval",
        "station",
        "duplicate-request",
        "duplicate-run",
        "duplicate-checkpoint",
    ],
)
def test_inconsistent_candidates_do_not_publish_a_choice(case: str) -> None:
    report = _report()
    orders = report["orders"]
    pointers = report["resume_pointers"]["missions"]
    a, b = pointers
    if case == "hidden":
        pointers.pop()
    elif case == "extra":
        orders["parked_missions"].clear()
    elif case == "duplicate":
        orders["active_missions"].append(orders["active_missions"][0])
    elif case == "bucket":
        orders["parked_missions"][0]["state"] = b["state"] = "ACTIVE"
    elif case == "wrong-action":
        report.update(next_action="RESUME_ACTIVE_MISSION", stage="active_execution")
        pointers.pop()
        a.update(resume_action="RESUME_WORKSTATION", workstation_path="/station")
    elif case == "stale-action":
        orders["active_missions"][0]["resume_action"] = a["resume_action"] = "RESUME_WORKSTATION"
    elif case == "missing":
        del orders["active_missions"][0]["request_id"]
    elif case == "approval":
        a["scope_paths"] = ["other.md"]
    elif case == "station":
        orders["active_missions"][0]["workstation_path"] = a["workstation_path"] = "/station"
    elif case.startswith("duplicate-"):
        key = case.removeprefix("duplicate-") + "_id"
        orders["parked_missions"][0][key] = b[key] = a[key]
    else:
        b[case] = a[case]
    for text in _outputs(report):
        assert "停止续办" in text and "原单" in text
        assert "有多个原工单" not in text and "MIS-A" not in text


def test_two_parked_never_assume_a_current_or_repeat_a_claim_instruction() -> None:
    report = _report()
    a = report["orders"]["active_missions"].pop()
    report["orders"]["parked_missions"].append(a)
    for row in (a, report["resume_pointers"]["missions"][0]):
        row.update(state="PARKED", workstation_status="请沿原单重试领取")
    for text in _outputs(report):
        assert text.count("搁置候选") == 2 and "当前候选" not in text
        assert "重试领取" not in text


def test_one_parked_order_keeps_original_guidance() -> None:
    report = _report()
    report["orders"]["active_missions"].clear()
    report["resume_pointers"]["missions"].pop(0)
    report.update(stage="parked", next_action="RESUME_OR_NEW_REQUIREMENT")
    for row in (report["orders"]["parked_missions"][0], report["resume_pointers"]["missions"][0]):
        row.update(resume_action="RESUME_PARKED", workstation_path="synthetic")
    for render in (render_onboard_text, render_report):
        text = render(report)
        assert "交接可核验，原工单 MIS-B" in text and "搁置候选" not in text
        assert "请本人决定核对原断点还是另提需求。" in text


def test_no_orders_keeps_original_guidance() -> None:
    report = _report()
    report["orders"].update(active_missions=[], parked_missions=[], zero_orders=True)
    report["resume_pointers"]["missions"].clear()
    report.update(zero_orders=True, next_action="AWAIT_REQUIREMENT", stage="zero_order")
    for text in _outputs(report):
        assert "当前工程零工单" in text and "等负责人提出需求。" in text
        assert "候选" not in text


def test_waiting_mission_stays_outside_the_candidate_set() -> None:
    report = _report()
    waiting = _candidate("C", "BLOCKED")
    waiting.update(resume_action="REVIEW_BLOCKED", workstation_status="工位阻塞，待决策")
    report["orders"]["waiting_missions"].append(waiting)
    report["resume_pointers"]["missions"].insert(0, deepcopy(waiting))
    for text in _outputs(report):
        assert text.count("当前候选") == text.count("搁置候选") == 1
        assert "MIS-C" in text and "REVIEW_BLOCKED" in text


def test_duplicate_pointer_cannot_hide_an_original() -> None:
    report = _report()
    pointers = report["resume_pointers"]["missions"]
    pointers[1] = deepcopy(pointers[0])
    for text in _outputs(report):
        assert "停止续办" in text and "MIS-A" not in text


def test_single_active_keeps_checkpoint_across_time_and_unrelated_note() -> None:
    report = _report()
    report["orders"]["parked_missions"].clear()
    report["resume_pointers"]["missions"].pop()
    report.update(stage="active_execution", next_action="RESUME_ACTIVE_MISSION")
    for row in (report["orders"]["active_missions"][0], report["resume_pointers"]["missions"][0]):
        row.update(resume_action="RESUME_WORKSTATION", workstation_path="synthetic")
    for hour, with_note in ((10, False), (11, False), (11, True)):
        report["observed_at"] = f"2026-12-26T{hour}:00:00Z"
        for check in report["checks"]:
            check["observed_at"] = report["observed_at"]
        if with_note:
            note = {"note_id": "N-Y", "request_id": "REQ-Y"}
            report["orders"]["raw_notes"] = [dict(note, title="无关便笺", status="RAW")]
            report["resume_pointers"]["open_notes"] = [note]
        before = deepcopy(report)
        for render in (render_onboard_text, render_report):
            text = render(report)
            assert report == before
            assert "续办指引" not in text and "当前会话已核验" not in text
            assert "continuity checkpoint create" not in text and "agent desk submit" not in text
            assert all(ref in text for ref in ("REQ-A", "MIS-A", "RUN-A", "CP-A", "只读核对"))
            assert "多个原工单" not in text and "当前候选" not in text
            mentions = [line for line in text.splitlines() if "REQ-Y" in line]
            assert len(mentions) == int(with_note)
            assert all("待澄清" in line and "N-Y" in line for line in mentions)


def test_one_parked_order_rejects_different_checkpoint_pointer() -> None:
    report = _report()
    report["orders"]["active_missions"].clear()
    report["resume_pointers"]["missions"].pop(0)
    report.update(stage="parked", next_action="RESUME_OR_NEW_REQUIREMENT")
    for row in (report["orders"]["parked_missions"][0], report["resume_pointers"]["missions"][0]):
        row.update(resume_action="RESUME_PARKED", workstation_path="synthetic")
    for render in (render_onboard_text, render_report):
        text = render(report)
        assert all(ref in text for ref in ("交接可核验，原工单 MIS-B", "RUN-B", "CP-B"))
    conflict = deepcopy(report)
    conflict["resume_pointers"]["missions"][0]["checkpoint_id"] = "CP-QA-OTHER"
    assert conflict["orders"]["parked_missions"][0]["checkpoint_id"] == "CP-B"
    for text in _outputs(conflict):
        assert "原断点无法核验" in text and "停止续办" in text and "只核对原单" in text
        assert "CP-B" not in text and "CP-QA-OTHER" not in text


_CONFLICT = "当前调用目录与控制根不一致，隔离工位只用于执行，不能作控制根。"
_BLOCK = "调用目录不是控制根，请回到原工作区根目录。"


def _control_conflict(report: dict[str, Any]) -> None:
    report.update(stage="conflict", next_action="RESOLVE_CONFLICTS", conflicts=[_CONFLICT])
    report["role"]["selection_basis"] = "conflict_governance"
    report["checks"][1].update(status="blocked", label="控制根与运行身份", summary=_BLOCK)


@pytest.mark.parametrize("group", ["active", "parked", "both"])
def test_control_conflict_preserves_facts_without_offering_a_choice(group: str) -> None:
    report = _report()
    _control_conflict(report)
    missions = report["resume_pointers"]["missions"]
    if group == "both":
        missions.reverse()
        report["checks"][3]["summary"] = "当前焦点工单 1 项；已搁置 Mission 1 项；请本人确认具体原单。"
    else:
        active = group == "active"
        report["orders"]["parked_missions" if active else "active_missions"].clear()
        missions.pop(1 if active else 0)
        for row in (report["orders"][group + "_missions"][0], missions[0]):
            row.update(
                resume_action="RESUME_WORKSTATION" if active else "RESUME_PARKED",
                workstation_path="/station",
            )
    plain, formal = _outputs(report)
    for text in (plain, formal):
        assert all(s in text for s in ("EXAMPLE", "个人登记", _CONFLICT, _BLOCK, "无法核验"))
        assert "conflict" in text and "RESOLVE_CONFLICTS" in text
        assert "下一步：核对原登记与账本后再进行只读体检。" in text.splitlines()
        assert not any(s in text for s in (
            "候选", "确认具体原单", "重试领取", _CONFIRM, "RESUME_WORKSTATION", "RESUME_PARKED",
        ))
    assert all(section in formal for section in ("§1 工程身份", "§5 检查结果", "§8 已知矛盾"))


@pytest.mark.parametrize("conflict", [False, True])
def test_control_conflict_never_hides_a_changed_checkpoint(conflict: bool) -> None:
    report = _report()
    if conflict:
        _control_conflict(report)
    report["resume_pointers"]["missions"][1]["checkpoint_id"] = "CP-QA-OTHER"
    assert report["orders"]["parked_missions"][0]["checkpoint_id"] == "CP-B"
    for text in _outputs(report):
        assert "原断点无法核验" in text and "停止续办" in text
        assert not any(s in text for s in ("CP-B", "CP-QA-OTHER", "候选", "MIS-A", "MIS-B"))


@pytest.mark.parametrize("missing", ["control", "scope", "cleanup"])
def test_control_conflict_still_requires_consistent_evidence(missing: str) -> None:
    report = _report()
    _control_conflict(report)
    if missing == "control":
        report["checks"][1]["status"] = "pass"
    elif missing == "scope":
        del report["resume_pointers"]["missions"][0]["scope_paths"]
    else:
        report["read_boundary"]["ephemeral_temp_snapshot_cleaned"] = False
    for text in _outputs(report):
        assert "无法" in text and "MIS-A" not in text and "MIS-B" not in text
