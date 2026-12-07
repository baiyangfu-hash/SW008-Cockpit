"""Private closure evidence must never be projected into a matching shared CHG."""
import json
import shutil
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from auto_pm.application.core.pm_closure_service import (
    ClosurePreparation,
    LedgerProjectionState,
    PmClosureService,
)
from auto_pm.domain.change.change_service import ChangeService
from auto_pm.domain.change.path_resolver import find_ledger_file
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.personal_planning import personal_project_cabinet
from auto_pm.infrastructure.personal_workspace import register_personal_workspace


def test_closure_projects_one_private_cabinet_and_preserves_shared_namesake(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "account"
    for name in ("LOCALAPPDATA", "XDG_DATA_HOME"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("HOME", str(home))
    root = tmp_path / "engineering"
    project_id = "SW-2099-901"
    shared = root / project_id
    shared.mkdir(parents=True)
    private = personal_project_cabinet(register_personal_workspace(root), project_id)

    source = tmp_path / "seed"
    (source / project_id).mkdir(parents=True)
    change = ChangeService(str(source)).create_change_request(
        project_id, "SCPT", "OPT", ["MODULE"], "Synthetic", "Synthetic baseline", "Synthetic necessity"
    ).change_number
    shutil.copytree(source / project_id, private)
    shutil.copytree(source / project_id, shared, dirs_exist_ok=True)
    private_chg, = private.rglob(f"{change}.md")
    shared_chg, = shared.rglob(f"{change}.md")
    private_ledger = Path(find_ledger_file(str(private)))
    shared_ledger = Path(find_ledger_file(str(shared)))
    original_shared = (shared_chg.read_bytes(), shared_ledger.read_bytes())
    # A missing private ledger row must actually be rebuilt before the caller can close.
    private_ledger.unlink()

    closure_id = "CLOSURE-" + "A" * 24
    step_id = "CSTEP-" + "B" * 24
    stamp = datetime.now(UTC)
    payload = {"schema_version": "closure-outbox.v1", "closure_id": closure_id, "step_id": step_id,
               "mission_id": "MS-SYNTHETIC", "change_id": change, "checkpoint_id": "CP-SYNTHETIC",
               "operation": "CHANGE_SUBSTANCE"}
    digest = sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    preparation = ClosurePreparation.model_validate({
        "closure": {"closure_id": closure_id, "mission_id": payload["mission_id"], "work_id": "W-SYNTHETIC",
                    "run_id": "RUN-SYNTHETIC", "checkpoint_id": payload["checkpoint_id"], "change_id": change,
                    "decision_id": "DEC-SYNTHETIC", "state": "PREPARED", "request_hash": "a" * 64, "version": 1,
                    "created_at": stamp, "updated_at": stamp},
        "step": {"step_id": step_id, "closure_id": closure_id, "sequence": 1, "step_kind": "CHANGE_SUBSTANCE",
                 "state": "PENDING", "attempt_count": 0, "created_at": stamp, "updated_at": stamp},
        "outbox": {"outbox_id": "OUTBOX-" + "C" * 24, "closure_id": closure_id, "step_id": step_id,
                   "artifact_kind": "CHANGE_SUBSTANCE", "target_path": f"change://{change}", "payload": payload,
                   "payload_hash": digest, "created_at": stamp},
    })
    journal = Mock(spec=ContinuityStore)
    journal.get_mission.return_value = SimpleNamespace(objective="private task phrase", acceptance_criteria=["works"])
    journal.get_work.return_value = SimpleNamespace(subject_project_id=project_id, scope_paths=["sample.py"])
    journal.get_run.return_value = SimpleNamespace(git_head="f" * 40)
    svc = PmClosureService(root, store=journal)
    monkeypatch.setattr(svc, "get", lambda _closure: preparation)

    receipt = svc.project_prepared_ledger(closure_id)
    assert receipt.state == LedgerProjectionState.PROJECTED, receipt.pending_reason
    assert "private task phrase" in private_chg.read_text(encoding="utf-8")
    assert change in private_ledger.read_text(encoding="utf-8")
    assert svc.project_prepared_ledger(closure_id).state == LedgerProjectionState.PROJECTED
    assert private_chg.read_text(encoding="utf-8").count("<!-- PM-CLOSURE-EVIDENCE:") == 1

    private_chg.unlink()
    assert svc.project_prepared_ledger(closure_id).state == LedgerProjectionState.PENDING_SYNC
    assert (shared_chg.read_bytes(), shared_ledger.read_bytes()) == original_shared
