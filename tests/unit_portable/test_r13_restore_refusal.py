"""Exercise the installed CLI and Python service on disposable originals and a local-only Git transport."""

import gzip
import hashlib
import json
import os
import shlex
import subprocess
import sys
import sysconfig
from pathlib import Path

from auto_pm.contracts.pm_facade import PlanningDraft, PmIntent
from auto_pm.infrastructure.continuity_backup import ContinuityBackupError, ContinuityBackupService
from auto_pm.infrastructure.continuity_store import ContinuityStoreError
from auto_pm.infrastructure.state_backup import CONFIG_RELATIVE, PROJECT_RELATIVE, REMOTE_SUBDIR
from auto_pm.infrastructure.studio_journal import append, initial, journal, set_current_backup


def digest(data):
    return hashlib.sha256(data).hexdigest()


def inventory(root):
    result = {}
    for path in sorted(root.rglob("*")):
        key = path.relative_to(root).as_posix()
        if ".git" in path.relative_to(root).parts:
            continue
        if path.is_file():
            data = path.read_bytes()
            result[key] = {"bytes": len(data), "sha256": digest(data)}
        else:
            result[key] = "directory"
    return result


def command(*args, cwd, check=True, env=None):
    return subprocess.run(
        list(map(str, args)), cwd=cwd, capture_output=True, input="", encoding="utf-8",
        check=check, timeout=90, env=env,
    )


def console():
    if os.name == "nt":
        trial = Path(sys.executable).parent.parent / "trial_cli.py"
        if trial.is_file():
            return [sys.executable, "-I", "-B", "-X", "utf8", str(trial)]
    executable = "auto-pm.exe" if os.name == "nt" else "auto-pm"
    return [str(Path(sysconfig.get_path("scripts")) / executable)]


