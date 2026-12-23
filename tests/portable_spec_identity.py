"""Probe the unpacked kit through its own trial_cli.py, outside the source tree."""

import hashlib
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import sysconfig
import tempfile
from importlib import metadata
from pathlib import Path
from zipfile import ZipFile

import auto_pm
from auto_pm.application.core import spec_candidate

TESTS = Path(__file__).resolve().parent


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def verify(bundle: Path, evidence: Path, head: str, scratch: Path) -> None:
    assert re.fullmatch("[0-9a-f]{40}", head)
    runtime = bundle / "runtime"
    assert Path(sys.prefix).resolve() == runtime
    executable = Path(sys.executable).relative_to(bundle)
    site = Path(sysconfig.get_path("purelib")).resolve()
    assert site.is_relative_to(runtime)
    if os.name == "nt":
        assert site == runtime / "Lib/site-packages" and executable == Path("runtime/python.exe")
    assert Path(auto_pm.__file__).resolve() == site / "auto_pm/__init__.py"
    assert (
        Path(spec_candidate.__file__).resolve()
        == site / "auto_pm/application/core/spec_candidate.py"
    )
    dist = metadata.distribution("auto-pm")
    build = json.loads((bundle / "build.json").read_bytes())
    accepted = json.loads((evidence.parent / "wheel-acceptance.json").read_bytes())
    assert (
        dist.name == "auto-pm" and dist.version == auto_pm.__version__ == build["product_version"]
    )
    assert build["packaging_commit"] == head
    (wheel,) = (bundle / "wheel").glob("*.whl")
    assert wheel.name == build["wheel"]
    assert sha(wheel.read_bytes()) == build["wheel_sha256"] == accepted["wheel_sha256"]
    rel = f"auto_pm-{dist.version}.dist-info/extra_metadata/product.json"
    identity = site / rel
    original = identity.read_bytes()
    assert json.loads(original) == {
        "product": "SW008-Cockpit",
        "version": dist.version,
        "commit": head,
    }
    with ZipFile(wheel) as archive:
        for name in (rel, "auto_pm/__init__.py", "auto_pm/application/core/spec_candidate.py"):
            assert archive.read(name) == (site / name).read_bytes()
    launcher = (bundle / "trial_cli.py").read_bytes()
    assert launcher == (TESTS.parent / "packaging/windows/trial_cli.py").read_bytes()

    # Reuse the installed-wheel gate's synthetic setup and its file/mtime comparison.
    helpers = runpy.run_path(str(TESTS / "protection/installed_spec_identity.py"))
    root = scratch / "case"
    root.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("AUTO_PM_", "GIT_"))}
    for key in (
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
    ):
        env[key] = str(root / "home")
    flags = ["-I", "-B", "-X", "utf8"]
    fixture = TESTS / "unit_portable/test_spec_candidate.py"
    pid, pin = json.loads(
        subprocess.check_output(
            [sys.executable, *flags, "-c", helpers["SETUP"], str(fixture), head],
            cwd=root,
            env=env,
            timeout=30,
        )
    )
    candidate = root / "v1"
    raw = (candidate / "manifest.json").read_bytes()
    assert sha(raw) == pin
    manifest = json.loads(raw)
    assert manifest["target"] == {
        "product": "SW008-Cockpit",
        "version": "v" + dist.version,
        "commit": head,
    }
    # Keep even the abbreviated SHA identical. Only the requested commit differs.
    wrong = head[:-1] + ("1" if head[-1] == "0" else "0")
    manifest["target"]["commit"] = wrong
    other = json.dumps(manifest, sort_keys=True).encode()
    shutil.copytree(candidate, root / "wrong")
    (root / "wrong/manifest.json").write_bytes(other)
    preference = root / "home/auto-pm/spec-vault.txt"
    assert Path(preference.read_text(encoding="utf-8")) == root / "bound"
    source_id = sha(os.fsencode(os.path.normcase(str(root / "bound"))))[:16]
    before = helpers["state"](root)
    rows = []
    for case, target, expected in (
        ("matching", head, "passed"),
        ("wrong_commit", wrong, "target_mismatch"),
        ("missing_identity", head, "unverified"),
    ):
        kit = bundle
        if case == "missing_identity":
            # Never mutate the extracted delivery or the wheel. Omit exactly one file.
            kit = scratch / "missing"
            shutil.copytree(
                bundle,
                kit,
                ignore=lambda path, _: [identity.name] if Path(path) == identity.parent else [],
            )
            assert not (kit / identity.relative_to(bundle)).exists()
            assert (kit / "trial_cli.py").read_bytes() == launcher
        directory, digest = (candidate, pin) if target == head else (root / "wrong", sha(other))
        (evidence / f"spec-{case}.manifest.json").write_bytes(
            (directory / "manifest.json").read_bytes()
        )
        command = [
            str(kit / executable),
            *flags,
            str(kit / "trial_cli.py"),
            "-w",
            str(root / "workspace"),
            "project",
            "snapshot",
            pid,
            "--dry-run",
            "--json",
            "--candidate-dir",
            str(directory),
            "--expected-manifest-sha256",
            digest,
        ]
        result = subprocess.run(command, cwd=root, env=env, capture_output=True, timeout=60)
        (evidence / f"spec-{case}.stdout").write_bytes(result.stdout)
        after = helpers["state"](root)
        report = json.loads(result.stdout)
        assert before == after and identity.read_bytes() == original
        assert result.returncode == (0 if case == "matching" else 1)
        assert report["status"] == expected and report["project_id"] == pid
        assert report["target_status"] == ("verified" if case == "matching" else expected)
        assert report["source_id"] == source_id and report["manifest_sha256"] == digest
        assert report["product_version"] == "v" + dist.version
        assert report["content_status"] == report["project_status"] == "verified"
        assert report["dry_run"] and not report["updated"] and not report["adoption_allowed"]
        assert report["approval_status"] == "not_granted"
        rows.append(
            {
                "case": case,
                "target": target,
                "exit": result.returncode,
                "status": report["status"],
                "stdout_sha256": sha(result.stdout),
                "manifest_sha256": digest,
                "before": sha(json.dumps(before, sort_keys=True).encode()),
                "after": sha(json.dumps(after, sort_keys=True).encode()),
            }
        )
    assert sha(wheel.read_bytes()) == build["wheel_sha256"]
    receipt = {
        "commit": head,
        "version": dist.version,
        "wheel_sha256": build["wheel_sha256"],
        "site": site.relative_to(bundle).as_posix(),
        "identity_sha256": sha(original),
        "trial_cli_sha256": sha(launcher),
        "source_id": source_id,
        "project_id": pid,
        "preference_sha256": sha(preference.read_bytes()),
        "cases": rows,
    }
    (evidence / "spec-identity.json").write_text(json.dumps(receipt, indent=2), encoding="utf-8")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        verify(
            Path(sys.argv[1]).resolve(),
            Path(sys.argv[2]).resolve(),
            sys.argv[3],
            Path(temp).resolve(),
        )
