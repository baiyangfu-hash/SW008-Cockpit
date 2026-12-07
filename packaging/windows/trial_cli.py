"""Run the installed CLI with the same bundled Git used by the desktop launcher."""

import os
import sys
from pathlib import Path

if __name__ == "__main__":
    bundle = Path(__file__).resolve().parent
    git_dir = bundle / "git" / "cmd"
    if not (git_dir / "git.exe").is_file():
        sys.exit("找不到随包 Git，请完整解压驾驶舱试用包。")
    # As in Launch.cs, use the selected installation and its workspace, even if
    # the calling shell was previously configured for a different checkout.
    for key in list(os.environ):
        if key.upper() in {"AUTO_PM_AGENT", "AUTO_PM_DESK_CREDENTIAL_FILE"}:
            continue  # Keep the caller's agent identity and path to its protected credential file.
        if key.upper().startswith(("AUTO_PM_", "GIT_", "PYTHON", "QT_", "QML")):
            del os.environ[key]
    os.environ["PATH"] = os.pathsep.join((str(git_dir), str(bundle / "runtime"), os.environ.get("PATH", "")))
    os.environ["GIT_TERMINAL_PROMPT"] = "0"
    from auto_pm.ui.cli.__main__ import cli

    cli()
