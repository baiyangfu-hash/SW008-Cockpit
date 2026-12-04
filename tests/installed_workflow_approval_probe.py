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
import time
from contextlib import ExitStack, contextmanager, nullcontext
from pathlib import Path
from unittest.mock import patch

import auto_pm
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.continuity_execution_service import ContinuityExecutionService
from auto_pm.application.core.evidence_collection_service import EvidenceCollectionService
from auto_pm.application.core.lease_handover_service import LeaseHandoverService
from auto_pm.application.core.local_execution_orchestrator import LocalExecutionOrchestrator
from auto_pm.application.core.mission_switch_service import MissionSwitchService
from auto_pm.application.core.microtask_projection_service import MicrotaskProjectionService
from auto_pm.application.core.pm_cockpit_service import PmCockpitService
from auto_pm.application.core.pm_facade_service import PmFacadeError, PmFacadeService
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.local_executor import LocalCodexExecutor, LocalExecutionResult
from auto_pm.infrastructure.personal_workspace import register_personal_workspace

PID = "SW-2099-901"
REQUEST = "REQ-SYNTHETIC-ONLY-901"
PROJECT = PID + "_Rehearsal"


@contextmanager
def resumed_studio(root: Path, pin: str, base: Path):
    """After the draft window closes, reopen the installed cockpit using its real owner control."""
    with tempfile.TemporaryDirectory(prefix="studio-sync-", dir=base) as temp:
        sync = Path(temp)
        probe = Path(__file__).with_name("installed_workflow_qt_probe.py").resolve()
        log_path = sync / "studio.log"
        with log_path.open("w", encoding="utf-8") as log, subprocess.Popen(
            [sys.executable, "-I", "-X", "utf8", str(probe), "--resume-studio", str(root), PID, str(sync)],
            cwd=root, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
            env={**os.environ, "QT_QPA_PLATFORM": "offscreen", "QML_DISABLE_DISK_CACHE": "1"},
        ) as child:
            try:
                assert child.stdin is not None
                child.stdin.write(pin + "\n")
                child.stdin.close()
                until = time.monotonic() + 60
                while not (sync / "active").exists():
                    if child.poll() is not None or time.monotonic() >= until:
                        raise AssertionError(f"Studio did not resume: {log_path.read_text(encoding='utf-8')}")
                    time.sleep(0.1)
                yield
            finally:
                (sync / "stop").touch()
                try:
                    code = child.wait(timeout=25)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=10)
                    raise
                assert code == 0, log_path.read_text(encoding="utf-8")


