"""Exercise the installed approval service with an ephemeral synthetic project and a real Git verifier."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import auto_pm
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.continuity_execution_service import ContinuityExecutionService
from auto_pm.application.core.evidence_collection_service import EvidenceCollectionService
from auto_pm.application.core.lease_handover_service import LeaseHandoverService
from auto_pm.application.core.local_execution_orchestrator import LocalExecutionOrchestrator
from auto_pm.application.core.mission_switch_service import MissionSwitchService
from auto_pm.application.core.pm_cockpit_service import PmCockpitService
from auto_pm.application.core.pm_facade_service import PmFacadeError, PmFacadeService
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.local_executor import LocalCodexExecutor
from auto_pm.infrastructure.personal_workspace import register_personal_workspace

PID = "SW-2099-901"
REQUEST = "REQ-SYNTHETIC-ONLY-901"
PROJECT = PID + "_Rehearsal"


def run(base: Path, scenario: str = "approve") -> None:
    assert Path(auto_pm.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    assert not any((p / ".git").exists() for p in (base, *base.parents))
    with tempfile.TemporaryDirectory(prefix="sw008-scope-rehearsal-", dir=base) as temp:
        root = Path(temp).resolve()

        personal = scenario == "personal-resume"
        if personal:
            # The synthetic profile is outside the engineering checkout for this test only.
            profile = base / "personal-resume-profile"
            profile.mkdir(exist_ok=True)
            for key in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "LOCALAPPDATA", "APPDATA", "HOME", "USERPROFILE"):
                os.environ[key] = str(profile)

        def git(*args):
            return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)

        def put(path: str, data):
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")

        git("init", "--quiet")
        git("config", "user.name", "Synthetic Reviewer")
        git("config", "user.email", "synthetic@example.invalid")
        put(".gitignore", ".auto-pm/\n")
        put(f"{PROJECT}/.copier-answers.yml", {
            "project_id": PID, "project_name": "Synthetic Rehearsal", "stack": "python", "business_line": "SW",
        })
        put(f"{PROJECT}/sample.py", "RESULT = 42\n")
        put(f"{PROJECT}/test_sample.py", "from sample import RESULT\n\n\ndef test_sample() -> None:\n    assert RESULT == 42\n")
        put(f"{PROJECT}/pyproject.toml", '[project]\nname = "synthetic-rehearsal"\nversion = "0.0.1"\n')
        put("SYS-2026-001_WorkspaceGovernance/workspace_registry.json",
            {"schema_version": "workspace-registry.v1", "projects": [{"project_id": PID, "project_root": PROJECT, "development_root": PROJECT}]})
        specs = "00_Obsidian_Base全局规范文件仓库/"
        put(specs + "test.md", "# Synthetic Python standard\n")
        put(specs + "spec_registry.json", {"specs": {"TEST-001": {
            "domain": "python", "lifecycle": "stable", "version": "1.0.0", "canonical_path": specs + "test.md",
        }}})
        pin = secrets.token_urlsafe(24)
        proof = ApprovalProofService(root)
        proof.write_working_keys([make_key("Synthetic Reviewer", pin)])
        git("add", ".")
        git("commit", "--quiet", "-m", "Synthetic test fixture only")
        assert proof.cockpit_readiness().status == "PIN_REQUIRED"
        state = register_personal_workspace(root) if personal else root / ".auto-pm"

        cmd = [sys.executable, "-I", "-m", "auto_pm.ui.cli", "-w", str(root), "pm"]
        def invoke(*args):
            r = subprocess.run([*cmd, *args], cwd=root, capture_output=True, text=True, encoding="utf-8")
            assert r.returncode == 0, r.stdout + r.stderr
            return r.stdout

        scope = f"{PROJECT}/sample.py"
        test_path = f"{PROJECT}/test_sample.py"
        objective = "Synthetic count-change test"
        criterion = "the sample is well-formed"
        request_id = REQUEST
        if personal:
            gui = subprocess.run(
                [sys.executable, "-I", str(Path(__file__).with_name("installed_workflow_qt_probe.py").resolve()),
                 str(root), PID, objective, criterion],
                cwd=root, capture_output=True, text=True, encoding="utf-8", timeout=90,
                env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "QML_DISABLE_DISK_CACHE": "1"},
            )
            assert gui.returncode == 0, gui.stdout + gui.stderr
            assert "GUI_DRAFT_SAVED" in gui.stdout.splitlines()
            discovery = json.loads(invoke("orient", PID, "--json"))
            draft, = discovery["planning_workflow"]
            assert draft["project_id"] == PID and draft["objective"] == objective
            assert draft["revision"] == 0 and draft["next_action"] == "PREPARE_SCOPE"
            request_id = draft["request_id"]
            assert re.fullmatch(r"REQ-COCKPIT-[A-F0-9]{32}", request_id)
        common = ["plan", "--project-id", PID, "--request-id", request_id, "--objective", objective,
                  "--acceptance", criterion, "--kind", "iteration", "--scope", scope,
                  "--scope", test_path, "--declared-dirty", scope, "--declared-dirty", test_path, "--risk", "synthetic process uncertainty", "--non-goal", "no devices",
                  "--adapter", "codex", "--approved-model", "synthetic-fixture", "--original-request", objective,
                  "--safety-circuit", "否", "--check", "git -C {worktree} diff --check => 0",
                  "--rollback", "discard only the synthetic worktree"]
        invoke(*common)
        result = json.loads(invoke("orient", PID, "--json"))
        assert result["human_proof"]["status"] == "PIN_REQUIRED"
        version = result["planning_workflow"][0]
        assert version["request_id"] == request_id
        cockpit = PmCockpitService(root, approver="Synthetic Reviewer")
        pending, = cockpit.snapshot().pending_cards
        assert pending.plan_hash == version["plan_hash"] and pending.can_approve and pending.approval_pin_required

        def gui_proof(action: str, mission_id: str = ""):
            probe = Path(__file__).with_name("installed_workflow_qt_probe.py")
            spec = importlib.util.spec_from_file_location("qt_local_proof_harness", probe)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
            os.environ["QML_DISABLE_DISK_CACHE"] = "1"
            os.environ["AUTO_PM_COCKPIT_APPROVER"] = ""
            mod.exercise(root, pin, PID, action, mission_id)

        if scenario == "gui-scope":
            # Do not permit the GUI worker to access a real provider on this synthetic test.
            harness_bin = root / ".auto-pm" / "harness-bin"
            git_executable = shutil.which("git")
            assert git_executable is not None
            if os.name == "nt":
                put(".auto-pm/harness-bin/codex.cmd", "@echo off\nexit /b 3\n")
            else:
                put(".auto-pm/harness-bin/codex", "#!/bin/sh\nexit 3\n")
                (harness_bin / "codex").chmod(0o700)
            os.environ["PATH"] = os.pathsep.join((str(harness_bin), str(Path(git_executable).parent)))
            gui_proof("scope")
            assert not ContinuityStore(root).list_pending_planning_scope_cards(PID)
            print(json.dumps({"result": "PASS", "installed_gui": "scope PIN masked, cancel and submit verified"}))
            return

        store = ContinuityStore(root)
        original_ledger = hashlib.sha256(store.db_path.read_bytes()).hexdigest()
        facade = PmFacadeService(root)
        def approve(test_pin):
            return facade.approve_pending_planning_scope_card(
                request_id, expected_plan_hash=version["plan_hash"], approver="Synthetic Reviewer",
                approval_evidence_ref="", approval_pin=test_pin,
            )
        try:
            approve("")
        except PmFacadeError as err:
            assert "口令" in str(err)
        else:
            raise AssertionError("Empty verifier input did not refuse")
        assert hashlib.sha256(store.db_path.read_bytes()).hexdigest() == original_ledger
        approved = approve(pin)
        assert approved.plan_hash == version["plan_hash"]
        assert not store.list_pending_planning_scope_cards(PID)
        card = facade.recover_planning_scope_card(approved.mission_id)
        assert card.request_id == request_id
        work = facade.create_planning_work(card)
        assert work.work_id == approved.work_id
        assert facade.create_planning_work(card).work_id == approved.work_id
        assert not store.list_runs(work.work_id, include_terminal=True)
        assert not PmCockpitService(root).snapshot().pending_cards
        summary = {"result": "PASS", "approval_gate": "installed service, committed synthetic verifier",
                   "missing_proof_refused": True, "work_replay_same_id": True, "no_run_launched": True,
                   "request_id": request_id, "mission_id": approved.mission_id, "work_id": approved.work_id}
        if scenario == "approve":
            print(json.dumps(summary))
            return

        # Same canonical sequence as run_approved_planning, but stop before verification.
        facade.plan(approved.mission_id)
        facade.approve(approved.mission_id, approved.work_id)
        facade.execute(approved.mission_id)
        assert store.get_work(approved.work_id).state.value == "IN_PROGRESS"
        put(str(state / "synthetic_worker.py"), "\n".join((
            "import json, pathlib, sys",
            f"counter = pathlib.Path({str(state / 'synthetic-launch-count')!r})",
            "counter.write_text(str(int(counter.read_text()) + 1) if counter.exists() else '1')",
            "print(json.dumps({'type': 'thread.started', 'thread_id': 'synthetic-local-worker'}), flush=True)",
            f"pathlib.Path({scope!r}).write_text('RESULT = 43\\n', encoding='utf-8')",
            f"p = pathlib.Path({test_path!r}); p.write_text(p.read_text().replace('42', '43'), encoding='utf-8')",
        )))
        worker_script = state / "synthetic_worker.py"
        clean_executor = LocalCodexExecutor(command_prefix=(sys.executable, "-I", str(worker_script)))
        lease_token = secrets.token_urlsafe(40)
        options = dict(expected_plan_hash=card.plan_hash, lease_token=lease_token,
                       lease_token_environment="AUTO_PM_EXECUTION_LEASE_TOKEN")
        if scenario == "claim-only":
            class SimulatedInterruptionError(RuntimeError):
                pass
            class StopBeforeSpawn(LocalCodexExecutor):
                def start(self, request):
                    raise SimulatedInterruptionError
            cutoff = StopBeforeSpawn(command_prefix=(sys.executable, "-I", str(worker_script)))
            interrupted = PmFacadeService(root, local_orchestrator=LocalExecutionOrchestrator(root, executor=cutoff))
            try:
                interrupted.execute_planning_foreground(card, **options)
            except SimulatedInterruptionError:
                pass
            else:
                raise AssertionError("The server did not reach the claim-before-spawn boundary")
        resumed = PmFacadeService(root, local_orchestrator=LocalExecutionOrchestrator(root, executor=clean_executor))
        if scenario == "claim-only":
            try:
                resumed.execute_planning_foreground(card, **options)
            except PmFacadeError as e:
                assert "原隔离 execution_root" in str(e), str(e)
                summary["retry_refusal"] = str(e)
            else:
                raise AssertionError("Ambiguous replay did not fail closed")
            (unconfirmed_run,) = store.list_runs(work.work_id, include_terminal=True)
            claim = next(a for a in store.list_run_activities(unconfirmed_run.run_id)
                         if a.event_type == "EXECUTION_START_CLAIMED")
            summary.update(run_id=unconfirmed_run.run_id, operation_id=claim.operation_id)
        else:
            receipt = resumed.execute_planning_foreground(card, **options)
            summary.update(run_id=receipt.run_id, operation_id=receipt.operation_id)
        launch_count = state / "synthetic-launch-count"
        progress = json.loads(invoke("resume", PID, "--json"))
        assert progress["work"]["work_id"] == approved.work_id
        assert progress["run"]["run_id"] == summary["run_id"]
        if scenario == "claim-only":
            assert not launch_count.exists()
            assert progress["next_legal_action"] == "REVIEW_UNCONFIRMED_START"
            assert progress["start_claim_review"]["operation_id"] == summary["operation_id"]
            assert "未确认" in cockpit.evidence(PID).resume.reason
            print(json.dumps(summary | {"replay": "refused before launch, no spawned process", "recovery_pass": False}))
            return

        assert receipt.status == "VERIFYING", receipt
        assert launch_count.read_text() == "1"
        # Re-open the installer-facing service after the actual process/dispatch ended.
        fresh = PmFacadeService(root, local_orchestrator=LocalExecutionOrchestrator(root, executor=clean_executor))
        if personal:
            run = store.get_run(receipt.run_id)
            assert Path(run.worktree_path).is_relative_to(state)
            assert store.db_path.is_relative_to(state)
            owner = store.get_lease(receipt.run_id).owner_id
            # Model an interruption after the quality checkpoint was persisted, before the
            # Mission transitioned. This is genuine pre-park evidence for the same Run.
            before_park = ContinuityExecutionService(root, store=store).append_verified_checkpoint(
                checkpoint_id=f"CP-{run.run_id}-VERIFY", run_id=run.run_id, owner_id=owner,
                lease_token=lease_token, project_root=Path(run.worktree_path),
                profile=EvidenceCollectionService(root).checkpoint_profile_for_run(run),
            )
            pause = MissionSwitchService(root).park(
                mission_id=approved.mission_id, reason="synthetic offline interruption",
                summary="one local edit is ready for verification", approval_pin=pin, lease_token=lease_token,
            )
            assert pause.mission.state.value == "PARKED"
            assert pause.park.run_id == receipt.run_id
            restored = MissionSwitchService(root).unpark(
                mission_id=approved.mission_id, as_owner=owner, approval_pin=pin, approval_evidence_ref="",
            )
            assert restored.park.run_id == receipt.run_id and restored.park.checkpoint_id == pause.checkpoint_id
            assert restored.checkpoint_summary == "one local edit is ready for verification"
            assert store.get_run(receipt.run_id).state.value == "VERIFYING"
            assert store.latest_checkpoint(receipt.run_id).checkpoint_id == pause.checkpoint_id
            lease_token = LeaseHandoverService(root).token_for(receipt.run_id, owner)
            progress = json.loads(invoke("resume", PID, "--json"))
            assert progress["run"]["run_id"] == receipt.run_id
            assert progress["mission"]["mission_id"] == approved.mission_id
            assert len(store.list_runs(work.work_id, include_terminal=True)) == 1
            summary["parked_and_resumed_same_run"] = True
        assert progress["next_legal_action"] == "VERIFY_RUN"
        assert launch_count.read_text() == "1"
        out, reason = fresh.verify_for_acceptance_with_reason(approved.mission_id, lease_token=lease_token)
        assert out.verified, reason
        assert out.run_id == receipt.run_id and launch_count.read_text() == "1"
        assert "1/1" in reason
        latest = store.latest_checkpoint(receipt.run_id)
        assert latest is not None and latest.checkpoint_id == out.checkpoint_id
        if personal:
            assert latest.sequence > before_park.sequence
            assert latest.checkpoint_id not in {pause.checkpoint_id, before_park.checkpoint_id}
            assert len(latest.evidence) == 1
        try:
            fresh.accept(approved.mission_id, approval_pin="")
        except PmFacadeError as err:
            assert "口令" in str(err)
        else:
            raise AssertionError("Empty final-acceptance proof did not refuse")
        if scenario in {"gui-accept", "personal-resume"}:
            gui_proof("accept", approved.mission_id)
        else:
            fresh.accept(approved.mission_id, approval_pin=pin)
        final_state = store.get_mission(approved.mission_id).state.value
        assert final_state == ("CLOSED" if scenario in {"gui-accept", "personal-resume"} else "ACCEPTED")
        if personal:
            assert not (root / ".auto-pm" / "continuity.db").exists()
            assert request_id.encode() not in git("diff", "HEAD").stdout
            summary["scope_origin"] = "installed QML form Save button, same request discovered by installed pm orient"
        print(json.dumps(summary | {"final_mission_state": final_state} | {"no_run_launched": False, "native_worker_launches": 1,
                                    "verified_real_check": True, "verified_final_proof": True,
                                    "checkpoint_id": out.checkpoint_id}))


if __name__ == "__main__":
    run(Path(sys.argv[1]).resolve(strict=True), sys.argv[2] if len(sys.argv) > 2 else "approve")
