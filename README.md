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

## 卸载试用包

关闭窗口后可用下述命令卸载本次安装的应用包。虚拟环境里的依赖属于该试用环境。

```powershell
& "$app\Scripts\python.exe" -m pip uninstall -y auto-pm
```

## 验证范围

GitHub Actions 在新的 Windows runner 构建 wheel，再从源码目录外的独立环境调用已安装的程序。测试覆盖两个普通工程目录的读取、QML 窗口启动和退出、卸载及工程文件完整性。每次运行保存结果与构建产物。专业工作台、现场设备和实际业务账本有各自的验证要求。

[Windows 验证记录](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/workflows/standalone.yml) · [架构评估](docs/architecture-assessment.md)
