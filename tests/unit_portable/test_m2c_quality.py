"""Quality outcomes exercised through the installed product using synthetic projects."""
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from auto_pm.application.core.dashboard_service import DashboardService
from auto_pm.application.core.personal_project import REGISTRY
from auto_pm.domain.vartable.parsers.io_points_parser import REQUIRED_COLUMNS
from auto_pm.ui.cli.__main__ import cli

PID = "SW-2099-921"


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    profile = tmp_path / "account"
    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "APPDATA", "LOCALAPPDATA", "USERPROFILE"):
        monkeypatch.setenv(key, str(profile))
    root = tmp_path / "workspace"
    root.mkdir()
    return root


def invoke(root, *args, ok=True):
    result = CliRunner().invoke(cli, ["-w", str(root), *map(str, args)])
    assert (result.exit_code == 0) == ok, (result.output, result.exception)
    if not ok:
        assert isinstance(result.exception, SystemExit), repr(result.exception)
    return result.output


def register(root, pid=PID):
    project = root / f"{pid}_Synthetic"
    project.mkdir()
    (project / ".copier-answers.yml").write_text(f"project_id: {pid}\nproject_name: Synthetic\nstack: python\n", encoding="utf-8")
    registry = root / REGISTRY
    registry.parent.mkdir(exist_ok=True)
    registry.write_text(json.dumps({"schema_version": "workspace-registry.v1", "projects": [
        {"project_id": pid, "project_root": project.name, "development_root": project.name}
    ]}), encoding="utf-8")
    return project


def test_same_table_cli_and_mixed_batch(workspace):
    bad = workspace / "io_points.csv"
    bad.write_text("station,tag\nA,input\n", encoding="utf-8")
    invalid = json.loads(invoke(workspace, "vartable", "parse", "--output-format", "json", bad, ok=False))
    assert invalid["success"] is False and "缺少必需列" in str(invalid["errors"])
    assert "解析失败" in invoke(workspace, "vartable", "parse", bad, ok=False)
    good = workspace / "good" / "io_points.csv"
    good.parent.mkdir()
    good.write_text(",".join(REQUIRED_COLUMNS) + "\nST,DI,I0.0,Input,Sensor,Unit,Synthetic\n", encoding="utf-8")
    assert json.loads(invoke(workspace, "vartable", "parse", "--output-format", "json", good))["success"]
    result = json.loads(invoke(workspace, "vartable", "batch-parse", workspace, "--recursive", "--output-format", "json", ok=False))
    assert (result["success_count"], result["failure_count"]) == (1, 1)
    assert [(Path(row["source_path"]), row["partial"]) for row in result["results"] if not row["success"]] == [(bad, False)]
    assert "失败 1" in invoke(workspace, "vartable", "batch-parse", workspace, "--recursive", ok=False)
    with good.open("a", encoding="utf-8") as stream:
        stream.write("ST,DI,I0.1,,Sensor,Unit,Missing tag\n")
    partial = json.loads(invoke(workspace, "vartable", "parse", "--output-format", "json", good, ok=False))
    assert partial["partial"] and not partial["success"] and partial["entry_count"] == 1
    invoke(workspace, "vartable", "parse", good, ok=False)
    bad.unlink()
    empty = workspace / "empty"
    empty.mkdir()
    assert json.loads(invoke(workspace, "vartable", "batch-parse", empty, "--output-format", "json", ok=False))["total_files"] == 0