def isolated_env(base):
    home = base / "user"
    home.mkdir()
    return {
        **dict.fromkeys(("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "LOCALAPPDATA", "APPDATA", "XDG_DATA_HOME"), str(home)),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(home / ".gitconfig"),
        "GIT_ALLOW_PROTOCOL": "file", "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1",
    }


def observe_service(root, backup):
    # Run in a short-lived interpreter so the real service can be observed without
    # replacing SQLite, the filesystem, or the workspace resolver with mocks.
    writes = []

    def observe(event, args):
        if event == "open":
            if args[2] & (os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC):
                writes.append([event, str(args[0])])
        elif event in {"sqlite3.connect", "os.mkdir", "os.rename", "os.remove", "os.rmdir",
                       "os.link", "os.truncate", "fcntl.flock", "fcntl.lockf"}:
            writes.append([event, str(args[0])])

    sys.addaudithook(observe)
    try:
        ContinuityBackupService(root).restore(backup)
    except ContinuityStoreError as error:
        return {"error": str(error), "type": type(error).__name__, "write_or_lock_calls": writes}
    raise AssertionError("restore returned success")


def refuse(base, case):
    missing = case == "missing"
    root = base / "workspace"
    slot = root / ".auto-pm"
    backup = base / "download.db"
    backup.write_bytes(b"synthetic input")
    if case == "active":
        root.mkdir()
        command("git", "init", "-q", cwd=root)
        live = ContinuityBackupService(root)
        live.initialize("2099-01-01T00:00:00+00:00", "synthetic")
        backup, _ = live.backup()
        live.close_read_snapshot()
    elif case == "maintenance":
        root.mkdir()
        with journal(slot, write=True) as conn:
            append(conn, {"action": "synthetic fixture", "state": {**initial(), "mode": "MAINTENANCE",
                                                                   "maintenance": {"target": "ledger"}}})
        set_current_backup(slot, "1" * 64)
        for name in ("continuity.db", "continuity.db-wal", "continuity.db-shm", "continuity.db-journal",
                     "continuity.db.restoring", "ledger-established"):
            (slot / name).write_bytes(("synthetic " + name).encode())
    receipts = []
    for agent in (False, True):
        env = dict(os.environ)
        if agent:
            env["AUTO_PM_AGENT"] = "codex"
        flags = ["--yes", "--approval-evidence-ref", "user-confirmation:synthetic"] if agent else []
        before = inventory(base)
        separator = ["--"] if agent else []
        result = command(*console(), "--control-root", root, "continuity", *separator, "restore-backup", backup,
                         *flags, cwd=base, check=False, env=env)
        after = inventory(base)
        assert result.returncode == 1 and "无法安全原地恢复" in result.stderr, result
        assert result.stdout == "" and "PIN" not in result.stderr and "[y/N]" not in result.stderr
        assert after == before
        receipts.append(dict(entry="cli", flags=flags, exit=result.returncode, stderr=result.stderr,
                             before=before, after=after))
    before = inventory(base)
    observed = command(sys.executable, "-I", "-B", __file__, "--observe-service", root, backup, cwd=base)
    report = json.loads(observed.stdout)
    assert report["write_or_lock_calls"] == [], report
    if not missing:
        assert report["type"] == ContinuityBackupError.__name__ and "无法安全原地恢复" in report["error"]
    after = inventory(base)
    assert before == after and root.exists() != missing
    receipts.append(dict(entry="service", **report, before=before, after=after))
    return receipts


def retrieved_copy(base):
    root = base / "工程 'A'"
    origin = base / "synthetic repository"
    root.mkdir()
    origin.mkdir()
    for folder in (root, origin):
        command("git", "init", "-q", "-b", "main", cwd=folder)
    url = "https://example.invalid/synthetic/backup"
    command("git", "config", "--global", f"url.{origin.as_uri()}.insteadOf", url, cwd=base)
    # Restrict the transport in the global fixture config as well: the portable launcher
    # deliberately removes inherited GIT_* variables before loading the installed CLI.
    command("git", "config", "--global", "protocol.allow", "never", cwd=base)
    command("git", "config", "--global", "protocol.file.allow", "always", cwd=base)
    config = root / PROJECT_RELATIVE / CONFIG_RELATIVE
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"remote_url": url}), encoding="utf-8")
    # Deliberately different from the downloaded file: verify without a path must not pass.
    slot = root / ".auto-pm"
    slot.mkdir()
    live = slot / "continuity.db"
    live.write_bytes(b"unreadable synthetic original")
    before = digest(live.read_bytes())
    stamp = "20990101T000000Z"
    folder = origin / REMOTE_SUBDIR / stamp
    folder.mkdir(parents=True)
    seed = base / "seed"
    seed.mkdir()
    command("git", "init", "-q", cwd=seed)
    service = ContinuityBackupService(seed)
    service.initialize("2099-01-01T00:00:00+00:00", "synthetic")
    draft = PlanningDraft.from_intent(PmIntent(request_id="REQ-SYNTHETIC-RESTORE",
                                             subject_project_id="SW-2099-001", objective="Synthetic record",
                                             acceptance_criteria=("Verify downloaded copy",)))
    service.create_planning_draft(draft)
    path, report = service.backup()
    assert report.events > 0 and report.head_event_hash
    service.close_read_snapshot()
    data = path.read_bytes()
    packed = gzip.compress(data)
    archive = folder / "synthetic.db.gz"
    archive.write_bytes(packed)
    manifest = {**report.as_dict(), "schema_version": "state-backup.v1", "sanitized": True,
                "file": archive.name, "gz_sha256": digest(packed), "created_at": stamp}
    (folder / "synthetic.json").write_text(json.dumps(manifest), encoding="utf-8")
    command("git", "add", ".", cwd=origin)
    command("git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "-qm", "synthetic download record", cwd=origin)
    pulled = command(*console(), "--control-root", root, "pm", "state-backup", "pull", "--name", stamp, cwd=base)
    guidance = pulled.stdout.strip().splitlines()[-1].strip()
    assert "verify-backup" in guidance and "restore-backup" not in pulled.stdout
    if os.name == "nt":
        args = ["pwsh", "-NoProfile", "-NonInteractive", "-Command", guidance]
    else:
        args = shlex.split(guidance)
    answer = json.loads(command(*args, cwd=base).stdout)
    downloaded = slot / "backups" / "continuity" / "synthetic.db"
    assert (root / answer["path"]).resolve() == downloaded.resolve()
    assert answer["ok"] and answer["sha256"] == digest(data) == digest(downloaded.read_bytes())
    assert answer["head_event_hash"] == report.head_event_hash and before == digest(live.read_bytes())
    return dict(pull=pulled.stdout, verification=answer, live_before=before, live_after=digest(live.read_bytes()))


def run_case(case, base):
    if case == "retrieved":
        return retrieved_copy(base)
    return refuse(base, case)


def test_installed_restore_boundary(tmp_path, monkeypatch, request):
    for case in ("missing", "maintenance", "active", "retrieved"):
        base = tmp_path / case
        base.mkdir()
        with monkeypatch.context() as env:
            for key, value in isolated_env(base).items():
                env.setenv(key, value)
            request.node.user_properties.append((case, json.dumps(run_case(case, base), ensure_ascii=False)))


if __name__ == "__main__":
    if sys.argv[1] == "--observe-service":
        print(json.dumps(observe_service(Path(sys.argv[2]), Path(sys.argv[3]))))
        sys.exit(0)
    # Used by the Windows archive job, under the extracted runtime and bundled Git.
    scratch, receipt = map(Path, sys.argv[1:])
    results = {}
    for case in ("missing", "maintenance", "active", "retrieved"):
        base = scratch / case
        base.mkdir(parents=True)
        os.environ.update(isolated_env(base))
        results[case] = run_case(case, base)
    receipt.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
