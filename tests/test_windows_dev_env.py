"""The Windows dev environment contract, with disposable fixtures on any host."""

import copy
import importlib
import json
import os
import runpy
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zipfile import ZipFile

import pytest


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "scripts"))
    return importlib.import_module("windows_dev_env")


def test_twice_reuses_managed_venv(env: Any, tmp_path: Path) -> None:
    first = env._venv(tmp_path, create=True)
    config = first.parent.parent / "pyvenv.cfg"
    before = config.stat().st_mtime_ns, first.stat().st_mtime_ns
    assert env._venv(tmp_path, create=True) == first
    assert env._venv(tmp_path, create=False) == first
    assert (config.stat().st_mtime_ns, first.stat().st_mtime_ns) == before


def test_refuses_existing_unmanaged_venv(env: Any, tmp_path: Path) -> None:
    existing = tmp_path / env.VENV_NAME
    existing.mkdir()
    config = existing / "pyvenv.cfg"
    config.write_text("existing user environment", encoding="utf-8")
    with pytest.raises(env.DevEnvError, match="属于其他用途"):
        env._venv(tmp_path, create=True)
    assert config.read_text(encoding="utf-8") == "existing user environment"
    assert sorted(p.name for p in existing.iterdir()) == ["pyvenv.cfg"]


