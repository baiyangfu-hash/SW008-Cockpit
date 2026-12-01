# SW008 Cockpit

用于读取项目资料和工程管理记录的 Python 桌面工具，提供命令行和 Qt/QML 界面。这个独立仓用于验证母体能否作为普通软件安装、打开工程和卸载。首次公开导入覆盖产品包和一组可移植的回归测试。设备源码、现场样本、站点专用模板、旧发布操作看板及业务账本均由其各自的维护者保管。

## 隔离试用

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

## 查看工程的管理数据

普通工程可以直接打开，无需初始化 Git。专业工作台的 SQLite 索引位于当前用户的数据目录中。Windows 默认使用 `%LOCALAPPDATA%\auto-pm\workspaces`，每个工作空间的完整路径对应一个子目录。同名工程位于不同工作空间时，各自使用独立的索引和默认账本位置。

下列命令显示当前选择的工程、控制根、账本和索引路径。它也适用于尚未创建账本的工程。

```powershell
& "$app\Scripts\auto-pm.exe" --workspace $workspace continuity location
```

已有外置账本绑定继续校验工作空间身份，按只读方式使用。受 Git 管理的控制根保留其账本和审批约束。需要查看独立控制根的数据时，可以用全局选项 `--control-root` 指定该目录。

## 多个工程共用一个 Obsidian 规范库

选择已有库中包含 `spec_registry.json` 的目录。当前用户选择一次，其他工作空间和下次启动都会使用它。规范正文、附件和登记表留在原处，仍可用 Obsidian 维护。未配置规范库时也能打开、切换和浏览普通工程。

```powershell
$cockpit = "$app\Scripts\auto-pm.exe"
& $cockpit spec vault set "D:\资料\团队规范库"
& $cockpit --workspace $workspace spec vault show
& $cockpit --workspace $workspace spec report --output "$trial\reports\规范报告.md"
```

专业工作台的规范中心也可以选库。若某个工程已在 `PM_SESSION` 中记录规范基线，可以将下例的项目编号替换为实际编号，核对记录的版本与当前规范。报告请选择库外的输出位置。

```powershell
& $cockpit --workspace $workspace project snapshot SW-2099-901 --dry-run --json
```

已绑定的库暂时无法读取时，可用 `spec vault show` 核对路径，重新选择正确目录。执行 `spec vault clear` 会清除用户绑定；有旧版 `00_Obsidian_Base全局规范文件仓库` 子目录的工程将重新使用该处的规范。

## 核对完工结果

在专业工作台提交变更单的验收结论，或使用 `change transition`，可以看到完工记录的编号、时间和操作人。再次提交同一张已完工的单据时，界面和命令都能显示原来的记录。若文件写着已完成却找不到相应的完工记录，请先核对工作空间、项目编号和状态日志。

```powershell
& $cockpit --workspace $workspace change show $changeNumber --pid $projectId
& $cockpit --workspace $workspace change transition $changeNumber --pid $projectId --to completed --verification-conclusion "全部通过"
```

第二条命令适用于正在验收、已取得实际验证结论的变更单。需求收口可用 `pm close --mission-id` 加需求编号核对；如果已验收但尚未收口，界面会给出还需完成的步骤。

## 暂停管理与卸载

关闭专业工作台会结束这个窗口的文件监听。要让同一工作空间在下次打开时也暂停，请关闭工具栏的自动同步，或执行下列命令。暂停后仍可浏览工程、用自己的编辑器修改文件。正在执行的同步可以完成。其他工作空间各自保留原来的选择。

```powershell
& "$app\Scripts\auto-pm.exe" --workspace $workspace management pause
& "$app\Scripts\auto-pm.exe" --workspace $workspace management status
& "$app\Scripts\auto-pm.exe" --workspace $workspace management resume
```

`management status` 还显示当前仓库的 Git 钩子，以及卸载后保留的偏好、索引和账本位置。Git 自行调用提交钩子，关闭工作台或暂停自动同步后，已启用的钩子仍会运行。若曾主动安装钩子，应在卸载软件前为相应仓库执行停用。下例中 `$projectId` 为安装项目钩子时使用的项目编号。受管仓库沿用原有身份授权。

```powershell
& "$app\Scripts\auto-pm.exe" --workspace $workspace git-hook status
& "$app\Scripts\auto-pm.exe" --workspace $workspace git-hook uninstall
& "$app\Scripts\auto-pm.exe" --workspace $workspace project hooks status $projectId
& "$app\Scripts\auto-pm.exe" --workspace $workspace project hooks uninstall $projectId
```

停用只移除可确认属于相应集成的原版脚本。若状态显示用户修改的脚本或自定义 `core.hooksPath`，请由其维护者检查是否仍调用驾驶舱。关闭窗口后，使用安装时的 Python 卸载应用包。工程可继续用原来的编辑器和 Git 打开。虚拟环境里的依赖随该试用环境保留。

```powershell
& "$app\Scripts\python.exe" -m pip uninstall -y auto-pm
```

## 验证范围

GitHub Actions 在新的 Windows runner 上构建 wheel，再从源码目录外运行已安装的 CLI 和 QML 工作台。测试使用合成工程核对工作空间切换、同名工程的账本隔离、暂停与恢复、旧 Git 钩子的停用，以及卸载后继续提交。验收还对照 Windows 启动项、计划任务和用户配置。每次运行保存结果与构建产物。

[Windows 验证记录](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/workflows/standalone.yml) · [架构评估](docs/architecture-assessment.md)
