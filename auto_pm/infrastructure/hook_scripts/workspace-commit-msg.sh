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
GIT_COMMON_DIR=$(cd "$GIT_COMMON_DIR" && pwd) || exit 1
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

# Git may pass .git/COMMIT_EDITMSG in the primary worktree and an absolute
# common-git-dir path in a linked worktree.  Resolve the path before the
# launcher can switch runtime context, and fail closed when it is unreadable.
MSG_FILE_DIR=$(dirname -- "$1") || exit 1
MSG_FILE_NAME=$(basename -- "$1") || exit 1
MSG_FILE_DIR_ABS=$(cd -- "$MSG_FILE_DIR" 2>/dev/null && pwd) || {
    echo "[auto-pm commit-msg] cannot resolve message directory: $MSG_FILE_DIR" >&2
    exit 1
}
MSG_FILE="$MSG_FILE_DIR_ABS/$MSG_FILE_NAME"
if [ ! -r "$MSG_FILE" ]; then
    echo "[auto-pm commit-msg] message file is not readable: $MSG_FILE" >&2
    exit 1
fi
case "$MSG_FILE" in
    "$GIT_COMMON_DIR/COMMIT_EDITMSG"|"$GIT_COMMON_DIR/MERGE_MSG"|"$GIT_COMMON_DIR/SQUASH_MSG"|"$GIT_COMMON_DIR"/worktrees/*/COMMIT_EDITMSG|"$GIT_COMMON_DIR"/worktrees/*/MERGE_MSG|"$GIT_COMMON_DIR"/worktrees/*/SQUASH_MSG) ;;
    *)
        echo "[auto-pm commit-msg] message file is outside Git metadata: $MSG_FILE" >&2
        exit 1
        ;;
esac

"$PYTHON_EXE" "$PROJECT_ROOT/main.py" -w "$WORKTREE_ROOT" --control-root "$PROJECT_ROOT" git-hook commit-msg "$MSG_FILE"
exit $?
