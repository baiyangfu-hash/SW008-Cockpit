import json

from auto_pm.application.core.report_service import ReportService
from auto_pm.application.delivery_facade import DeliveryFacade
from auto_pm.domain.spec.core.vault import bind_spec_vault
from auto_pm.ui.qml.bridges.delivery_bridge import DeliveryBridge


def test_coverage_reads_the_selected_vault_and_explains_unavailable_registry(tmp_path, monkeypatch):
    for variable in ("APPDATA", "XDG_CONFIG_HOME", "HOME"):
        monkeypatch.setenv(variable, str(tmp_path / "user"))
    project = tmp_path / "工程"
    project.mkdir()
    vault = tmp_path / "合成规范"
    vault.mkdir()
    registry = vault / "spec_registry.json"
    registry.write_text(json.dumps({"specs": {
        "TEST-001": {"canonical_path": "present.md", "domain": "python"},
        "TEST-002": {"canonical_path": "missing.md", "domain": "python"},
    }}), encoding="utf-8")
    (vault / "present.md").write_text("Synthetic specification", encoding="utf-8")
    # A same-named project file cannot satisfy a missing shared specification.
    (project / "missing.md").write_text("Project notes", encoding="utf-8")
    bridge = DeliveryBridge(DeliveryFacade(report_service=ReportService(None, None, str(project))))
    assert bridge.getSpecReport()["success"] is False
    bind_spec_vault(vault)
    report = bridge.getSpecReport()
    assert (report["found"], report["missing_codes"]) == (1, ["TEST-002"])
    registry.unlink()
    unavailable = bridge.getSpecReport()
    assert unavailable["success"] is False and unavailable["message"]
