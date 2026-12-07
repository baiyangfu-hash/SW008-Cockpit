"""Executable argument vectors for the same installation and checkout the cockpit opened."""

import sys
from pathlib import Path


def installed_cli_argv(workspace: str, control_root: str) -> list[str]:
    interpreter = Path(sys.executable)
    if interpreter.name.casefold() == "pythonw.exe":
        interpreter = interpreter.with_name("python.exe")
    args = [str(interpreter), "-I", "-B", "-X", "utf8"]
    # The portable runtime is shipped with its own Git. The Agent's shell need
    # not inherit the desktop launcher's PATH or have another Git installation.
    bundle_cli = interpreter.parent.parent / "trial_cli.py"
    if (
        sys.platform == "win32"
        and interpreter.parent.name == "runtime"
        and (interpreter.parent / "python312._pth").is_file()
        and bundle_cli.is_file()
    ):
        args.append(str(bundle_cli))
    else:
        args.extend(("-m", "auto_pm"))
    return [*args, "--workspace", workspace, "--control-root", control_root]