def test_junit_skip_fail_and_current_pass(workspace):
    from auto_pm.application.workbench_use_cases import WorkbenchUseCases

    projects = SimpleNamespace(list_projects_cached=lambda: [])
    dashboard = DashboardService(projects, SimpleNamespace(list_all_changes=lambda: []), workspace_root=str(workspace))
    workbench = WorkbenchUseCases(projects, dashboard_service=dashboard)
    cached = workspace / ".pytest_cache" / "v/cache"
    cached.mkdir(parents=True)
    (cached / "nodeids").write_text('["test_sample.py::test_result"]')
    (cached / "lastfailed").write_text('{"test_sample.py::obsolete_failure":true}')
    assert dashboard._collect_test_summary([]) == (0, 0, 0)
    source = workspace / "test_sample.py"
    report = workspace / "coverage/junit/test-results.xml"
    for body, expected in [
        ("import pytest\ndef test_result(): pytest.skip('synthetic')", (0, 0, 1)),
        ("def test_result(): assert False", (0, 1, 0)),
        ("def test_result(): pass", (1, 0, 0)),
        ("", (0, 0, 0)),
    ]:
        source.write_text(body, encoding="utf-8")
        process = subprocess.run(
            [sys.executable, "-I", "-m", "pytest", "-q", "--junitxml", str(report), str(source)],
            cwd=workspace, env={**os.environ, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
            capture_output=True, text=True,
        )
        assert process.returncode == (5 if not body else int(expected[1] > 0)), process.stderr
        view = workbench.get_dashboard_snapshot()
        assert view.success, view.message
        snapshot = view.payload
        assert snapshot is not None
        assert (snapshot.test_passed, snapshot.test_failed, snapshot.test_skipped) == expected
        assert snapshot.test_pass_rate == (100.0 if expected[0] else 0.0)
    report.write_bytes(b"malformed")
    assert dashboard._collect_test_summary([]) == (0, 0, 0)


def test_prototype_round_trip_and_wrong_project(workspace):
    project = register(workspace)
    invoke(workspace, "prototype", "init", "--pid", PID, "--template", "python-cockpit")
    source = project / "02_规划/Html原型预览/index.html"
    contents = source.read_bytes()
    invoke(workspace, "prototype", "check", "--pid", PID)
    invoke(workspace, "prototype", "bundle", "--pid", PID)
    invoke(workspace, "prototype", "archive", "--pid", PID, "--version", "synthetic1")
    bundle, archive = project / "index.html", project / "index_synthetic1_历史备份.html"
    assert bundle.read_bytes() == archive.read_bytes()
    assert b"Inlined script.js" in bundle.read_bytes() and b"Inlined styles.css" in bundle.read_bytes()
    assert source.read_bytes() == contents
    source.with_name("script.js").unlink()
    assert "script.js 缺失" in invoke(workspace, "prototype", "archive", "--pid", PID, "--version", "bad", ok=False)
    assert not (project / "index_bad_历史备份.html").exists()
    for action in ("check", "bundle", "archive", "init"):
        opts = ["--version", "synthetic"] if action == "archive" else []
        invoke(workspace, "prototype", action, "--pid", "SW-2099-999", *opts, ok=False)
    assert not (workspace / "index.html").exists()


def test_python_repair_does_not_report_missing_template_as_compliant(workspace):
    project = register(workspace)
    (project / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    before = (project / "pyproject.toml").read_bytes()
    for flags in (["--dry-run"], []):
        output = invoke(workspace, "python", "repair", PID, *flags, ok=False)
        assert "仍有未通过" in output and "完全合规" not in output
        result = json.loads(invoke(workspace, "python", "check", PID, "--json", ok=False))
        assert len(result) == 1 and result[0]["all_ok"] is False
    assert (project / "pyproject.toml").read_bytes() == before


def test_release_gate_requires_registered_projects_and_ledgers(workspace):
    assert "拒绝发布" in invoke(workspace, "git-hook", "release-gate", ok=False)
    project = register(workspace)
    registry = workspace / REGISTRY
    roster = registry.read_bytes()
    registry.write_text('{"projects":[]}', encoding="utf-8")
    assert "未登记" in invoke(workspace, "git-hook", "release-gate", ok=False)
    registry.write_bytes(roster)
    assert "缺少版本变更台账" in invoke(workspace, "git-hook", "release-gate", ok=False)
    ledger = project / "04_监控/01_变更管理/02_变更记录/01_版本变更台账.md"
    ledger.parent.mkdir(parents=True)
    ledger.write_text("# Synthetic ledger\n", encoding="utf-8")
    assert "校验通过" in invoke(workspace, "git-hook", "release-gate")


def test_naming_violation_in_bulk_and_single_file_gate(workspace):
    folder = workspace / "Demo/00_项目管理"
    folder.mkdir(parents=True)
    file = folder / "接口_V2.0.md"
    file.write_text("Synthetic naming test", encoding="utf-8")
    for flag in ([], ["--file", str(file)]):
        receipt = json.loads(invoke(workspace, "constraint", "check", "--json", "--gate", *flag, ok=False))
        assert any(v["rule_type"] == "regex_blacklist" and Path(v["file_path"]).name == file.name for v in receipt["violations"])


def test_guard_requires_target_and_reports_only_executed_steps(workspace):
    register(workspace, "SW-2026-008")
    output = invoke(workspace, "workflow", "run", "file-modify", ok=False)
    assert "失败" in output
    history = json.loads(invoke(workspace, "workflow", "history", "--json"))
    assert history[-1]["steps_completed"] == 0 and "目标文件" in str(history[-1]["step_logs"])
    target = workspace / "synthetic.txt"
    target.write_text("Synthetic note", encoding="utf-8")
    invoke(workspace, "workflow", "run", "file-modify", "--file", target)
    history = json.loads(invoke(workspace, "workflow", "history", "--json"))
    assert any(r["steps_completed"] == 2 and r["status"] == "success" for r in history)


def test_pre_release_doctor_returns_the_blocking_verdict(workspace):
    (workspace / "stray.py").write_text("# synthetic release preflight evidence", encoding="utf-8")
    result = invoke(workspace, "doctor", "--workspace", workspace, "--pre-release", ok=False)
    assert "没通过" in result or "发布" in result


def test_legacy_readable_decision_with_no_checklist_and_missing_proof_are_distinct(workspace):
    from auto_pm.application.core.pm_facade_service import PmFacadeService
    from auto_pm.contracts.decision_package import DecisionPackageDTO
    from auto_pm.infrastructure.continuity_store import ContinuityStore

    for args in (["init", "--quiet"], ["-c", "user.email=fixture@example.invalid", "-c", "user.name=Synthetic",
                                         "commit", "--allow-empty", "--quiet", "-m", "Synthetic legacy data"]):
        subprocess.run(["git", *args], cwd=workspace, check=True, capture_output=True)
    store = ContinuityStore(workspace)
    store.initialize("2026-01-01T00:00:00+00:00", "test")
    service = PmFacadeService(workspace, store=store)
    old = DecisionPackageDTO(
        decision_id="DEC-20260101-ABCD1234", project_id=PID, change_id="CHG-SW-2099-001",
        approved_scope="MODULE", approved_files=["index.md"], approver="Synthetic Reviewer",
        approved_at="2026-01-01T00:00:00+00:00",
    )
    mission = SimpleNamespace(subject_project_id=PID, authority=SimpleNamespace(change_id=old.change_id, decision_id=old.decision_id))
    decision = workspace / ".auto-pm" / "decisions" / f"{old.decision_id}.json"
    decision.parent.mkdir(exist_ok=True)
    decision.write_text(json.dumps(old.to_dict()), encoding="utf-8")
    note, refused = service._run_approved_acceptance_checks(mission, None)
    assert "旧批准" in note and not refused
    mission.authority.scope_paths = ("index.md",)
    mission.authority.routing = SimpleNamespace(allowed_providers=())
    assert service.handoff_evidence(mission, None) == (None, "")
    mission.authority.scope_paths = ("other.py",)
    assert "原审批" in service.handoff_evidence(mission, None)[1]
    decision.write_text(json.dumps(old.to_dict() | {"decision_conclusion": "rejected"}), encoding="utf-8")
    note, refused = service._run_approved_acceptance_checks(mission, None)
    assert "批准结论" in note and refused
    decision.unlink()
    note, refused = service._run_approved_acceptance_checks(mission, None)
    assert "批准凭据无法核验" in note and refused


def test_offline_plc_baseline_distinguishes_existing_and_new_violations(workspace):
    from auto_pm.domain.plc.baseline_compare import diff_failures, scl_failure_keys

    unit = workspace / "Synthetic.udt"
    unit.write_text("TYPE Synthetic\nSTRUCT\nValues : ARRAY[0..2] OF INT;\nEND_STRUCT;\nEND_TYPE\n", encoding="utf-8")
    before = scl_failure_keys(str(workspace))
    assert sum(before.values()) == 1
    other = workspace / "Second.udt"
    other.write_bytes(unit.read_bytes().replace(b"Values", b"Samples"))
    introduced = diff_failures(scl_failure_keys(str(workspace)), before)
    assert len(introduced.known) == len(introduced.new) == 1 and not introduced.passed
    other.unlink()
    unit.write_bytes(unit.read_bytes().replace(b"[0..2]", b"[1..2]"))
    fixed = diff_failures(scl_failure_keys(str(workspace)), before)
    assert fixed.passed and len(fixed.fixed) == 1


def test_offline_autoshop_encoding_and_field_values(workspace):
    table = workspace / "Synthetic.asc"
    table.write_bytes("变量名,数据类型,地址,注释,作用域\nBenchReady,BOOL,M10,试验位,全局\n".encode("gb18030"))
    receipt = json.loads(invoke(workspace, "vartable", "parse", table, "--output-format", "json"))
    assert receipt["success"] and receipt["entry_count"] == 1
    record = receipt["var_table"]["entries"][0]
    assert record["tag"] == "BenchReady" and record["address"] == "M10" and record["comment"] == "试验位"


def test_same_second_recheck_retains_both_run_receipts(workspace, monkeypatch):
    from datetime import UTC, datetime

    from auto_pm.application.core import acceptance_runner as runner

    class FixedInstant(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 1, 1, 12, tzinfo=UTC)

    monkeypatch.setattr(runner, "datetime", FixedInstant)
    report = []
    for exit_code in (1, 0):
        row = runner.CheckRun("git status", ("git", "status"), False, 0, exit_code, exit_code == 0,
                              0.01, "synthetic receipt", "abc", 3)
        report.append(runner.write_report(workspace, "RUN-SYNTHETIC-A", [row]))
    assert report[0] != report[1]
    assert [json.loads(path.read_text(encoding="utf-8"))["all_passed"] for path in report] == [False, True]
