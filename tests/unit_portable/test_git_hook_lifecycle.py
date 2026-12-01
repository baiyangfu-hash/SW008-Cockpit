from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import pytest

from auto_pm.infrastructure import git_hook_lifecycle as lifecycle


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    root = tmp_path / "合成 工程"
    subprocess.run(["git", "init", "--quiet", str(root)], check=True)
    return root


@pytest.mark.parametrize("scope", ["project", "workspace"])
def test_legacy_hook_install_and_repeated_removal(repository: Path, scope: lifecycle.Scope) -> None:
    result = lifecycle.install_hooks(repository, scope=scope)
    expected = (
        {"pre-commit": "2a5b44ceb37c73eed52b72045b0eb08e51c8d6d510f0013d992b8cfdce6b3779"}
        if scope == "project"
        else {
            "pre-commit": "810e675ac271e7cc8c963db17810e375ecb0b170b2d6cafe1988e8654373fdee",
            "commit-msg": "962db6a6fefc9110c17e5dd131a4a13e511fd584aedede8ca9454f9b972eb1d8",
        }
    )
    assert result["success"], result
    assert set(result["active_hooks"]) == set(expected)
    for name, digest in expected.items():
        assert hashlib.sha256((repository / ".git/hooks" / name).read_bytes()).hexdigest() == digest
    assert lifecycle.install_hooks(repository, scope=scope) == result
    assert (
        lifecycle.disable_hooks(
            repository, scope="project" if scope == "workspace" else "workspace"
        )
        == result
    )

    for _ in range(2):
        status = lifecycle.disable_hooks(repository, scope=scope)
        assert status["success"] and not status["active_hooks"]
        assert all(value == "absent" for value in status["hooks"].values())


def test_install_collision_and_modified_hook_preservation(repository: Path) -> None:
    hooks = repository / ".git/hooks"
    user = b"#!/bin/sh\n# auto-pm pre-commit and user's checks\nexit 0\n"
    (hooks / "commit-msg").write_bytes(user)
    assert not lifecycle.install_hooks(repository, scope="workspace")["success"]
    assert not (hooks / "pre-commit").exists()
    assert lifecycle.install_hooks(repository, scope="project")["success"]
    modified = (hooks / "pre-commit").read_bytes() + b"# user's customization\n"
    (hooks / "pre-commit").write_bytes(modified)
    assert not lifecycle.install_hooks(repository, scope="project")["success"]
    result = lifecycle.disable_hooks(repository)
    assert result["hooks"] == {"pre-commit": "foreign", "commit-msg": "foreign"}
    assert (hooks / "pre-commit").read_bytes() == modified
    assert (hooks / "commit-msg").read_bytes() == user


def test_non_git_and_custom_location_are_preserved(tmp_path: Path, repository: Path) -> None:
    empty = tmp_path / "普通工程"
    empty.mkdir()
    assert lifecycle.disable_hooks(empty)["success"]
    assert not lifecycle.install_hooks(empty, scope="project")["success"]
    assert not list(empty.iterdir())

    custom = tmp_path / "共享目录"
    custom.mkdir()
    hook = custom / "pre-commit"
    hook.write_text("# user's check", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repository), "config", "core.hooksPath", str(custom)], check=True
    )
    assert lifecycle.inspect_hooks(repository)["custom_hooks_path"] == str(custom)
    assert not lifecycle.install_hooks(repository, scope="workspace")["success"]
    assert not lifecycle.disable_hooks(repository)["success"]
    assert hook.read_text() == "# user's check"
    assert not (repository / ".git/hooks/pre-commit").exists()


def test_linked_hook_preserved(tmp_path: Path, repository: Path) -> None:
    target = tmp_path / "user-hook"
    target.write_bytes(b"#!/bin/sh\n")
    hook = repository / ".git/hooks/pre-commit"
    try:
        hook.symlink_to(target)
    except OSError as error:
        pytest.skip(f"symlinks unavailable: {error}")
    assert lifecycle.inspect_hooks(repository)["hooks"]["pre-commit"] == "linked"
    assert not lifecycle.install_hooks(repository, scope="project")["success"]
    assert lifecycle.disable_hooks(repository)["success"]
    assert hook.is_symlink() and target.read_bytes() == b"#!/bin/sh\n"


def test_failed_second_publication_removes_only_files_created_by_this_install(
    monkeypatch: pytest.MonkeyPatch,
    repository: Path,
) -> None:
    publish = lifecycle._publish_hook

    def fail_second(path: Path, content: bytes) -> None:
        if path.name == "commit-msg":
            raise PermissionError("synthetic write refusal")
        publish(path, content)

    monkeypatch.setattr(lifecycle, "_publish_hook", fail_second)
    result = lifecycle.install_hooks(repository, scope="workspace")
    assert not result["success"] and "synthetic write refusal" in result["message"]
    assert result["hooks"] == {"pre-commit": "absent", "commit-msg": "absent"}
    monkeypatch.setattr(lifecycle, "_publish_hook", publish)
    assert lifecycle.install_hooks(repository, scope="workspace")["success"]
