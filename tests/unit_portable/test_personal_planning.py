"""Private planning artifacts and immutable handoff across ordinary PM service calls."""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from auto_pm.application.core.acceptance_runner import write_report
from auto_pm.application.core.approval_proof_service import ApprovalProofService, make_key
from auto_pm.application.core.personal_project import personal_project_mapping
from auto_pm.application.core.pm_facade_service import PmFacadeError, PmFacadeService
from auto_pm.application.core.pm_intake_service import PmIntakeError, PmIntakeService
from auto_pm.contracts.intake import IntakeKind
from auto_pm.contracts.plan_checklist import PlanChecklist, parse_acceptance_check
from auto_pm.contracts.pm_facade import PlanningExecutionGrant, PmIntent
from auto_pm.domain.change.change_service import ChangeService
from auto_pm.domain.change.decision_service import DecisionNotFoundError, DecisionService
from auto_pm.infrastructure.continuity_store import ContinuityStore
from auto_pm.infrastructure.personal_workspace import register_personal_workspace


class PersonalPlanningTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "checkout"
        self.profile = Path(temp.name) / "profile"
        env = patch.dict(
            os.environ, {"LOCALAPPDATA": str(self.profile), "XDG_DATA_HOME": str(self.profile)}
        )
        env.start()
        self.addCleanup(env.stop)
        self.root.mkdir()
        self.git("init", "-q")
        self.pin = secrets.token_urlsafe(24)
        proof = ApprovalProofService(self.root)
        proof.write_working_keys([make_key("Synthetic reviewer", self.pin)])
        (self.root / "drawing.txt").write_text("shared\n", encoding="utf-8")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.root), *args])

    def commit(self):
        self.git("add", ".")
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=u@example.invalid",
            "commit",
            "-qm",
            "fixture",
        )

    def prepare_card(self):
        self.commit()
        private = register_personal_workspace(self.root)
        ContinuityStore(self.root).initialize("2099-01-01T00:00:00+00:00", "synthetic")
        project_id = personal_project_mapping(self.root).project_id
        specs = self.root / "00_Obsidian_Base全局规范文件仓库"
        specs.mkdir()
        (specs / "test.md").write_text("synthetic spec", encoding="utf-8")
        (specs / "spec_registry.json").write_text(
            json.dumps(
                {
                    "specs": {
                        key: {
                            "domain": key,
                            "lifecycle": "stable",
                            "version": "1",
                            "canonical_path": specs.name + "/test.md",
                        }
                        for key in ("python", "plc")
                    }
                }
            ),
            encoding="utf-8",
        )
        self.commit()
        intent = PmIntent(
            request_id="REQ-PERSONAL-001",
            subject_project_id=project_id,
            objective="private drawing task",
            acceptance_criteria=("drawing checked",),
        )
        facade = PmFacadeService(self.root)
        facade.create_classified_planning_draft(intent, IntakeKind.ITERATION)
        intake = PmIntakeService(self.root)
        options = dict(
            request_id=intent.request_id,
            kind=None,
            change_action=None,
            domain="",
            impact_scope=(),
            inbox_id="",
        )
        with self.assertRaisesRegex(PmIntakeError, "--domain"):
            intake.plan_classification(project_id, **options)
        options["domain"] = "DOCU"
        filing, _ = intake.plan_classification(project_id, **options)
        self.assertIs(filing.kind, IntakeKind.ITERATION)
        with self.assertRaisesRegex(PmIntakeError, "类型"):
            intake.plan_classification(project_id, **{**options, "kind": IntakeKind.BUG})
        grant = PlanningExecutionGrant(
            adapter="manual",
            approved_model="synthetic",
            declared_dirty_paths=("drawing.txt",),
            plan_checklist=PlanChecklist(
                original_request=intent.objective,
                safety_circuit="否",
                rollback="restore original drawing",
                acceptance_checks=(parse_acceptance_check("git diff --check => 0"),),
            ),
        )
        card = facade.create_planning_scope_card(
            intent,
            scope_paths=("drawing.txt",),
            risks=("sample risk",),
            non_goals=("no deployment",),
            execution_grant=grant,
            classification=filing,
        )
        (personal_order,) = private.rglob(card.change_id + ".md")
        self.assertIn(intent.objective, personal_order.read_text(encoding="utf-8"))
        self.assertIsNone(
            ChangeService(str(self.root)).get_change_request(card.change_id, project_id)
        )
        self.assertFalse(self.git("status", "--porcelain=v1", "--ignored", "--untracked-files=all"))
        return private, intent, card

    def test_original_signer_required_and_private_filing_survives_reopen(self):
        private, intent, card = self.prepare_card()
        self.assertEqual(
            [
                entry.draft.request_id
                for entry in PmFacadeService(self.root).list_planning_drafts(
                    intent.subject_project_id
                )
            ],
            [intent.request_id],
        )
        self.assertTrue(write_report(self.root, "RUN-SYNTHETIC", ()).is_relative_to(private))
        self.assertFalse(self.git("status", "--porcelain=v1", "--ignored", "--untracked-files=all"))
        reopened = PmFacadeService(self.root)
        with self.assertRaises(PmFacadeError):
            reopened.approve_pending_planning_scope_card(
                intent.request_id,
                expected_plan_hash=card.plan_hash,
                approver="",
                approval_evidence_ref="",
                approval_pin="",
            )
        self.assertFalse(list(private.rglob("DEC-*.json")))

    def test_verified_synthetic_approval_and_private_work_survive_reopen(self):
        private, intent, card = self.prepare_card()
        reopened = PmFacadeService(self.root)
        with self.assertRaises(PmFacadeError):
            reopened.approve_pending_planning_scope_card(
                intent.request_id,
                expected_plan_hash=card.plan_hash,
                approver="",
                approval_evidence_ref="",
                approval_pin="",
            )
        if ApprovalProofService(self.root).cockpit_readiness().status == "BLOCKED":
            # Some managed hosts mount an unreadable ancestor Git directory even over the
            # system temp directory. Respect it for this synthetic test just as for a user.
            with self.assertRaises(PmFacadeError):
                reopened.approve_pending_planning_scope_card(
                    intent.request_id,
                    expected_plan_hash=card.plan_hash,
                    approver="",
                    approval_evidence_ref="",
                    approval_pin=self.pin,
                )
            self.assertFalse(list(private.rglob("DEC-*.json")))
            self.assertFalse(
                self.git("status", "--porcelain=v1", "--ignored", "--untracked-files=all")
            )
            self.skipTest("Synthetic scope verified; host ancestor approval policy is unreadable")
        approved = reopened.approve_pending_planning_scope_card(
            intent.request_id,
            expected_plan_hash=card.plan_hash,
            approver="",
            approval_evidence_ref="",
            approval_pin=self.pin,
        )
        self.assertEqual(
            PmFacadeService(self.root).recover_planning_scope_card(approved.mission_id), card
        )
        self.assertEqual(
            PmFacadeService(self.root).create_planning_work(card).work_id, approved.work_id
        )
        self.assertTrue((private / ".auto-pm" / "status_journal.db").exists())
        with self.assertRaises(DecisionNotFoundError):
            DecisionService(self.root).get_decision(approved.decision_id)
        self.assertTrue(write_report(self.root, "RUN-SYNTHETIC", ()).is_relative_to(private))
        self.assertFalse(self.git("status", "--porcelain=v1", "--ignored", "--untracked-files=all"))
