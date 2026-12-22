"""Run only under the extracted runtime. All non-receipt files stay inside the disposable job."""
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tempfile
from contextlib import closing
from pathlib import Path

ROOT = Path.cwd().resolve()
KIT = ROOT / "SW008-Cockpit-Trial"
PYTHON = KIT / "runtime/python.exe"
GUI = KIT / "SW008-Cockpit-Trial.exe"
SHARED = "Synthetic Rehearsal"


def stage(key):
    (ROOT / "stage").write_text(key, encoding="ascii")


def record(key, value):
    with (ROOT / "events").open("a", encoding="ascii") as stream:
        print(key, value, file=stream)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def call(key, argv, seconds=90):
    stage(key)
    result = subprocess.run(argv, capture_output=True, timeout=seconds, creationflags=subprocess.CREATE_NO_WINDOW)
    record(key, result.returncode)
    result.check_returncode()
    return result.stdout


def files(*roots):
    entries = {}
    for index, root in enumerate(roots):
        assert root.is_dir()
        for directory, subdirs, names in os.walk(root, onerror=propagate):
            if ".git" in subdirs:
                subdirs.remove(".git")
            for name in subdirs + names:
                path = Path(directory) / name
                stat = path.lstat()
                assert not stat.st_file_attributes & 0x400
                if name in names and name != ".git":
                    entries[f"{index}/{path.relative_to(root)}"] = (
                        hashlib.sha256(path.read_bytes()).hexdigest(), stat.st_mtime_ns, stat.st_ino)
    assert entries
    return digest(entries)


def propagate(error):
    raise error


