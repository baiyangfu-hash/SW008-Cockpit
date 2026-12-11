"""Isolated design experiment. No product approval, journal or hook writes."""
import hashlib
import json
import os
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from auto_pm.infrastructure.git_hook_install import HookInstallError, project_hooks_directory

NAMES = ("pre-commit", "commit-msg")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def material(version, name):
    return f"simulation only/{version}/{name}".encode()


def hashes(version):
    return {name: sha(material(version, name)) for name in NAMES}


def card():
    return dict(purpose="SIM-H02", challenge="sample-1", owner_key="fixture-owner",
                control_root="root-A", project_id="project-A", project_path="root-A/project",
                repair_event="event-1", repair_snapshot="snapshot-A", hooks_path="path-A",
                original=hashes("original"), target=hashes("target"))


def fingerprint(subject):
    return sha(json.dumps(subject, sort_keys=True, separators=(",", ":")).encode())


class FakeOwnerDesk:
    """One outstanding synthetic challenge. No product-compatible credentials."""

    def __init__(self):
        self.pending = None

    def confirm(self, subject):
        self.pending = fingerprint(subject)
        return "SIMULATION-ONLY/" + self.pending

    def consume(self, ticket, current):
        expected = fingerprint(current)
        if self.pending != expected or ticket != "SIMULATION-ONLY/" + expected:
            return False
        self.pending = None
        return True


@pytest.mark.parametrize("field", list(card()))
def test_signed_scope_drift_refused(field):
    original = card()
    desk = FakeOwnerDesk()
    ticket = desk.confirm(original)
    changed = deepcopy(original)
    if field in ("original", "target"):
        changed[field][NAMES[1]] = sha(b"other bytes")
    else:
        changed[field] += "-changed"
    assert not desk.consume(ticket, changed)


def test_superseded_and_consumed_card_refused():
    desk = FakeOwnerDesk()
    old = card()
    old_ticket = desk.confirm(old)
    fresh = dict(old, challenge="sample-2")
    ticket = desk.confirm(fresh)
    assert not desk.consume(old_ticket, old)
    assert not desk.consume(old_ticket, fresh)
    assert desk.consume(ticket, fresh)
    assert not desk.consume(ticket, fresh)


def test_effective_global_team_path_overrides_intact_local_originals(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.upper().startswith("GIT_"):
            monkeypatch.delenv(key)
    home = tmp_path / "fake-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / "xdg"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(home / ".gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    project = tmp_path / "project"
    project.mkdir()

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=project, text=True).strip()

    git("init", "-q")
    local = project_hooks_directory(project)
    team = tmp_path / "team hooks"
    team.mkdir()
    files = {}
    for directory, version in ((local, "original"), (team, "team")):
        for name in NAMES:
            path = directory / name
            files[path] = material(version, name)
            path.write_bytes(files[path])
    config = project / ".git/config"
    files[config] = config.read_bytes()
    git("config", "--global", "core.hooksPath", team.as_posix())
    assert git("config", "--show-scope", "--get", "core.hooksPath").split(None, 1)[0] == "global"
    assert Path(git("rev-parse", "--path-format=absolute", "--git-path", "hooks")).resolve() == team.resolve()
    with pytest.raises(HookInstallError, match="core.hooksPath"):
        project_hooks_directory(project)
    assert {p: p.read_bytes() for p in files} == files


def reopen(directory):
    observed = {name: sha((directory / name).read_bytes()) for name in NAMES}
    if observed == hashes("original"):
        return "originals-intact"
    if observed == hashes("target"):
        return "targets-visible-confirmation-pending"
    return "manual-stop"


@pytest.mark.parametrize(("count", "decision"), [
    (0, "originals-intact"), (1, "manual-stop"), (2, "targets-visible-confirmation-pending")
])
def test_process_exit_between_file_replacements(tmp_path, count, decision):
    # Ordinary non-executable files, outside Git. An independent parent reads after exit.
    for name in NAMES:
        (tmp_path / name).write_bytes(material("original", name))
        (tmp_path / (name + ".stage")).write_bytes(material("target", name))
    worker = """
import os, sys
for name in sys.argv[1:]:
    os.replace(name + '.stage', name)
os._exit(47)
"""
    result = subprocess.run([sys.executable, "-I", "-c", worker, *NAMES[:count]], cwd=tmp_path)
    assert result.returncode == 47
    for index, name in enumerate(NAMES):
        assert (tmp_path / name).read_bytes() == material("target" if index < count else "original", name)
    assert reopen(tmp_path) == decision
    assert reopen(tmp_path) == decision
