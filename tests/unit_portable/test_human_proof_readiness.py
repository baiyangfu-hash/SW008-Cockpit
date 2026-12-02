from pathlib import Path

from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key


def test_readiness_distinguishes_legacy_pin_and_untrusted_state(tmp_path: Path, monkeypatch) -> None:
    service = ApprovalProofService(tmp_path)
    key = make_key("Synthetic Reviewer", "synthetic-only-secret")
    monkeypatch.setattr(service, "committed_state", lambda: (None, ""))
    assert service.cockpit_readiness().status == "LEGACY_CONFIRMATION"

    monkeypatch.setattr(service, "committed_state", lambda: ([key], ""))
    state = service.cockpit_readiness()
    assert state.status == "PIN_REQUIRED"
    assert "本人" in state.reason
    assert key.verifier not in state.model_dump_json()

    monkeypatch.setattr(service, "committed_state", lambda: (None, "sensitive diagnostic"))
    state = service.cockpit_readiness()
    assert state.status == "BLOCKED"
    assert "sensitive diagnostic" not in state.model_dump_json()
