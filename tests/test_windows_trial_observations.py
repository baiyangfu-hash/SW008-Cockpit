"""A fallback OCR reader may fill missing observations, but may never erase a conflict."""
import subprocess
import sys
from pathlib import Path


def inspect(directory):
    script = Path(__file__).with_name("windows_trial_observations.py")
    return subprocess.run([sys.executable, "-I", script, "visible", directory, "A", "Silver maple",
                           "Blue ocean", "Copper garden"], capture_output=True, text=True)


def test_visibility_retry_is_reserved_for_absent_text(tmp_path):
    (tmp_path / "reopen-A-accessibility.txt").write_text("QQuickItem", encoding="utf-8")
    assert inspect(tmp_path).returncode == 3
    screenshot = "reopen-A-window.png.ocr.txt"
    (tmp_path / screenshot).write_text("Silver maple", encoding="utf-8")
    result = inspect(tmp_path)
    assert result.returncode == 0 and result.stdout.strip() == screenshot
    (tmp_path / "reopen-A-screen.png.ocr.txt").write_text("Copper garden", encoding="utf-8")
    failed = inspect(tmp_path)
    assert failed.returncode not in (0, 3) and "reopen-A-screen.png.ocr.txt" in failed.stderr