def fixed_report(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
    assert text.startswith("# 驾驶舱入门体检报告") and re.findall(r"^## §(\d+) ", text, re.M) == [
        str(i) for i in range(13)]
    header, rest = text.split("## §2 ", 1)
    intro, identity = header.split("## §1 ", 1)
    identity, count = re.subn(r"^观察时间 `\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?\+00:00`$",
                              "观察时间 <timestamp>", identity, flags=re.M)
    header = intro + "## §1 " + identity
    assert count == 1
    return header + "## §2 " + rest


def compare(data, text, ids, expected, folder, other_id):
    from auto_pm.ui.cli.onboard_report import _quote
    from auto_pm.ui.cli.onboard_summary import checked_guidance

    assert data["ok"] is True and data["read_only"] is True and not data["conflicts"]
    assert data["read_boundary"]["workspace_and_ledger_mutated"] is False
    assert data["read_boundary"]["ephemeral_temp_snapshot_cleaned"] is True
    assert data["zero_orders"] is False and data["handoff_source"] == "ledger"
    project = data["project"]
    assert project["project_id"] == ids["project"] and project["name"] == SHARED
    assert project["binding_identity"] == expected["binding_identity"]
    assert Path(project["project_root"]).samefile(folder)
    for field in ["workspace_root", "control_root"]:
        assert Path(project[field]).samefile(expected[field])
    row, = data["resume_pointers"]["missions"]
    for key, source in (("mission_id", "mission"), ("run_id", "run"),
                        ("checkpoint_id", "park_checkpoint"), ("request_id", "request")):
        assert row[key] == ids[source] and ids[source]
    assert row["state"] == "PARKED"
    assert (data["stage"], data["next_action"]) in {
        ("parked", "RESUME_OR_NEW_REQUIREMENT"), ("handoff_review", "REVIEW_HANDOFF_EVIDENCE")}
    assert row["resume_action"] in {"RESUME_PARKED", "REVIEW_HANDOFF_EVIDENCE", "REVIEW_ORDER_SPECIFICATIONS"}
    gui = fixed_report((ROOT / "gui").read_text(encoding="utf-8-sig"))
    assert gui == fixed_report(text) and other_id not in gui
    assert f"项目 `{ids['project']}` · `{SHARED}`" in gui.split("## §1 ", 1)[1].split("## §2 ", 1)[0]
    assert row["checkpoint_summary"] and "`" + row["checkpoint_summary"] + "`" in gui
    section = gui.split("## §2 ", 1)[1].split("## §3 ", 1)[0]
    for key in ("mission_id", "request_id", "run_id", "checkpoint_id", "state", "resume_action"):
        assert "`" + row[key] + "`" in section
    assert f"阶段 `{data['stage']}` · 账本动作 `{data['next_action']}`" in section
    blocks = [check for check in data["checks"] if check["status"] == "blocked"]
    checks_section = gui.split("## §5 ", 1)[1].split("## §6 ", 1)[0]
    assert sorted(line for line in checks_section.splitlines() if line.startswith("- 阻断 · ")) == sorted(
        f"- 阻断 · {_quote(item['label'])} · {_quote(item['summary'])}" for item in blocks)
    labels = (ROOT / "wizard").read_text(encoding="utf-8-sig").splitlines()
    assert [line for line in labels if line.startswith("阻断 · ")] == [
        "阻断 · " + check["label"] + "：" + check["summary"] for check in blocks]
    handoff, hint = checked_guidance(data, bool(blocks))
    assert handoff != "无法核验" and any(line.startswith(handoff) and "在办/待核对工单 1" in line for line in labels)
    assert [line for line in labels if line.startswith("下一步：")] == ["下一步：" + hint]
    _, report_hint = checked_guidance(data, bool(blocks), blocked_hint="先核对本节阻断项。")
    assert re.findall("^下一步：(.+)$", gui, re.M) == [report_hint]
    record("same_order", digest([project["project_id"], row["request_id"], row["mission_id"],
                                 row["run_id"], row["checkpoint_id"]]))
    record("order_parked", int(row["state"] == "PARKED"))
    record("action_code", {"RESUME_PARKED": 1, "REVIEW_HANDOFF_EVIDENCE": 2,
                           "REVIEW_ORDER_SPECIFICATIONS": 3}[row["resume_action"]])
    record("checkpoint", digest([row["checkpoint_id"], row["checkpoint_summary"]]))
    record("blocked_digest", digest(blocks))
    record("same_next", 1)
    # This is a visible onboarding blocker, never evidence of an authorization refusal.
    record("blocked", len(blocks))
    record("same_stop", int(bool(blocks)))
    record("handoff_review", int(data["stage"] == "handoff_review"))
    record("guidance", digest([handoff, hint, row["resume_action"], data["next_action"]]))
    record("report_digest", digest(gui))


# All non-lazy tables of the released continuity schema. Also hash every optional table present.
REQUIRED = set("""
schema_meta schema_migrations work_items work_relations run_items execution_leases checkpoints
handoffs_v2 events mission_items planning_drafts planning_draft_chg_bindings planning_draft_spec_bindings
planning_draft_decision_bindings closure_items closure_steps closure_outbox run_parks planning_scope_cards
intake_items planning_draft_intake_bindings intake_notes
""".split())


def audit_ledger(db, ids):
    # Re-open the installed strict snapshot, never SQLite on the live file.
    db.close_read_snapshot()
    if not db.ledger_exists():
        assert ids is None
        for suffix in ("", "-wal", "-shm", "-journal"):
            try:
                Path(str(db.db_path) + suffix).lstat()
            except FileNotFoundError:
                continue
            raise AssertionError("Unverified second ledger")
        return None, [], None, None
    try:
        chain = db.verify_live()
        assert chain.ok
        if ids:
            mission = db.get_mission(ids["mission"])
            req, plan = db.planning_request_for_mission(mission)
            assert req == ids["request"] and plan and mission.root_work_id == ids["work"]
            assert db.latest_checkpoint(ids["run"]).checkpoint_id == ids["park_checkpoint"]
        with db._read_connection() as conn:
            assert conn.execute("PRAGMA query_only").fetchone()[0] == 1
            schema = conn.execute("SELECT name, sql FROM sqlite_schema WHERE type='table' ORDER BY name").fetchall()
            assert REQUIRED <= {row[0] for row in schema}
            tables = []
            for name, ddl in schema:
                assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name)
                # Include column order, SQL types, duplicate rows and BLOB bytes. Publish only hashes.
                cursor = conn.execute(f'SELECT * FROM "{name}"')
                rows = sorted(digest([(type(v).__name__, v.hex() if isinstance(v, (bytes, float)) else v)
                                      for v in row]) for row in cursor)
                tables.append((name, ddl, [col[0] for col in cursor.description], len(rows), digest(rows)))
            lineage = bound = None
            if ids:
                linked, = conn.execute("""
                    SELECT d.request_id, b.decision_id, b.plan_hash, m.mission_id, w.work_id, r.run_id,
                           c.checkpoint_id, c.sequence, w.state, r.state, p.park_id
                    FROM planning_drafts d JOIN planning_draft_decision_bindings b USING(request_id)
                    JOIN planning_scope_cards s ON s.request_id=d.request_id AND s.plan_hash=b.plan_hash
                    JOIN mission_items m ON m.subject_project_id=d.subject_project_id
                    JOIN work_items w ON w.work_id=m.root_work_id AND w.subject_project_id=d.subject_project_id
                    JOIN run_items r ON r.work_id=w.work_id
                    JOIN run_parks p ON p.mission_id=m.mission_id AND p.run_id=r.run_id
                    JOIN checkpoints c ON c.checkpoint_id=p.checkpoint_id AND c.run_id=r.run_id
                    WHERE d.subject_project_id=? AND d.request_id=? AND b.decision_id=? AND b.plan_hash=?
                    AND m.mission_id=? AND m.state='PARKED' AND w.work_id=? AND r.run_id=?
                    AND c.checkpoint_id=? AND p.unparked_at IS NULL
                    """, (ids["project"], req, mission.authority.decision_id, plan,
                          ids["mission"], ids["work"], ids["run"], ids["park_checkpoint"]))
                lineage = digest(tuple(linked))
                binding, = conn.execute("""
                    SELECT d.subject_project_id, g.change_id, b.approver, b.plan_hash
                    FROM planning_drafts d JOIN planning_draft_chg_bindings g USING(request_id)
                    JOIN planning_draft_decision_bindings b USING(request_id, change_id)
                    WHERE d.request_id=? AND b.decision_id=?
                    """, (req, mission.authority.decision_id))
                bound = tuple(binding)
                assert all(bound) and bound[:2] == (ids["project"], mission.authority.change_id)
                assert bound[3] == plan
        return (chain.events, chain.head_event_hash), tables, lineage, bound
    finally:
        db.close_read_snapshot()