def test_lookalike_git_is_refused(env: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    launcher = tmp_path / "git.exe"
    launcher.touch()
    monkeypatch.setattr(env, "_run", lambda *_args, **_kwargs: "git version 2.56.1")
    with pytest.raises(env.DevEnvError, match="Git for Windows"):
        env._git(tmp_path, launcher, None)


def test_reuses_the_packaging_pin(env: Any) -> None:
    mingit = importlib.import_module("windows_dev_mingit")
    pin = mingit.read_pin(env.ROOT)
    assert pin.url.endswith("/v" + pin.version + "/" + pin.filename)
    assert len(pin.sha256) == 64


def test_prepares_and_rechecks_mingit_offline(env: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mingit = importlib.import_module("windows_dev_mingit")
    original = tmp_path / "MinGit-fixture.zip"
    with ZipFile(original, "w") as archive:
        archive.writestr("cmd/git.exe", b"synthetic launcher")
        archive.writestr("ucrt64/bin/git.exe", b"synthetic core")
        archive.writestr("usr/bin/sh.exe", b"synthetic shell")
    pin = mingit.MinGitPin("https://unused.invalid", original.name, "2.56.1.windows.2",
                           mingit.file_sha256(original))
    monkeypatch.setattr(mingit, "read_pin", lambda _root: pin)

    def no_download(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("cached/local MinGit must never be downloaded")

    monkeypatch.setattr(mingit, "urlopen", no_download)
    with pytest.raises(env.DevEnvError, match="尚未准备"):
        mingit.prepare_mingit(tmp_path, create=False)
    assert not (tmp_path / mingit.CACHE_NAME).exists()
    invalid = tmp_path / "invalid.zip"
    invalid.write_bytes(b"not the pinned ZIP")
    with pytest.raises(env.DevEnvError, match="SHA-256"):
        mingit.prepare_mingit(tmp_path, create=True, local_archive=invalid)
    assert not tuple((tmp_path / mingit.CACHE_NAME).iterdir())
    git, adopted_pin = mingit.prepare_mingit(tmp_path, create=True, local_archive=original)
    assert adopted_pin == pin
    assert git.read_bytes() == b"synthetic launcher"
    snapshot = git.stat().st_mtime_ns
    assert mingit.prepare_mingit(tmp_path, create=True) == (git, pin)
    assert mingit.prepare_mingit(tmp_path, create=False) == (git, pin)
    assert git.stat().st_mtime_ns == snapshot
    shell = git.parents[1] / "usr/bin/sh.exe"
    shell.write_bytes(b"changed")
    with pytest.raises(env.DevEnvError, match="与已验证的 ZIP 不符"):
        mingit.prepare_mingit(tmp_path, create=False)


def test_hook_smoke_exercises_real_git_in_a_disposable_worktree(env: Any, tmp_path: Path) -> None:
    git = shutil.which("git")
    assert git is not None
    assert not list(tmp_path.iterdir())
    env._git_hook_smoke(tmp_path, {
        "path": git, "exec_path": subprocess.check_output([git, "--exec-path"], text=True).strip(),
    })
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("flags", [0x00000008, 0x00000080, 0x00000088])
def test_volume_requires_both_acl_and_reparse_points(
    env: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: int,
) -> None:
    def volume_path(_path: str, result: Any, _size: int) -> bool:
        result.value = "C:\\"
        return True

    def volume_info(*args: Any) -> bool:
        args[5]._obj.value = flags
        args[6].value = "NTFS"
        return True

    kernel = SimpleNamespace(GetVolumePathNameW=volume_path, GetVolumeInformationW=volume_info)
    monkeypatch.setattr(env.ctypes, "WinDLL", lambda *_args, **_kwargs: kernel, raising=False)
    if flags == 0x00000088:
        assert env._windows_capabilities(tmp_path) == {"filesystem": "NTFS"}
    else:
        with pytest.raises(env.DevEnvError, match="缺少持久 ACL 或重分析点"):
            env._windows_capabilities(tmp_path)


@pytest.mark.parametrize("installed", [{}, {"PySide6": "6.9.0"}, {"PySide6": "6.11.1", "unlocked": "1"}])
def test_dependency_missing_wrong_or_unlocked_is_refused(env: Any, installed: dict[str, str]) -> None:
    with pytest.raises(env.DevEnvError, match="不一致"):
        env._check_dependencies(installed, {"pyside6": "6.11.1"}, ["PySide6>=6.8"])
    env._check_dependencies({"PySide6": "6.11.1"}, {"pyside6": "6.11.1"}, ["PySide6>=6.8"])


@pytest.fixture
def report(env: Any) -> dict[str, Any]:
    git = shutil.which("git")
    assert git is not None
    exe = Path(git).resolve()
    git_exec = subprocess.check_output([git, "--exec-path"], text=True).strip()
    digest = env._digest(exe)
    return {
        "checkout_clean": True,
        "revision": "a" * 40,
        "python": {"version": "3.12.10", "platform": "win-amd64", "runtime_sha256": "python"},
        "git": {"path": str(exe), "exec_path": git_exec, "core_path": str(exe), "version": "2.56.1.windows.2",
                "launcher_sha256": digest, "core_sha256": digest},
        "qt": {"qt": "6.11.1"},
        "windows_capabilities": {"filesystem": "NTFS"},
        "dependency_lock_sha256": "lock",
        "packages": {"PySide6": "6.11.1"},
        "packaging": {"csc_sha256": "csc"},
        "diagnostics": {"runner_image": "20261207.335.1", "os": "Windows"},
    }


@pytest.mark.parametrize("drift", [
    None, "git", "git_version", "git_resolution", "git_hash_on_launch",
    "python", "packages", "windows_capabilities", "packaging",
])
def test_verify_runs_real_pytest_only_for_equivalent_evidence(
    env: Any, report: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drift: str | None,
) -> None:
    reference = tmp_path / "reference.json"
    if drift == "git_hash_on_launch":
        report["git"]["launcher_sha256"] = "not the actual executable"
    reference.write_text(json.dumps(report), encoding="utf-8")
    observed = copy.deepcopy(report)
    observed["diagnostics"]["runner_image"] = "20261129.326.1"
    if drift == "git":
        observed["git"]["core_sha256"] = "other Git"
    elif drift == "git_version":
        observed["git"]["version"] = "2.56.1.windows.1"
    elif drift == "git_resolution":
        observed["git"]["exec_path"] = str(tmp_path / "unexpected Git runtime")
    elif drift is not None and drift != "git_hash_on_launch":
        observed[drift] = {}
    monkeypatch.setattr(env, "ROOT", tmp_path)
    monkeypatch.setattr(env, "venv_python_path", lambda _venv: Path(sys.executable))
    monkeypatch.setattr(env, "_environment", lambda *_args, **_kwargs: observed)
    test = tmp_path / "test_probe.py"
    test.write_text(
        "import os, shutil\n"
        "from pathlib import Path\n\n"
        "def test_executed():\n"
        f"    assert Path(shutil.which('git')).resolve() == Path({report['git']['path']!r})\n"
        "    assert os.environ['NoDefaultCurrentDirectoryInExePath'] == '1'\n"
        "    Path(__file__).with_name('completed').write_text('real pytest')\n",
        encoding="utf-8",
    )
    parent_path = os.environ["PATH"]
    command = ["verify", "--against", str(reference), "--pytest", str(test)]
    assert env.main(command) == (0 if drift is None else 1)
    assert (tmp_path / "completed").exists() is (drift is None)
    assert os.environ["PATH"] == parent_path


@pytest.mark.parametrize("fallback_git", [False, True])
def test_protection_process_ignores_only_host_image(
    env: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fallback_git: bool,
) -> None:
    gate = runpy.run_path(str(env.ROOT / "tests/protection/gate.py"))
    discovered = shutil.which("git")
    assert discovered is not None
    launcher = Path(discovered).resolve()
    digest = env._digest(launcher)
    selected = {
        "path": str(launcher),
        "exec_path": subprocess.check_output([launcher, "--exec-path"], text=True).strip(),
        "version": subprocess.check_output([launcher, "--version"], text=True).strip(),
        "core_path": str(launcher),
        "archive_sha256": "a" * 64,
        "launcher_sha256": digest,
        "core_sha256": digest,
    }
    # Exercise the normal clean observer child with a real Git and pytest on this host.
    # The MinGit archive pin and Windows runner allocation are not simulated as acceptance.
    child_env = env.git_process_environment(dict(os.environ), launcher.parent)
    frozen = tmp_path / "freeze" / "evidence"

    def run_group(mode: str, image: str, git: dict[str, str]) -> tuple[Path, Path]:
        cwd = tmp_path / mode
        evidence = cwd / "evidence"
        evidence.mkdir(parents=True)
        suite = cwd / "project-data-tests"
        suite.mkdir()
        test = suite / "test_m1_hooks.py"
        test.write_text(
            "import multiprocessing\n"
            "import sys\n"
            "from pathlib import Path\n"
            "def test_executed():\n"
            f"    checkout = Path({str(env.ROOT)!r})\n"
            "    assert all(not Path(entry).resolve().is_relative_to(checkout) for entry in sys.path if entry)\n"
            "    child = multiprocessing.get_context('spawn').Process(target=print, args=('spawn ok',))\n"
            "    child.start()\n"
            "    child.join(10)\n"
            "    if child.is_alive():\n"
            "        child.terminate()\n"
            "        child.join()\n"
            "    assert child.exitcode == 0\n"
            "    Path('case-ran').write_text('actual pytest', encoding='utf-8')\n",
            encoding="utf-8",
        )
        (suite / "test_m2b_desk.py").write_text(
            "def test_other_group():\n    assert False, 'other group must not run here'\n", encoding="utf-8",
        )
        monkeypatch.setenv("RUNNER_NAME", mode)
        monkeypatch.setenv("ImageVersion", image)
        environment = gate["record_environment"](evidence, [{"name": "pytest", "version": pytest.__version__}], selected)

        def installed(*args: str, **kwargs: Any) -> None:
            subprocess.run([sys.executable, "-I", "-B", *args], cwd=cwd, env=child_env, check=True, **kwargs)

        gate["observe"](installed, mode, frozen, evidence, suite, environment, git,
                        env.GIT_PROCESS_PROBE, time.time())
        return cwd, evidence

    freeze_cwd, _ = run_group("freeze", "prior-image", selected)
    ids = gate["read"](frozen / "collection.json")
    gate["write"](frozen / "manifest.json", {"collection": ids, "groups": gate["assign"](ids)})
    assert not (freeze_cwd / "case-ran").exists()
    if fallback_git:
        cwd = tmp_path / "workspace"
        with pytest.raises(subprocess.CalledProcessError):
            run_group("workspace", "next-image", {**selected, "path": str(cwd / "expected" / launcher.name)})
        evidence = cwd / "evidence"
        assert "did not resolve the verified Git launcher" in (evidence / "pytest.log").read_text(encoding="utf-8")
        assert not (evidence / "git-process.json").exists()
        assert not (cwd / "case-ran").exists()
    else:
        cwd, evidence = run_group("workspace", "next-image", selected)
        assert (cwd / "case-ran").read_text(encoding="utf-8") == "actual pytest"
        assert gate["read"](frozen / "runner-image.json") != gate["read"](evidence / "runner-image.json")