def run(base: Path, scenario: str = "approve", evidence_dir: Path | None = None, *, on_parked=None) -> None:
    assert Path(auto_pm.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
    assert not any((p / ".git").exists() for p in (base, *base.parents))
    luna = scenario == "luna-live"
    quality = scenario == "quality-cases"

    def stage(name: str) -> None:
        if luna:
            assert evidence_dir is not None
            evidence_dir.mkdir(parents=True, exist_ok=True)
            with (evidence_dir / "luna-progress.txt").open("a", encoding="utf-8") as stream:
                print(name, file=stream)
            print(f"Luna qualification: {name}", file=sys.stderr, flush=True)

    before_files = {
        "sample.py": "RESULT = 42\n",
        "test_sample.py": "from sample import RESULT\n\n\ndef test_sample() -> None:\n    assert RESULT == 42\n",
    }
    if on_parked is not None:
        # The portable kit supports document quality checks with its bundled runtime.
        before_files = {"display.md": "RESULT = 42\n", "criteria.md": "The display should show 42.\n"}
    sample_name, test_name = before_files
    target = 43 + secrets.randbelow(56) if luna else 43
    # In the upgrade trial the neutral parent owns the fixture lifetime, across interpreter exits.
    temporary = (nullcontext(tempfile.mkdtemp(prefix="scope-", dir=base)) if on_parked is not None
                 else tempfile.TemporaryDirectory(prefix="sw008-scope-rehearsal-", dir=base))
    with temporary as temp, ExitStack() as windows:
        root = Path(temp).resolve()

        personal = scenario == "personal-resume" or luna
        if personal:
            # The synthetic profile is outside the engineering checkout for this test only.
            profile = base / ("u" if on_parked else scenario + "-profile")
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
        if luna:
            project_cmd = [sys.executable, "-I", "-X", "utf8", "-m", "auto_pm", "-w", str(root), "project"]
            for args in (
                ["create", "--id", PID, "--stack", "python", "--name", "Rehearsal", "--dest-dir", str(root)],
                ["show", PID, "--json"],
            ):
                result = subprocess.run([*project_cmd, *args], cwd=root, capture_output=True, text=True, encoding="utf-8")
                assert result.returncode == 0, result.stdout + result.stderr
            project = json.loads(result.stdout)
            assert project["project_id"] == PID and project["name"] == "Rehearsal" and project["stack"] == "python"
            assert Path(project["path"]).resolve() == root / PROJECT
            assert all((root / PROJECT / name).is_file() for name in (".copier-answers.yml", "main.py", "pyproject.toml"))
            stage("installed project created and opened")
        else:
            put(f"{PROJECT}/.copier-answers.yml", {
                "project_id": PID, "project_name": "Synthetic Rehearsal", "stack": "python", "business_line": "SW",
            })
            put(f"{PROJECT}/pyproject.toml", '[project]\nname = "synthetic-rehearsal"\nversion = "0.0.1"\n')
        table = f"{PROJECT}/io_points.csv"
        if quality:
            put(table, "station,signal_type,address,tag,signal_name,device,comment\nA,DI,I0.0,Flag,Input,Bench,Initial\n")
        if on_parked is not None:
            # Git must interpret the historical fixture's baseline and every candidate the same
            # way, including when the product discards the caller's system/global Git overrides.
            put(f"{PROJECT}/.gitattributes", "display.md text eol=lf\ncriteria.md text eol=lf\n")
        for filename, original in before_files.items():
            put(f"{PROJECT}/{filename}", original)
        if luna:
            # This is committed outside the authorized files. It must fail on the initial
            # project and pass on the candidate that the cockpit actually verifies.
            put("verify_result.py", "from pathlib import Path\nimport runpy\n"
                f"project = Path(__file__).parent / {PROJECT!r}\n"
                "value = runpy.run_path(str(project / 'sample.py'))['RESULT']\n"
                "assertions = (project / 'test_sample.py').read_text(encoding='utf-8').splitlines()\n"
                f"matched = value == {target} and '    assert RESULT == {target}' in assertions\n"
                "print(f'RESULT={value}')\nraise SystemExit(0 if matched else 1)\n")
            baseline = subprocess.run([sys.executable, "-I", "-B", "verify_result.py"], cwd=root,
                                      capture_output=True, text=True)
            assert baseline.returncode == 1 and baseline.stdout.strip() == "RESULT=42"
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
        stage("synthetic reviewer and local state ready")

        cmd = [sys.executable, "-I", "-m", "auto_pm.ui.cli", "-w", str(root), "pm"]
        def invoke(*args):
            r = subprocess.run([*cmd, *args], cwd=root, capture_output=True, text=True, encoding="utf-8")
            assert r.returncode == 0, r.stdout + r.stderr
            return r.stdout

        scope = f"{PROJECT}/{sample_name}"
        test_path = f"{PROJECT}/{test_name}"
        objective = f"Change the synthetic sample result from 42 to {target} and update its assertion. Preserve all other text." if luna else "Synthetic count-change test"
        criterion = f"The sample returns {target} and its assertion verifies {target}." if luna else "the sample is well-formed"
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
            windows.enter_context(resumed_studio(root, pin, base))
            if luna:
                gui_argv, = [json.loads(line.removeprefix("GUI_ORIENT_ARGV=")) for line in gui.stdout.splitlines()
                             if line.startswith("GUI_ORIENT_ARGV=")]
                assert "orient" in gui_argv and "--json" in gui_argv
                handoff = subprocess.run(gui_argv, cwd=root, text=True, encoding="utf-8", capture_output=True, check=True)
                discovery = json.loads(handoff.stdout)
            else:
                discovery = json.loads(invoke("orient", PID, "--json"))
            draft, = discovery["planning_workflow"]
            assert draft["project_id"] == PID and draft["objective"] == objective
            assert draft["revision"] == 0 and draft["next_action"] == "PREPARE_SCOPE"
            request_id = draft["request_id"]
            assert re.fullmatch(r"REQ-COCKPIT-[A-F0-9]{32}", request_id)
            stage("GUI draft saved and discovered by the installed Agent command")
        if luna:
            handoff = discovery["agent_handoffs"][request_id]
            assert handoff["next_action"] == "PREPARE_SCOPE" and handoff["acceptance_criteria"] == [criterion]
            values = {
                "--scope": [scope, test_path], "--declared-dirty": [scope, test_path],
                "--risk": ["synthetic process uncertainty"], "--non-goal": ["no devices"],
                "--adapter": ["codex"], "--approved-model": ["gpt-6-luna"],
                "--safety-circuit": ["否"], "--rollback": ["discard only the synthetic worktree"],
                "--check": ["python -I -B {worktree}/verify_result.py => 0"],
            }
            plan_argv = list(handoff["argv_prefix"])
            assert "plan" in plan_argv and request_id in plan_argv and objective in plan_argv
            assert {item["flag"] for item in handoff["required_inputs"]} == set(values)
            for item in handoff["required_inputs"]:
                flag = item["flag"]
                assert item["repeatable"] or len(values[flag]) == 1
                for value in values[flag]:
                    assert not item["choices"] or value in item["choices"]
                    plan_argv.extend([flag, value])
            prepared = subprocess.run(plan_argv, cwd=root, text=True, encoding="utf-8", capture_output=True)
            assert prepared.returncode == 0, prepared.stdout + prepared.stderr
            stage("scope card submitted through the suggested command")
        else:
            common = ["plan", "--project-id", PID, "--request-id", request_id, "--objective", objective,
                      "--acceptance", criterion, "--kind", "iteration", "--scope", scope,
                      "--scope", test_path, "--declared-dirty", scope, "--declared-dirty", test_path, "--risk", "synthetic process uncertainty", "--non-goal", "no devices",
                      "--adapter", "codex", "--approved-model", "synthetic-fixture", "--original-request", objective,
                      "--safety-circuit", "否", "--check", "git -C {worktree} diff --check => 0",
                      "--rollback", "discard only the synthetic worktree"]
            if quality:
                interpreter = Path(sys.executable).as_posix()
                common[common.index("--check") + 1] = (
                    f'"{interpreter}" -I -B -X utf8 -m auto_pm vartable parse --output-format json "{{worktree}}/{table}" => 0'
                )
                common.extend(["--scope", table, "--declared-dirty", table])
            invoke(*common)
        result = json.loads(invoke("orient", PID, "--json"))
        assert result["human_proof"]["status"] == "PIN_REQUIRED"
        version = result["planning_workflow"][0]
        assert version["request_id"] == request_id
        cockpit = PmCockpitService(root, approver="Synthetic Reviewer")
        pending, = cockpit.snapshot().pending_cards
        assert pending.plan_hash == version["plan_hash"] and pending.can_approve and pending.approval_pin_required

        def load_probe(name: str):
            probe = Path(__file__).with_name(name + ".py")
            spec = importlib.util.spec_from_file_location(name, probe)
            assert spec is not None and spec.loader is not None
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod

        def gui_proof(action: str, mission_id: str = ""):
            mod = load_probe("installed_workflow_qt_probe")
            os.environ["QT_QPA_PLATFORM"] = "offscreen"
            os.environ["QML_DISABLE_DISK_CACHE"] = "1"
            os.environ["AUTO_PM_COCKPIT_APPROVER"] = ""
            mod.exercise(root, pin, PID, action, mission_id, trace=stage)

        if luna:
            assert evidence_dir is not None
            store = ContinuityStore(root)
            assert len(store.list_pending_planning_scope_cards(PID)) == 1
            assert not store.list_missions(PID)
            mission_state = load_probe("installed_mission_state")
            state_checks = mission_state.check_unapproved(root, PID, request_id)
            worker = Path(__file__).resolve().with_name("luna_exchange_worker.py")
            journal = state / "luna-transport-launch.json"
            executor = LocalCodexExecutor(command_prefix=(sys.executable, "-I", str(worker), str(journal), request_id, str(target)))
            stage("awaiting the GUI scope decision, native worker and final acceptance")
            # Replace only the provider command. Both confirmation buttons, execution,
            # quality checks, closure and projection run through the installed product.
            with patch("auto_pm.application.core.local_execution_orchestrator.LocalCodexExecutor", return_value=executor):
                gui_proof("scope-run-accept")
            stage("GUI final acceptance completed; reading native records")
            (mission,) = store.list_missions(PID, include_terminal=True)
            assert mission.state.value == "CLOSED"
            card = PmFacadeService(root).recover_planning_scope_card(mission.mission_id)
            assert (card.request_id, card.plan_hash) == (request_id, version["plan_hash"])
            assert mission.authority.change_id == card.change_id and mission.authority.decision_id
            (run_item,) = store.list_runs(mission.root_work_id, include_terminal=True)
            assert run_item.state.value == "SUCCEEDED" and Path(run_item.worktree_path).is_relative_to(state)
            state_checks.extend(mission_state.check_existing(root, PID, mission.mission_id, mission.root_work_id, run_item.run_id))
            stage("closed Mission and successful Run recovered by ID")
            checkpoint = store.latest_checkpoint(run_item.run_id)
            assert checkpoint is not None and checkpoint.evidence
            launches = json.loads(journal.read_text(encoding="utf-8"))
            assert launches["received"] and launches["provider"] == "external-live-test-transport"
            assert launches["model"] == "gpt-6-luna" and launches["request_id"] == request_id
            assert launches["github_run_id"] == os.environ["GITHUB_RUN_ID"]
            reports = list((state / ".auto-pm/reports/acceptance").glob(f"{run_item.run_id}-*.json"))
            assert len(reports) == 1, reports
            report = json.loads(reports[0].read_text(encoding="utf-8"))
            assert report["run_id"] == run_item.run_id and report["all_passed"]
            check, = report["checks"]
            assert check["exit_code"] == 0 and check["output_tail"].strip() == f"RESULT={target}"
            assert set(git("diff", "--name-only").stdout.decode().splitlines()) == {scope, test_path}
            git("diff", "--check")
            final_hashes = {}
            for name, original in before_files.items():
                expected = original.replace("42", str(target))
                actual = (root / PROJECT / name).read_text(encoding="utf-8")
                assert actual == expected
                final_hashes[name] = hashlib.sha256(actual.encode()).hexdigest()
            evidence_dir.mkdir(parents=True, exist_ok=True)
            individual = [
                ("project.create", PID), ("project.open", "installed cockpit window selected " + PID),
                ("request.save", request_id), ("scope.submit", card.change_id), ("scope.approve", mission.authority.decision_id),
                ("mission.create", mission.mission_id), ("execution.start", run_item.run_id),
                ("quality.verify", checkpoint.checkpoint_id), ("acceptance.close", mission.state.value),
            ]
            summary = {
                "result": "PASS", "scenario": scenario, "request_id": request_id, "change_id": card.change_id,
                "mission_id": mission.mission_id, "work_id": mission.root_work_id, "run_id": run_item.run_id,
                "checkpoint_id": checkpoint.checkpoint_id, "plan_hash": card.plan_hash,
                "individual": [{"feature": feature, "result": "PASS", "evidence": evidence} for feature, evidence in individual]
                + state_checks,
                "project_created_by": "installed project create using bundled python-starter template",
                "project_id": PID, "project_directory": PROJECT, "provider": launches["provider"],
                "cli_paths": [["project", "create"], ["project", "show"], ["pm", "orient"], ["pm", "plan"]],
                "model": launches["model"], "github_run_id": launches["github_run_id"],
                "response_sha256": launches["response_sha256"], "challenge_nonce": launches["nonce"],
                "inference_location": "external Codex Luna session", "github_hosted_inference": False,
                "scope_origin": "installed CLI plan", "native_worker_launches": 1,
                "gui_actions": ["save requirement", "approve scope", "explicit start", "final accept"],
                "approvals": "disposable synthetic reviewer only", "agent_steps": ["GUI-provided orient argv", "orient-provided plan argv and input schema"],
                "baseline_value": 42, "verified_value": target, "approved_check_exit_codes": [check["exit_code"]],
                "additional_checkout_check": {"command": "git diff --check", "exit_code": 0},
                "accepted_files_sha256_utf8_lf": final_hashes,
            }
            (evidence_dir / "luna-mission.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
            shutil.copyfile(reports[0], evidence_dir / "luna-acceptance.json")
            for name in ("sample.py", "test_sample.py"):
                shutil.copyfile(root / PROJECT / name, evidence_dir / name)
            print(json.dumps(summary))
            return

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
        if quality:
            with worker_script.open("a", encoding="utf-8") as stream:
                stream.write(f"\npathlib.Path({table!r}).write_text('station,tag\\nA,Flag\\n', encoding='utf-8')\n")

        # Record the two real boundaries the old orchestrator turns into a generic FAILED receipt.
        # Nothing here supplies an exit code, a Git result, or authorization.
        class ObservedExecutor(LocalCodexExecutor):
            result = None
            def start(self, request):
                value = super().start(request)
                if isinstance(value, LocalExecutionResult):
                    self.result = value
                return value

            def wait(self, *args, **kwargs):
                self.result = super().wait(*args, **kwargs)
                return self.result

        class ObservedProjection(MicrotaskProjectionService):
            error = ""
            def project(self, *args, **kwargs):
                try:
                    return super().project(*args, **kwargs)
                except RuntimeError as error:
                    self.error = str(error)
                    raise

        clean_executor = ObservedExecutor(command_prefix=(sys.executable, "-I", str(worker_script)))
        projection = ObservedProjection(root)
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
        resumed = PmFacadeService(root, local_orchestrator=LocalExecutionOrchestrator(root, executor=clean_executor, projection=projection))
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
            if receipt.status != "VERIFYING":
                events = store.list_run_activities(receipt.run_id)
                native = store.get_run(receipt.run_id)
                result = clean_executor.result
                observed = {"receipt": receipt.model_dump(mode="json"), "state": native.state.value,
                            "worktree_path_length": len(native.worktree_path), "projection_error": projection.error,
                            "activity": [(e.event_type, e.failure.code if e.failure else None) for e in events],
                            "worker": None if result is None else {
                                "status": result.status, "exit": result.exit_code, "error": result.error,
                                "stdout_tail": result.stdout[-700:], "stderr_tail": result.stderr[-700:],
                                "scope_violations": result.scope_violations, "changed_paths": result.changed_paths,
                            }}
                detail = json.dumps(observed, ensure_ascii=False).replace(pin, "[REDACTED]").replace(lease_token, "[REDACTED]")
                raise AssertionError("Synthetic execution stopped before VERIFYING: " + detail)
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
            if on_parked is not None:
                # The cross-version trial closes the old installed GUI before opening the new one.
                windows.close()
                on_parked(root, pin, {
                    "project": PID, "request": request_id, "mission": approved.mission_id,
                    "work": approved.work_id, "run": receipt.run_id, "owner": owner,
                    "verify_checkpoint": before_park.checkpoint_id, "park_checkpoint": pause.checkpoint_id,
                })
                return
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
        if quality:
            checks = load_probe("installed_m2c_quality_probe")
            failed_path = checks.refuse_bad_candidates(fresh, store, root, approved.mission_id, receipt.run_id, lease_token, table)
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
        if quality:
            checks.refuse_changed_delivery(fresh, store, root, approved.mission_id, receipt.run_id, table, pin)
            summary["quality_cases"] = "bad-table/different-files/missing-malformed-modified-approval/post-verify-edits refused"
        if scenario in {"gui-accept", "personal-resume"}:
            gui_proof("accept", approved.mission_id)
        else:
            fresh.accept(approved.mission_id, approval_pin=pin)
        final_state = store.get_mission(approved.mission_id).state.value
        assert final_state == ("CLOSED" if scenario in {"gui-accept", "personal-resume"} else "ACCEPTED")
        if quality and evidence_dir is not None:
            checks.export_receipts(evidence_dir, store, root, card, approved.mission_id, receipt.run_id, out.checkpoint_id, failed_path)
        if personal:
            assert not (root / ".auto-pm" / "continuity.db").exists()
            assert request_id.encode() not in git("diff", "HEAD").stdout
            summary["scope_origin"] = "installed QML form Save button, same request discovered by installed pm orient"
        print(json.dumps(summary | {"final_mission_state": final_state} | {"no_run_launched": False, "native_worker_launches": 1,
                                    "verified_real_check": True, "verified_final_proof": True,
                                    "checkpoint_id": out.checkpoint_id}))


if __name__ == "__main__":
    run(Path(sys.argv[1]).resolve(strict=True), sys.argv[2] if len(sys.argv) > 2 else "approve",
        Path(sys.argv[3]).resolve() if len(sys.argv) > 3 else None)
