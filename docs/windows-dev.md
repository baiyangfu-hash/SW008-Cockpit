# Windows 开发环境

准备官方 [Windows x64 CPython 3.12](https://www.python.org/downloads/windows/)，在支持持久 ACL 和重分析点的本机卷上完成 Git 检出，再在该目录的 PowerShell 中配置开发环境。

```powershell
py -3.12 -B scripts/windows_dev_env.py setup
py -3.12 -B scripts/windows_dev_env.py check
.\.venv-windows\Scripts\python.exe -B -m auto_pm --version
```

`setup` 在 `.sw008-dev-tools` 准备并复用 [打包脚本](../packaging/windows/build.ps1) 所固定的官方 MinGit ZIP（现为 `2.56.1.windows.2`）。解压前校验 SHA-256，使用前重新核对 ZIP 和解压文件。准备过程中会在临时合成仓库创建链接工作树，实际执行 `pre-commit` 和 `commit-msg` 钩子。可用 `setup --mingit-archive <官方ZIP的绝对路径>` 复用已下载的 ZIP，仍会校验同一摘要。

`setup` 也创建并复用 `.venv-windows`，从 PyPI HTTPS 索引按 [Windows 版本约束](../requirements/windows-py312.txt) 安装本仓需要的 wheel。清单固定版本，未为每个 wheel 固定摘要。无需管理员权限。Git 的搜索路径仅在子进程内设置。遇到同名的其他虚拟环境或缓存异常，保留原目录并换一个干净检出。首次安装 Python 依赖需要 PyPI 可达。

准备完成后，可断网执行只读的 `check`。它报告所选 Git 启动器、实际 Git 执行目录和内核路径及摘要，同时核验 Python、SQLite、锁定依赖、Windows 卷能力、Qt Quick 和驾驶舱版本。加 `--packaging` 可额外检查现有打包脚本使用的 Python 运行时、PowerShell 7、Windows `tar.exe` 和 .NET Framework x64 `csc.exe`。宿主镜像版本供诊断。

## 对照两个 Windows 环境

在两台独立 Windows 环境使用同一干净提交。第一台保存参考回执到检出之外，第二台用回执对照实际环境，并在通过后运行指定测试。

```powershell
# 第一台，随后把 JSON 交给第二台。
py -3.12 -B scripts/windows_dev_env.py check --packaging | Set-Content -Encoding utf8 "$env:TEMP\sw008-env.json"
# 第二台，参考 JSON 也放在本机 TEMP 中。
$cases = @(
    'tests/unit_portable/test_m1_hooks.py::test_conflict_preserves_both_hooks_and_original_still_runs',
    'tests/unit_portable/test_m1_hooks.py::test_both_installed_hooks_run_without_a_project_launcher',
    'tests/unit_portable/test_r1_worktree.py::test_linked_personal_commit_uses_primary_change_and_ledger'
)
py -3.12 -B scripts/windows_dev_env.py verify --packaging --against "$env:TEMP\sw008-env.json" --pytest @cases
```

对照使用同一干净提交和两份可信回执。实际工具、依赖及所选能力一致时，宿主镜像编号可不同。`verify` 用虚拟环境里的 Python 进程检查裸 `git` 实际解析的启动器、执行目录和内核摘要后，才从源码检出运行上述三个用例。

后续验证安装版完整保护套件时，应在实际安装 wheel 的 Python 进程内重复 Git 路径与摘要核验并保留证据。安装验收的 `clean_environment` 会保留传入的 `PATH`，因此需在启动当前步骤的进程之前设置选定的 Git 路径。GitHub Actions 的 `GITHUB_PATH` 只影响后续步骤。

MinGit 提供非交互 Git 和 `/bin/sh`，缺少完整 Git Bash、Perl 和部分可选工具。仓库的保护用例会使用本地 Git、链接工作树和提交钩子。钩子探针仅证明这条最小链，完整 Windows 保护套件须实跑。如遇 MinGit 缺项，两台机器均可显式使用同一已核验的完整 [Git for Windows](https://gitforwindows.org/) 发行副本，在各命令加 `--git-exe <绝对路径到cmd/git.exe>`，并重新生成回执。现有发版的正式安装、双组门禁、升级、ZIP 读回及晋升见 [发版流程](windows-release.md)。

Linux 云端继续使用 [已有开发入口](linux-cloud-dev.md)。
