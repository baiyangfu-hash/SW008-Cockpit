# SW008 Cockpit

用于读取项目资料和工程管理记录的 Python 桌面工具，提供命令行和 Qt/QML 界面。这个独立仓用于验证母体能否作为普通软件安装、打开工程和卸载。首次公开导入覆盖产品包和一组可移植的回归测试。设备源码、现场样本、站点专用模板、旧发布操作看板及业务账本均由其各自的维护者保管。

## 从 Windows 双击包开始

从 [GitHub Releases 下载 Windows x64 正式版](https://github.com/baiyangfu-hash/SW008-Cockpit/releases/latest)。下载 `SW008-Cockpit-Windows-x64.zip`，用同页的 `SHA256SUMS.txt` 核对后解压，双击 `SW008-Cockpit-Trial.exe` 即可启动，无需运行安装程序。[本机使用说明](packaging/windows/本机使用说明.md) · [发版与升级验收](docs/windows-release.md)

试用候选仍通过对应的 GitHub Actions 工件提供。候选工件需先解压外层，再解压里面的程序 ZIP；正式版只需解压一次。

想从空白工程开始，可在选择器点击“新建 Python 工程”。在驾驶舱填好目标和验收条件，保存需求，点击“复制给 Agent”。同一台电脑上的 Agent 能按原任务号接手，准备范围后交给本人审批。想与同事共享成果时，用现有 Git 工具选择要共享的文件。每个人的草稿、断点和验收记录保存在各自的用户目录。

可按日常工作流浏览驾驶舱支持的操作，以及哪些经过了业务实测。带有 Luna 任务的 Windows 验收会单独提供 `SW008-feature-trial-…` 工件，其中有中文实测结果和 Excel 可打开的逐项清单。[功能资产与验收清单](docs/feature-assets.md)

[驾驶舱手册](docs/handbook/README.md) 可查旧仓功能的迁移去向、Agent 如何按原工单上岗，以及 GitHub 不可达时的操作和版本回退。仅 GitHub 不可达与整机断网是两个场景；整机断网尚未完成实测。

## 从源码隔离试用

Windows 使用 Python 3.12。选择专用虚拟环境放置软件，另选测试工程目录。以下 PowerShell 命令从本仓根目录构建软件包。路径以当前用户的临时试用目录为例。

```powershell
$trial = Join-Path $env:TEMP ("sw008-trial-" + [guid]::NewGuid().ToString("N"))
$build = Join-Path $trial "build-env"
$app = Join-Path $trial "program"
$workspace = Join-Path $trial "示例 工程"
New-Item -ItemType Directory $workspace -Force | Out-Null
py -3.12 -m venv $build
& "$build\Scripts\python.exe" -m pip install build
& "$build\Scripts\python.exe" -m build --wheel --outdir "$trial\wheel" .
py -3.12 -m venv $app
$wheel = (Get-ChildItem "$trial\wheel\*.whl").FullName
& "$app\Scripts\python.exe" -m pip install -c requirements/windows-py312.txt $wheel
& "$app\Scripts\auto-pm.exe" --workspace $workspace project list
& "$app\Scripts\auto-pm.exe" --workspace $workspace gui
```

关闭窗口后可用下述命令卸载本次安装的应用包。虚拟环境里的依赖属于该试用环境。

```powershell
& "$app\Scripts\python.exe" -m pip uninstall -y auto-pm
```

## Windows 开发环境

Windows x64 在仓库根运行 `py -3.12 -B scripts/windows_dev_env.py setup`，即可准备本检出的固定版 MinGit 和 Python 虚拟环境。之后可离线自检，详见 [Windows 开发环境指南](docs/windows-dev.md)。

## Linux 云端开发环境

干净的 Linux 云工位（Python 3.12 + Git）可用仓库自带的单一入口一键建隔离虚拟环境、按锁安装依赖并执行只读自检（与 CI `quality-hygiene-gate` 共用同一份锁定依赖与检查入口；Linux 结果不替代 Windows 便携包或跨版本升级验收）：

```bash
python3 scripts/linux_dev_env.py setup --profile gui --venv .venv-linux-gui
```

无桌面且暂不安装 Qt 时可使用 `--profile cli` 轻量档。完整前提、分档锁依赖与缺库排障见 [Linux 云端开发环境指南](docs/linux-cloud-dev.md)。

## GitHub（可选）

默认驾驶舱始终先打开本地工程，两种模式边界清晰：

- **默认自动模式**（配置了 `github.com` 远端且未手动离线）：驾驶舱在后台通过 GitHub CLI（`gh`）只读探测 `origin` 仓库可达性（约每 90 秒复检，不阻塞本地操作）；`worktree open` 等默认本地入口在同步远端时采用短超时，若 GitHub 暂不可达或超时，会在**本机已有可核对基线（`main` / `origin/main` 且未分叉）**下自动降级继续开本地工位并给出未同步提示，不误报整机断网。未配置 `github.com` `origin` 时保持本地模式，不发出任何 GitHub 请求。
- **手动离线模式**（点击顶部「GitHub（可选）」→「进入离线模式」）：立即取消在途探测、停止后台重试，并在重启后保留；处于手动离线时**完全零探测、零联网**，直接跳过所有远程同步与远端检查。设置按控制根保存在当前用户配置目录，不改写工程或账本（只读兼容旧版 `.auto-pm/reports/local_merge/github_mode.json`）；点「尝试上线」后连通即恢复在线显示。

无论自动不可达还是手动离线，连接状态都仅反映仓库可读性，不代表 PR 或云端门禁已通过；`pr open`（非 `--dry-run`）、`pr ready`、云端门禁与 `release ship` 均不会把关闭或不可达算成门禁通过。

## 验证范围

GitHub Actions 在新的 Windows runner 构建 wheel，再从源码目录外的独立环境调用已安装的程序。测试覆盖两个普通工程目录的读取、QML 窗口启动和退出、卸载及工程文件完整性。每次运行保存结果与构建产物。专业工作台、现场设备和实际业务账本有各自的验证要求。

[Windows 验证记录](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/workflows/standalone.yml) · [架构评估](docs/architecture-assessment.md)
