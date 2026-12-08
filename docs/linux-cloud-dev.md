# Linux 云端开发环境一键配置与自检

本文档面向干净的 Linux 云工位或 CI 环境，与 GitHub Actions 中的 `quality-hygiene-gate` 共用同一份锁定依赖清单与同一只读检查入口。

> **验收边界说明**：Linux 云端环境与 CI 检查用于保证代码卫生、类型检查、依赖一致性和无桌面 Qt 可加载性，**不能替代**真正的 Windows 便携包打包验收、Windows 安装态 wheel 验收或跨版本升级验收（见 [Windows 发版与升级验收](windows-release.md)）。

## 前置条件

1. **Python 3.12**（含标准库 `venv` / `ensurepip`；Ubuntu/Debian 若缺失可由管理员执行 `sudo apt-get install -y python3.12 python3.12-venv`）
2. **Git**（用于仓库基线与差异目标识别）
3. **网络连通 PyPI**（或已配置 `PIP_INDEX_URL` / 本地 wheelhouse）
4. **仅 GUI 档需要**：若无桌面 Linux 缺少 Qt 共享库导致 `offscreen` 加载报错，请由管理员手动安装系统共享库（脚本绝不自动提权）：
   ```bash
   sudo apt-get update && sudo apt-get install -y libegl1 libxkbcommon0 libopengl0 libdbus-1-3 libfontconfig1
   ```

## 分档说明与锁依赖

正式发布的 `auto-pm` wheel 始终依赖 `PySide6>=6.8,<7`；Linux 开发环境按需分为两档（均使用精确 `==` 版本锁，不照搬 Windows 冻结清单）：

| 档位 | 锁依赖文件 | 覆盖范围 |
| :--- | :--- | :--- |
| **`cli`（轻量开发档）** | [requirements/linux-py312-cli.txt](../requirements/linux-py312-cli.txt) | 全部非 Qt 运行依赖 + `pytest` / `ruff` / `mypy` / `types-PyYAML`；依赖一致性检查明确仅放行 `auto-pm -> PySide6` 的刻意省略，其余任何缺失或冲突均失败。 |
| **`gui`（全量与 CI 门禁档）** | [requirements/linux-py312-gui.txt](../requirements/linux-py312-gui.txt) | 继承 `cli` 档并锁定与 `requirements/windows-py312.txt` 同系列的 `PySide6==6.11.1`；额外验证 `pip check` 零缺口、无桌面 `QT_QPA_PLATFORM=offscreen` + `QT_QUICK_BACKEND=software` 下 Qt/QML 加载，以及对 `auto_pm/ui/qml/bridges/pm_cockpit_bridge.py`、`auto_pm/ui/boss_qml_window.py`、`auto_pm/ui/personal_cockpit.py` 的 Windows 目标严格 `mypy` 复查。 |

## 一键建环境与只读开工自检

在克隆后的仓库根目录运行单条命令即可完成建独立虚拟环境、按锁安装、可编辑挂载与只读自检（重复运行幂等；绝不修改用户个人账本或读取凭据）：

### 1. GUI / 完整 CI 同款档（推荐）

```bash
python3 scripts/linux_dev_env.py setup --profile gui --venv .venv-linux-gui
```

### 2. CLI 轻量开发档（无 Qt 共享库环境）

```bash
python3 scripts/linux_dev_env.py setup --profile cli --venv .venv-linux-cli
```

### 3. 仅重跑只读自检（可传 `--base-ref` 追加变更文件）

```bash
python3 scripts/linux_dev_env.py check --profile gui --venv .venv-linux-gui --base-ref origin/main
```

自检会显式打印当前提交、Python / PySide6 / mypy / ruff 版本，以及本次执行的全部 `RUFF_TARGETS` 与 `MYPY_TARGETS`；即使某次 PR 仅改动依赖或工作流，也会强制复查清零基线清单中的全部脚本与 3 份核心 Qt 源码，不会漏检。