def link_like(info):
    return bool(info.st_file_attributes & 0x400) if os.name == "nt" else stat.S_ISLNK(info.st_mode)


def journal_image(path):
    # The fixture has a tiny, closed rollback-journal DB. Never read through a link,
    # never ignore a live sidecar and never open a source file with SQLite.
    def stamp():
        for suffix in ("-wal", "-shm", "-journal"):
            try:
                Path(str(path) + suffix).lstat()
            except FileNotFoundError:
                continue
            raise AssertionError("Ambiguous journal state")
        s = path.lstat()
        assert stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and s.st_ino
        assert not link_like(s) and 0 < s.st_size <= 4 * 1024 * 1024
        return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns

    original = stamp()
    raw = path.read_bytes()
    assert len(raw) == original[2] and raw.startswith(b"SQLite format 3\x00")
    assert original == stamp() and raw == path.read_bytes() and original == stamp()
    return original, raw


def inspect_extra(path, expected, ddl, evidence):
    # Inspect only a private, immutable copy. Unknown DBs can supply a schema
    # fingerprint but never qualify as an approved business journal.
    original, raw = journal_image(path)
    with tempfile.TemporaryDirectory(dir=ROOT) as scratch:
        copied = Path(scratch) / "image"
        copied.write_bytes(raw)
        with closing(sqlite3.connect(copied.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
            conn.execute("PRAGMA query_only=ON")
            conn.execute("PRAGMA trusted_schema=OFF")
            schema_sql = "SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name"
            schema = conn.execute(schema_sql).fetchall()
            evidence["db_schema"] = digest(schema)
            assert expected is not None
            # Derive the exact schema, including sqlite_sequence, from the pinned product.
            with closing(sqlite3.connect(":memory:")) as model:
                model.execute(ddl)
                assert schema == model.execute(schema_sql).fetchall()
            assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
            rows = conn.execute("SELECT * FROM status_journal ORDER BY id").fetchall()
            sequence = conn.execute("SELECT * FROM sqlite_sequence ORDER BY rowid").fetchall()
            project, change, approver, plan = expected
            states = ("draft", "submitted", "under_review", "approved")
            match = (sequence == [("status_journal", 3)] and len(rows) == 3 and all(
                row[:7] == (n, project, change, start, end, approver, f"user approved planning scope {plan}")
                and isinstance(row[7], str) and row[7]
                for n, (row, start, end) in enumerate(zip(rows, states, states[1:]), 1)))
            evidence["db_lineage"] = int(match)
            assert match
    assert (original, raw) == journal_image(path)
    return digest([original, hashlib.sha256(raw).hexdigest(), schema, rows, sequence])


def audit_slots(slots, bound, ddl):
    assert len(slots) == 2 and bound
    journal = None
    for side, (db, project) in enumerate(slots):
        runtime = project.slot / ".auto-pm"
        expected = runtime / "status_journal.db"
        known = (db.db_path, runtime / "studio-state.sqlite")
        for folder, dirs, names in os.walk(project.slot, onerror=propagate):
            for entry in dirs:
                assert not link_like((Path(folder) / entry).lstat())
            for name in names:
                if not name.lower().endswith((".db", ".sqlite", ".sqlite3")):
                    continue
                path = Path(folder) / name
                if path in known:
                    continue
                # 1 canonical journal, 2 misplaced journal, 3 other. Slot 0=A, 1=B.
                kind = 1 if path == expected else 2 if name.lower() == expected.name else 3
                evidence = {"db_slot": side, "db_kind": kind, "db_rel": digest(path.relative_to(project.slot).as_posix()),
                            "db_identity": -1, "db_lineage": -1}
                try:
                    s = path.lstat()
                    assert stat.S_ISREG(s.st_mode) and not link_like(s)
                    # Bitmask: 1 ledger, 2 studio, 4 journal. Aliases never authorize a path.
                    mask = 0
                    for index, target in enumerate((*known, expected)):
                        try:
                            other = target.lstat()
                        except FileNotFoundError:
                            continue
                        if os.path.samestat(s, other):
                            mask |= 1 << index
                    evidence["db_identity"] = mask
                    allowed = side == 0 and kind == 1 and mask == 4 and journal is None
                    journal = inspect_extra(path, bound if allowed else None, ddl, evidence)
                    assert allowed
                except Exception:
                    for key, value in evidence.items():
                        record(key, value)
                    raise
        if side == 0 and journal is None:
            record("db_slot", 0)
            record("db_kind", 0)
            record("db_rel", digest(expected.relative_to(project.slot).as_posix()))
            record("db_identity", -1)
            record("db_lineage", -1)
            raise AssertionError("Missing transition journal")
    assert journal
    return journal


def runtime_counts(slot):
    # Only metadata. A live window can own a byte-range lock.
    state = slot / ".auto-pm"
    windows = state / "studio-windows"
    locks = sum(p.suffix == ".lock" for p in windows.iterdir()) if windows.exists() else 0
    journal = state / "studio-state.sqlite"
    return locks, journal.stat().st_size if journal.exists() else -1


def run():
    stage("seed")
    assert PYTHON.samefile(sys.executable)
    import auto_pm
    from auto_pm.application.core.agent_onboard_service import AgentOnboardService
    from auto_pm.application.core.project_center import center_projects
    from auto_pm.domain.change.status_journal import _DDL
    from auto_pm.infrastructure.continuity_backup import ContinuityBackupService
    from auto_pm.ui.agent_handoff import installed_cli_argv
    from auto_pm.ui.project_browser import Listing

    assert auto_pm.__version__ == "1.5.3" and Path(auto_pm.__file__).resolve().is_relative_to(KIT)
    assert all(os.environ[key] == str(ROOT / "u") for key in (
        "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "XDG_CONFIG_HOME", "XDG_DATA_HOME"))
    # Only the two existing fixture modules. Never add the checkout root to sys.path.
    sys.path.append(str(Path(__file__).resolve().parent))
    import installed_workflow_approval_probe as fixture
    import windows_onboard_handoff as bindings

    # The pinned, assertion-enabled seed reaches on_parked only after the empty proof
    # raised PmFacadeError, the ledger check passed, and the real synthetic approval succeeded.
    src = Path(fixture.__file__).resolve()
    assert src == Path(__file__).resolve().with_name("installed_workflow_approval_probe.py")
    assert hashlib.sha256(src.read_bytes().replace(b"\r\n", b"\n")).hexdigest() == (
        "bb86e9e211c10bb23b65f1a4c3d63fe9e78801d4f67b5430f4913f3344a3a29a")
    parked = []

    def remember(root, _unused, ids):
        parked.append((root, ids))

    # Real installed approval/park flow on an isolated synthetic reviewer and local worker.
    # No writes to business records by this observer. No approve, start or unpark in the UI phase.
    fixture.run(ROOT, "personal-resume", on_parked=remember)
    (a, ids), = parked
    assert ids["project"] == fixture.PID
    record("empty_proof_refused", 1)  # Fixture invariant, separate from the native UI checks.
    record("seed_identity", digest([ids[k] for k in ("project", "request", "mission", "run", "park_checkpoint")]))
    # Sort B first in the initial picker. The displayed name is supplied by product metadata.
    b = ROOT / "B-sample"
    b.mkdir()
    (b / "README.md").write_text("# Synthetic B\n")
    (b / ".copier-answers.yml").write_text(
        "project_id: SW-2099-902\nproject_name: Synthetic Rehearsal\nstack: python\n")
    for args in (["init", "-q"], ["add", "."],
                 ["-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-qm", "B"]):
        subprocess.run(["git", *args], cwd=b, check=True, timeout=20)
    bindings.prepare(b)
    stage("binding")
    bound = bindings.clone_path(b, registered=True)
    projects = center_projects()
    first, = [p for p in projects if p.project_id == ids["project"]]
    second, = [p for p in projects if p.project_id == bound["project_id"]]
    assert first.root.samefile(a) and first.folder.samefile(a / fixture.PROJECT)
    assert second.root.samefile(b) and second.folder.samefile(b) and not first.slot.samefile(second.slot)
    assert first.status == second.status == "已接管" and first.team_project and not second.team_project
    assert Listing.read(first).name == Listing.read(second).name == SHARED
    root = str(first.root)
    expected = AgentOnboardService(first.root).build_handoff(
        ids["project"], cli_argv=installed_cli_argv(root, root), selected_team=True, selected_slot=first.slot)
    assert expected["binding_identity"].startswith("team-personal:")
    record("preview_target", digest(expected["binding_identity"]))

    def binding_b():
        assert bindings.clone_path(b, registered=True) == bound
        info = AgentOnboardService(second.root).onboard(project_id=second.project_id)
        assert info["read_only"] and info["zero_orders"] is True and not info["conflicts"]
        project = info["project"]
        assert project["project_id"] == second.project_id and project["managed_git"]
        assert Path(project["project_root"]).samefile(b) and project["source"] == "personal-workspace"
        assert project["binding_identity"].startswith("personal:")
        return digest(project["binding_identity"])

    original_b = binding_b()
    record("binding_b", original_b)
    store = ContinuityBackupService(a)
    other = ContinuityBackupService(b)
    assert store.db_path.is_relative_to(first.slot) and other.db_path.is_relative_to(second.slot)
    run_item, = store.list_runs(ids["work"], include_terminal=True)
    assert run_item.run_id == ids["run"]
    worktree = Path(run_item.worktree_path)
    assert worktree.is_relative_to(first.slot)
    assert store.get_mission(ids["mission"]).root_work_id == ids["work"]
    assert store.latest_checkpoint(ids["run"]).checkpoint_id == ids["park_checkpoint"]

    def snapshot(key):
        stage(key)
        stamp = files(a, b, worktree)
        record(key, stamp)
        a_chain, a_tables, lineage, bound = audit_ledger(store, ids)
        b_chain, b_tables, _, _ = audit_ledger(other, None)
        journal_hash = audit_slots(((store, first), (other, second)), bound, _DDL)
        record("chg_" + key, journal_hash)
        ledger = digest([a_chain, b_chain])
        tables = digest([a_tables, b_tables])
        record("ledger_" + key, ledger)
        record("tables_" + key, tables)
        record("lineage_" + key, lineage)
        record("count_a_" + key, len(a_tables))
        record("count_b_" + key, len(b_tables))  # 0 only on confirmed absence
        for side, project in (("a", first), ("b", second)):
            locks, journal = runtime_counts(project.slot)
            record("locks_" + side + "_" + key, locks)
            record("studio_" + side + "_" + key, journal)
        log = ROOT / "u/auto-pm/launcher/startup.log"
        record("log_" + key, log.stat().st_size if log.exists() else -1)
        return stamp, ledger, tables, lineage, journal_hash

    before = snapshot("before")
    stage("launch")
    launcher = subprocess.Popen([GUI])
    try:
        def native(action):
            call(action, [ROOT / "observe.exe", action, ids["project"], second.project_id, str(first.folder),
                          str(launcher.pid), bound["folder"]], 180)

        native("current_b")
        record("picker", int((ROOT / "picker-code").read_text()))
        native("preview_copy")
        stage("clipboard")
        clip = (ROOT / "clip").read_text(encoding="utf-8-sig")
        assert clip == expected["clipboard_text"] and second.project_id not in clip
        _, copied = [json.loads(line) for line in clip.splitlines() if line.startswith("[")]
        assert copied == expected["command"] and copied[-2:] == ["--team-handoff", "--json"]
        assert Path(copied[0]).samefile(PYTHON) and Path(copied[5]).samefile(KIT / "trial_cli.py")
        assert copied[10:14] == ["agent", "onboard", "--project-id", ids["project"]]
        record("clipboard_owner", 1)  # Native phase 25 requires the same process and a changed sequence.
        record("copied_binding", digest(expected["binding_identity"]))
        same_b = binding_b()
        record("preview_current", same_b)
        assert original_b == same_b
        assert snapshot("preview_snapshot") == before
        native("enter_a")
        native("wizard")
        data = json.loads(call("json", copied))
        text = call("report", [*copied[:-1], "--report"]).decode("utf-8")
        stage("compare")
        compare(data, text, ids, expected, first.folder, second.project_id)
        assert snapshot("after") == before
        native("close")
        status = launcher.wait(timeout=20)
        record("launcher", status)
        record("gui", int((ROOT / "gui-code").read_text()))
        assert status == 0 and snapshot("closed") == before
    finally:
        if launcher.poll() is None:
            record("unfinished_launcher", 1)
    stage("done")
    record("completed", 1)


if __name__ == "__main__":
    if not __debug__ or os.environ.get("QA1415_GROUPED") != "1" or os.name != "nt":
        sys.exit(125)
    try:
        run()
    except Exception as exc:
        tb = exc.__traceback__
        while tb.tb_next and tb.tb_next.tb_frame.f_code.co_filename == __file__:
            tb = tb.tb_next
        record("failure_line", tb.tb_lineno)
        if isinstance(exc, subprocess.CalledProcessError):
            record("failed_exit", exc.returncode)
        record("failure_type", {AssertionError: 1, subprocess.CalledProcessError: 2,
                                subprocess.TimeoutExpired: 3, ValueError: 4, OSError: 5}.get(type(exc), 9))
        sys.exit(1)
