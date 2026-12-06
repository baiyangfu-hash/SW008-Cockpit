"""Characterize the normal single-user installation on a fresh disposable repository."""
import hashlib
import json
import os
import platform
import shlex
import stat
import subprocess
from pathlib import Path
from zipfile import ZipFile

from auto_pm.infrastructure import git_hook_install as installer

CANDIDATE = "8955472db7f17f81d407be7a74897f15b5ca06ee"
TREE = "440b492028ec77809409ae2626c07724237dbf6d"
WHEEL_SHA = "1e9167840b79a497f6207967b63fb46fb93758ff43695a7ef40c68b3875a209e"
MODULE = "auto_pm/infrastructure/git_hook_install.py"


def digest(content):
    return hashlib.sha256(content).hexdigest()


def ownership(project, paths):
    if os.name != "nt":
        records = {}
        for relative in paths:
            info = (project / relative).stat()
            records[relative] = dict(uid=info.st_uid, gid=info.st_gid, mode=oct(stat.S_IMODE(info.st_mode)))
        return dict(effective_uid=os.geteuid(), effective_gid=os.getegid(), paths=records)

    import win32api
    import win32con
    import win32security as security

    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    try:
        sid, _ = security.GetTokenInformation(token, security.TokenUser)
        subject = security.ConvertSidToStringSid(sid)
    finally:
        token.Close()
    records = {}
    fields = security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION
    for relative in paths:
        descriptor = security.GetNamedSecurityInfo(
            str(project / relative), security.SE_FILE_OBJECT, fields,
        )
        owner = security.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner())
        sddl = security.ConvertSecurityDescriptorToStringSecurityDescriptor(descriptor, 1, fields)
        assert owner.startswith("S-") and "D:" in sddl
        records[relative] = dict(owner_sid=owner, sddl=sddl)
    return dict(subject_sid=subject, paths=records)


def test_new_default_pair_has_no_separate_publisher(tmp_path, monkeypatch):
    wheel = Path(os.environ["H04_WHEEL"])
    assert digest(wheel.read_bytes()) == WHEEL_SHA
    binding = json.loads(wheel.with_name("binding.json").read_text(encoding="utf-8-sig"))
    assert (binding["head"], binding["tree"], binding["wheel"], binding["run"]) == (
        CANDIDATE, TREE, WHEEL_SHA, "47638616364",
    )
    with ZipFile(wheel) as archive:
        writer = archive.read(MODULE)
    # Ensure that the imported generator comes from the frozen wheel.
    assert Path(installer.__file__).read_bytes() == writer

    evidence = Path(os.environ["H04_EVIDENCE"])
    originals = evidence / "originals"
    originals.mkdir(parents=True)
    project = tmp_path / "project"
    template = tmp_path / "empty-template"
    project.mkdir()
    template.mkdir()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "unused-global-config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=project, text=True, timeout=30).strip()

    git("init", "-q", "--template=" + str(template))
    git("-c", "user.name=Synthetic", "-c", "user.email=fixture@example.invalid",
        "commit", "--allow-empty", "-qm", "Synthetic initial state")
    commit = git("rev-parse", "HEAD")
    directory = installer.project_hooks_directory(project)
    launcher = shlex.join(installer.hook_launcher_argv())
    scripts = installer.workspace_hook_scripts(launcher)
    assert set(scripts) == {"pre-commit", "commit-msg"}
    assert not any((directory / name).exists() for name in scripts)
    assert installer.install_owned_hooks(directory, scripts)
    for name, expected in scripts.items():
        installed = (directory / name).read_bytes()
        assert installed == expected
        (originals / name).write_bytes(installed)

    paths = [".", ".git", ".git/config", ".git/hooks", ".git/hooks/pre-commit", ".git/hooks/commit-msg"]
    permissions = ownership(project, paths)
    assert set(permissions["paths"]) == set(paths)
    for name in scripts:
        assert (originals / name).read_bytes() == (directory / name).read_bytes()
    assert git("rev-parse", "HEAD") == commit
    receipt = dict(
        candidate=CANDIDATE, tree=TREE, wheel_sha256=WHEEL_SHA, generator=MODULE,
        generator_sha256=digest(writer), launcher=launcher, os=platform.platform(),
        diagnostic_commit=os.environ.get("GITHUB_SHA"), git_version=git("--version"),
        synthetic_commit_before_install=commit, entry_sha256={n: digest(b) for n, b in scripts.items()},
        ownership=permissions, result="MANUAL_ONLY",
        reason="One OS subject created the Git commit and published both entries in the active Git directory.",
        generation_store_and_recovery_receipt="Not provisioned by this default installation",
        two_phase_generation_check="NOT_RUN", interrupted_publication_recovery="NOT_RUN",
    )
    (evidence / "evidence.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")
