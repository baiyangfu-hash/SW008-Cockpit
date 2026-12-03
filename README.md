# SW008 Cockpit

用于读取项目资料和工程管理记录的 Python 桌面工具，提供命令行和 Qt/QML 界面。这个独立仓用于验证母体能否作为普通软件安装、打开工程和卸载。首次公开导入覆盖产品包和一组可移植的回归测试。设备源码、现场样本、站点专用模板、旧发布操作看板及业务账本均由其各自的维护者保管。

## 从 Windows 双击包开始

在通过桌面验收的 GitHub Actions 运行页下载名为 `SW008-Cockpit-Windows-x64-…` 的工件。将其中的 `SW008-Cockpit-Windows-x64.zip` 完整解压，双击 `SW008-Cockpit-Trial.exe`，选择自己的工程。包内附有中文使用说明、提交号和验收结果。[本机使用说明](packaging/windows/本机使用说明.md)

在驾驶舱里保存需求，Agent 就能用同一台电脑上的命令行按任务号接手。想与同事共享成果时，用现有 Git 工具选择要共享的文件。每个人的草稿、断点和验收记录保存在各自的用户目录。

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

## 验证范围

GitHub Actions 在新的 Windows runner 构建 wheel，再从源码目录外的独立环境调用已安装的程序。测试覆盖两个普通工程目录的读取、QML 窗口启动和退出、卸载及工程文件完整性。每次运行保存结果与构建产物。专业工作台、现场设备和实际业务账本有各自的验证要求。

[Windows 验证记录](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/workflows/standalone.yml) · [架构评估](docs/architecture-assessment.md)
