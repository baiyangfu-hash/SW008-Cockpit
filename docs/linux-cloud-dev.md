# Linux 云端开发环境一键配置与自检

Linux 云工位使用仓内 `scripts/linux_dev_env.py`。开工时可用 `source` 做源码启动短检。完整的 `setup` 和 `check` 继续与 CI 共用。

> **验收边界说明**：Linux 云端环境与 CI 检查用于保证代码卫生、类型检查、依赖一致性和无桌面 Qt 可加载性，**不能替代**真正的 Windows 便携包打包验收、Windows 安装态 wheel 验收或跨版本升级验收（见 [Windows 发版与升级验收](windows-release.md)）。

## 前置条件

1. **Python 3.12**（含标准库 `venv` / `ensurepip`；Ubuntu/Debian 若缺失可由管理员执行 `sudo apt-get install -y python3.12 python3.12-venv`）
2. **Git**（用于仓库基线与差异目标识别）
3. **网络连通 PyPI**（或已配置 `PIP_INDEX_URL` / 本地 wheelhouse）
4. **仅 GUI 档需要**：若无桌面 Linux 缺少 Qt 共享库导致 `offscreen` 加载报错，请由管理员手动安装系统共享库（脚本绝不自动提权）：
   ```bash
   sudo apt-get update && sudo apt-get install -y libegl1 libxkbcommon0 libopengl0 libdbus-1-3 libfontconfig1
   ```

## 开工前核对源码窗口

在同一提交的干净检出根目录运行。参考环境为 Linux x86_64、CPython 3.12.14、Git 2.56.1、PySide6 和 Qt 6.11.1。短检要求 CPython 3.12，回执记录实际补丁版本。首次执行会在本检出新建 `.venv`，复用上述 GUI 系统库和[源码依赖清单](../requirements/linux-py312-source.txt)。该清单继承两份原锁文件，补齐参考环境的间接依赖。

```bash
python3.12 -I -B scripts/linux_dev_env.py source --setup
```

如已有同名目录，只检查，不安装。可用 `--venv` 指定独立的新目录。后续只做短检并输出 JSON。

```bash
python3.12 -I -B scripts/linux_dev_env.py source
```

离线重建可预先在同平台、同版本的备料机下载完整 wheel 集合，核对后将目录带到目标机。清单固定版本，另行保留并核对每个 wheel 的 SHA-256。

```bash
python3.12 -m pip download --only-binary=:all: -r requirements/linux-py312-source.txt -d ../wheels
# 以下在离线目标机运行，../wheels 为已核对的目录
PIP_NO_INDEX=1 PIP_FIND_LINKS="$PWD/../wheels" python3.12 -I -B scripts/linux_dev_env.py source --setup
```

短检核对依赖版本、`pip check`、当前检出的可编辑安装和产品版本。它使用临时用户目录和空工区，以 `offscreen` 和 `software` 启动源码主窗口“我的驾驶舱”，检查可见性后退出。窗口检查限时 30 秒。只有退出码 0 且摘要 `ok=true` 才算通过。交接时另核 `git status --short` 为空，双方 `commit` 与各版本一致。

缺少解释器、Git、锁定依赖、Qt 共享库或来源不符时停止。按报错核对依赖和本检出，保留旧环境，必要时改用新的 `--venv` 目录。CLI 档不能证明 Qt 启动成功。短检不覆盖业务操作、完整质量检查或 [Windows 打包](windows-dev.md)。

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
