#!/bin/sh
# Resolve the current worktree separately from the PRIMARY control root.  The
# stable launcher/runtime comes from the primary root, while Git evidence must
# be read from the worktree whose index triggered this hook.
WORKTREE_ROOT=$(git rev-parse --show-toplevel 2>/dev/null) || exit 1
WORKTREE_ROOT=$(cd "$WORKTREE_ROOT" && pwd) || exit 1
GIT_COMMON_DIR=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || GIT_COMMON_DIR=$(git rev-parse --git-common-dir)
case "$GIT_COMMON_DIR" in
    /*) ;;
    *) GIT_COMMON_DIR=$(cd "$GIT_COMMON_DIR" && pwd) ;;
esac
PROJECT_ROOT=$(dirname "$GIT_COMMON_DIR")
# Linux images often ship only python3; keep the Windows default "python" first.
PYTHON_EXE="python"
if ! command -v python >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1; then
    PYTHON_EXE="python3"
fi
if [ -f "$PROJECT_ROOT/.venv/Scripts/python.exe" ]; then
    PYTHON_EXE="$PROJECT_ROOT/.venv/Scripts/python.exe"
elif [ -f "$PROJECT_ROOT/.venv/bin/python" ]; then
    PYTHON_EXE="$PROJECT_ROOT/.venv/bin/python"
fi

"$PYTHON_EXE" "$PROJECT_ROOT/main.py" -w "$WORKTREE_ROOT" --control-root "$PROJECT_ROOT" git-hook pre-commit
exit $?
