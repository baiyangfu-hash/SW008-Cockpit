# Windows 桌面程序的发版与升级验收

驾驶舱的 Windows ZIP 可以在不同目录并排存放。每个正式版使用唯一版本号，发布说明写明已验旧版、适用范围和恢复方法。工作空间里的 `release deploy`、`release rollback` 管理该工作空间的生效发布；Windows 桌面软件下载入口在 [GitHub Releases](https://github.com/baiyangfu-hash/SW008-Cockpit/releases)。

## 开发与候选验证

常规 PR 使用现有安装检查。需要验收桌面升级的同仓 PR 使用标题前缀 `[Windows] [Upgrade] `。候选包由本次干净 Windows 验收通过的 wheel 生成。测试使用合成工程，证据随包保存，真实工作空间和个人账本留在本机。

1. 取已发旧版的原始 ZIP。首次建立发布通道时，以已验的 M2 试用包为旧版，产品提交 `010be1e9422ceba7268138c183e3e1d8dedc56db`，内层 ZIP 的 SHA-256 为 `f65253be18c804711ce30b96205bd88b1c479ebda4f653307bdefeb995684311`。[M2 独立下载回读记录](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/runs/47307751781/job/144963154335)
2. 在旧版留下草稿和在办任务，记录任务与执行编号。候选版在独立目录打开同一工程后，按原编号继续办理，并核对另一工程自己的记录。
3. 验证中断后的接续、切换回旧程序后新版新写的记录仍可找回。检查结果和新旧 ZIP 的摘要记录在候选工件的 `acceptance/upgrade.json`。
4. 另一台运行机重新下载候选工件，核对实际 ZIP、wheel、桌面与升级证据。正式晋级使用这一份 ZIP。产品或包内容改变后须用新候选重新验收。

## 正式发布

将待发改动审阅、合入默认分支后，运行该提交的 Windows 升级验收。通过后，维护者在 Actions 中选择 **Promote verified Windows release**，提供标签、完整提交号和验收运行号。先选 `verify`，再选 `prepare-draft` 准备草稿，检查 ZIP、`SHA256SUMS.txt` 和说明。由负责人决定公开后，选 `publish-reviewed`。

公开试用版使用 `vX.Y.Z-rc.N` 并标作 Pre-release；固定 Latest 入口始终保留给 `vX.Y.Z` 正式版。两个通道都要求从 `main` 取得通过验收的同一提交。新版说明分别写明功能变化、两本数据库的格式影响和可退回的版本。正式的标签和下载资产须对应同一提交；中断后按同一候选重试，出现同名但内容不同的资产时停止。

现场只需在发布页下载程序。离线运行期间可继续使用原版；用户选择何时换版。首次签名或应用内检查更新可另行交付。
