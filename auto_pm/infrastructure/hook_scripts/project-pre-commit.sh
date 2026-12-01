#!/bin/sh
# auto-pm pre-commit hook (automatically installed)
PROJECT_ROOT=$(git rev-parse --show-toplevel)
VENV_DIR=""
CUR_DIR="$PROJECT_ROOT"
while [ "$CUR_DIR" != "/" ] && [ -n "$CUR_DIR" ]; do
    if [ -d "$CUR_DIR/.venv" ]; then
        VENV_DIR="$CUR_DIR/.venv"
        break
    fi
    if [ "$CUR_DIR" = "C:" ] || [ "$CUR_DIR" = "c:" ] || [ "$CUR_DIR" = "D:" ] || [ "$CUR_DIR" = "d:" ]; then
        break
    fi
    PARENT_DIR=$(dirname "$CUR_DIR")
    if [ "$PARENT_DIR" = "$CUR_DIR" ]; then
        break
    fi
    CUR_DIR="$PARENT_DIR"
done

if [ -z "$VENV_DIR" ]; then
    echo "⚠️ [auto-pm pre-commit] 警告: 未找到虚拟环境 .venv，跳过门禁检查！"
    exit 0
fi

if [ -f "$VENV_DIR/Scripts/python" ]; then
    PYTHON_EXE="$VENV_DIR/Scripts/python"
    RUFF_EXE="$VENV_DIR/Scripts/ruff"
    MYPY_EXE="$VENV_DIR/Scripts/mypy"
    PYTEST_EXE="$VENV_DIR/Scripts/pytest"
elif [ -f "$VENV_DIR/Scripts/python.exe" ]; then
    PYTHON_EXE="$VENV_DIR/Scripts/python.exe"
    RUFF_EXE="$VENV_DIR/Scripts/ruff.exe"
    MYPY_EXE="$VENV_DIR/Scripts/mypy.exe"
    PYTEST_EXE="$VENV_DIR/Scripts/pytest.exe"
else
    PYTHON_EXE="$VENV_DIR/bin/python"
    RUFF_EXE="$VENV_DIR/bin/ruff"
    MYPY_EXE="$VENV_DIR/bin/mypy"
    PYTEST_EXE="$VENV_DIR/bin/pytest"
fi

echo "🔍 [auto-pm pre-commit] 正在执行本地增量门禁与自愈检查..."
# Names travel NUL-separated through a file: a Chinese or spaced path is neither quoted/escaped by Git nor split by the shell.
# (The earlier version escaped the dot twice, so the pattern asked for a literal backslash and matched no file at all.)
STAGED_LIST=$(mktemp)
trap 'rm -f "$STAGED_LIST"' EXIT
git -c core.quotePath=false diff --cached --name-only --diff-filter=ACM -z | grep -z '\.py$' > "$STAGED_LIST"

if [ ! -s "$STAGED_LIST" ]; then
    echo "✅ [auto-pm pre-commit] 没有检测到 staged Python 文件，跳过检查。"
    exit 0
fi

if [ -f "$RUFF_EXE" ]; then
    echo "⚡ [auto-pm pre-commit] 运行 ruff check --fix 自愈..."
    xargs -0 "$RUFF_EXE" check --fix < "$STAGED_LIST"
    RUFF_EXIT=$?
    xargs -0 git add -- < "$STAGED_LIST"

    echo "⚡ [auto-pm pre-commit] 运行 ruff format..."
    xargs -0 "$RUFF_EXE" format < "$STAGED_LIST"
    xargs -0 git add -- < "$STAGED_LIST"

    if [ $RUFF_EXIT -ne 0 ]; then
        echo "❌ [auto-pm pre-commit] 错误: Ruff 静态检查未通过，请手动修复上述报错！"
        exit 1
    fi
else
    echo "⚠️ [auto-pm pre-commit] 警告: 未在虚拟环境中找到 ruff，跳过代码质量检查！"
fi

if [ -f "$MYPY_EXE" ]; then
    echo "⚡ [auto-pm pre-commit] 运行 mypy 类型检查..."
    xargs -0 "$MYPY_EXE" --ignore-missing-imports < "$STAGED_LIST"
    if [ $? -ne 0 ]; then
        echo "❌ [auto-pm pre-commit] 错误: Mypy 类型校验失败，拒绝提交！"
        exit 1
    fi
else
    echo "⚠️ [auto-pm pre-commit] 警告: 未在虚拟环境中找到 mypy，跳过类型校验！"
fi

if [ -f "$PYTEST_EXE" ]; then
    echo "⚡ [auto-pm pre-commit] 运行 pytest 全量测试..."
    "$PYTEST_EXE" --no-cov -q
    if [ $? -ne 0 ]; then
        echo "❌ [auto-pm pre-commit] 错误: pytest 单元测试失败，拒绝提交！"
        exit 1
    fi
else
    echo "⚠️ [auto-pm pre-commit] 警告: 未在虚拟环境中找到 pytest，跳过单元测试回归！"
fi

echo "✅ [auto-pm pre-commit] 门禁与自愈检查全部通过，允许提交！"
exit 0
