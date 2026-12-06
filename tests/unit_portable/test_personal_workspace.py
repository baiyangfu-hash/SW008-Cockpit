"""Personal ledger identity at ordinary store and backup entry points, using disposable checkouts."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

from auto_pm.contracts.pm_facade import PlanningDraft, PmIntent
from auto_pm.infrastructure import lease_wallet
from auto_pm.infrastructure.continuity_backup import ContinuityBackupError, ContinuityBackupService, verify_backup_file
from auto_pm.infrastructure.continuity_store import (
    ContinuityStore,
    ContinuityStoreBindingError,
    ContinuityStoreError,
)
from auto_pm.infrastructure.git_hook_enforcer import _enforce_no_open_run
from auto_pm.infrastructure.personal_workspace import (
    PersonalWorkspaceError,
    personal_state_root,
    register_personal_workspace,
)


class PersonalLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.user_a = self.base / "甲的个人目录"
        self.user_b = self.base / "乙的个人目录"
        env = patch.dict(os.environ, {"LOCALAPPDATA": str(self.user_a), "XDG_DATA_HOME": str(self.user_a)})
        env.start()
        self.addCleanup(env.stop)
        self.project = self.base / "甲" / "同名工程"
        self.init(self.project)

    @staticmethod
    def init(root):
        root.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(root)], check=True)

    def test_reopen_isolated_clone_backup_and_refuse_restore(self):
        self.assertIsNone(personal_state_root(self.project))
        self.assertFalse(self.user_a.exists())
        private = register_personal_workspace(self.project)
        store = ContinuityStore(self.project)
        self.assertEqual(store.list_planning_drafts("SW-2099-001"), ())
        self.assertFalse(store.db_path.exists())
        draft = PlanningDraft.from_intent(PmIntent(
            request_id="REQ-LOCAL-ALPHA", subject_project_id="SW-2099-001",
            objective="甲的个人草稿", acceptance_criteria=("仅甲可见",),
        ))
        store.create_planning_draft(draft)
        self.assertEqual(private, register_personal_workspace(self.project))
        reopened = ContinuityStore(self.project, store.db_path)
        with self.assertRaises(ContinuityStoreBindingError):
            ContinuityStore(self.project, self.project / ".auto-pm" / "continuity.db")
        self.addCleanup(reopened.close_read_snapshot)
        self.assertEqual([draft.request_id], [row.draft.request_id for row in reopened.list_planning_drafts(draft.subject_project_id)])
        self.assertEqual(".auto-pm/continuity.db", store.runtime_target_path())
        service = ContinuityBackupService(self.project)
        self.addCleanup(service.close_read_snapshot)
        backup, report = service.backup()
        self.assertTrue(backup.is_relative_to(private))
        with self.assertRaisesRegex(ContinuityBackupError, "无法安全原地恢复"):
            service.restore(backup)
        self.assertEqual(verify_backup_file(backup).head_event_hash, report.head_event_hash)
        clone = self.base / "乙" / "同名工程"
        subprocess.run(["git", "clone", "-q", str(self.project), str(clone)], check=True, capture_output=True)
        self.assertNotEqual(private, register_personal_workspace(clone))
        empty = ContinuityStore(clone)
        self.assertEqual(empty.list_planning_drafts(draft.subject_project_id), ())
        self.assertEqual(empty.list_pending_planning_scope_cards(draft.subject_project_id), ())
        self.assertEqual(empty.list_planning_workflow(draft.subject_project_id), ())
        self.assertFalse(empty.db_path.exists())
        self.assertEqual({".git"}, {p.name for p in self.project.iterdir()})
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(self.user_b), "LOCALAPPDATA": str(self.user_b)}):
            self.assertIsNone(personal_state_root(self.project))
            self.assertNotEqual(private, register_personal_workspace(self.project))
            self.assertFalse(ContinuityStore(self.project).db_path.exists())

    def test_wallet_readback_and_listing_use_current_personal_checkout(self):
        private = register_personal_workspace(self.project)
        wallet = lease_wallet.save(self.project, run_id="RUN-FIXTURE", owner_id="fixture", lease_token="fixture", epoch=2)
        self.assertTrue(wallet.is_relative_to(private))
        self.assertEqual(lease_wallet.entries(self.project), [("RUN-FIXTURE", "fixture")])
        self.assertFalse((self.project / lease_wallet.WALLET_DIR).exists())

    def test_managed_linked_station_reads_original_but_cannot_become_control_root(self):
        private = register_personal_workspace(self.project)
        store = ContinuityStore(self.project)
        store.initialize(datetime.now(UTC).isoformat(), "unit")
        git = ["git", "-C", str(self.project)]
        subprocess.run([*git, "-c", "user.email=test@localhost", "-c", "user.name=test", "commit",
                        "-q", "--allow-empty", "-m", "synthetic"], check=True)
        station = private / ".auto-pm" / "worktrees" / "personal-run"
        subprocess.run([*git, "worktree", "add", "--quiet", "--detach", str(station)], check=True)
        self.assertEqual(personal_state_root(station), private)
        projected = ContinuityStore(station)
        self.assertEqual(projected.db_path, store.db_path)
        with self.assertRaises(ContinuityStoreError):
            projected.initialize(datetime.now(UTC).isoformat(), "unit")

    def test_worktree_commit_guard_uses_personal_ledger_and_refuses_unreadable(self):
        register_personal_workspace(self.project)
        store = ContinuityStore(self.project)
        store.initialize(datetime.now(UTC).isoformat(), "unit")
        station = self.base / "synthetic-station"
        with patch.object(ContinuityStore, "list_open_runs_in_worktree", return_value=[]) as lookup:
            self.assertEqual(_enforce_no_open_run(station, self.project), 0)
            lookup.assert_called_once_with(station)
        store.db_path.unlink()
        with patch("builtins.print"):
            self.assertEqual(_enforce_no_open_run(station, self.project), 1)

    def test_concurrent_first_drafts_share_initialized_schema(self):
        register_personal_workspace(self.project)

        def save(number):
            store = ContinuityStore(self.project)
            draft = PlanningDraft.from_intent(PmIntent(
                request_id=f"REQ-LOCAL-{number}", subject_project_id="SW-2099-001",
                objective=f"本地草稿 {number}", acceptance_criteria=("已保存",),
            ))
            return store.create_planning_draft(draft).request_id

        with ThreadPoolExecutor(max_workers=2) as pool:
            saved = set(pool.map(save, [1, 2]))
        reopened = ContinuityStore(self.project)
        self.addCleanup(reopened.close_read_snapshot)
        self.assertEqual({row.draft.request_id for row in reopened.list_planning_drafts("SW-2099-001")}, saved)
        self.assertFalse((self.project / ".auto-pm").exists())

    def test_reused_path_does_not_select_previous_ledger(self):
        original = register_personal_workspace(self.project)
        store = ContinuityStore(self.project)
        store.initialize(datetime.now(UTC).isoformat(), "unit")
        shutil.rmtree(self.project)
        self.init(self.project)
        with self.assertRaises(PersonalWorkspaceError):
            personal_state_root(self.project)
        with self.assertRaises(ContinuityStoreBindingError):
            store.runtime_target_path()
        current = register_personal_workspace(self.project)
        self.assertNotEqual(original, current)
        self.assertTrue(store.db_path.is_file())
        self.assertFalse(ContinuityStore(self.project).db_path.is_file())

    def test_lost_ledger_not_reported_as_an_empty_checkout(self):
        register_personal_workspace(self.project)
        store = ContinuityStore(self.project)
        store.initialize(datetime.now(UTC).isoformat(), "unit")
        store.db_path.unlink()
        with self.assertRaisesRegex(ContinuityStoreError, "账本文件缺失"):
            store.list_planning_drafts("SW-2099-001")
        with self.assertRaisesRegex(ContinuityStoreError, "账本文件缺失"):
            store.initialize(datetime.now(UTC).isoformat(), "unit")
        self.assertFalse(store.db_path.exists())

    def test_moved_clone_and_foreign_binding_require_resolution(self):
        original = register_personal_workspace(self.project)
        moved = self.project.with_name("移动后的工程")
        self.project.rename(moved)
        with self.assertRaisesRegex(PersonalWorkspaceError, "移动"):
            register_personal_workspace(moved)
        self.assertTrue(original.is_dir())
        (moved / ".auto-pm").mkdir()
        (moved / ".auto-pm" / "ledger-binding.json").write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(PersonalWorkspaceError, "旧账本或外部绑定"):
            register_personal_workspace(moved)

    def test_concurrent_open_and_late_legacy_conflict(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            roots = list(pool.map(register_personal_workspace, [self.project] * 8))
        self.assertEqual(len(set(roots)), 1)
        store = ContinuityStore(self.project)
        (self.project / ".auto-pm").mkdir()
        foreign = self.project / ".auto-pm" / "continuity.db"
        foreign.write_bytes(b"old ledger")
        with self.assertRaisesRegex(ContinuityStoreBindingError, "旧账本"):
            store.initialize(datetime.now(UTC).isoformat(), "unit")
        self.assertEqual(foreign.read_bytes(), b"old ledger")
        self.assertFalse(store.db_path.exists())

    def test_personal_data_cannot_land_in_any_team_repository(self):
        other_repo = self.base / "另一个共享工程"
        self.init(other_repo)
        profile = str(other_repo / "私有目录")
        with patch.dict(os.environ, {"XDG_DATA_HOME": profile, "LOCALAPPDATA": profile}):
            with self.assertRaisesRegex(PersonalWorkspaceError, "Git 仓库内"):
                register_personal_workspace(self.project)
        self.assertFalse(Path(profile).exists())

    def test_ordinary_directory_registration_does_not_create_project_files(self):
        ordinary = self.base / "普通工程"
        ordinary.mkdir()
        registered = register_personal_workspace(ordinary)
        self.assertEqual(registered, personal_state_root(ordinary))
        self.assertEqual(list(ordinary.iterdir()), [])
        self.assertFalse(ContinuityStore(ordinary).db_path.exists())
