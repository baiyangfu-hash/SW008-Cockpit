# GitHub 暂不可达时怎样继续办单

**用户故事（合成工程）。** 普通网站仍能打开，驾驶舱提示 GitHub 暂不可达。先看当前工程的本地快照；如有已批准的工单，按原事项号查询岗位、领取工位、交件和签收。本地 Git 只能证明本地基线。需要远端检查的发布步骤应等到对应提交有可核验结果。恢复连接后在同一窗口重新检查，确认仓库可读，再单独查看远端门禁。[故障场景约定](https://github.com/baiyangfu-hash/SW008-Cockpit/issues/16#issuecomment-7481127549)

## 两份 Windows ZIP，各自验到了哪一步

| 项目 | 仅屏蔽 GitHub 的候选试验 | 最终公开 Windows x64 包 |
|---|---|---|
| 产品提交 | `6f31c642dcf7371301290f1eb26257e1d700f83f` | `d346137ca88f5deffb4bfb5309b4f7c952b818d5` |
| 内层 ZIP SHA-256 | `6549d511cff45064c3dd82b26d623a4f1b89fd45f1a254729521c1e260e81dc6` | `6ec0e621218fe604e0144d9cfb0318227954512f9f1a9171e1047d965c4a991b` |
| 已验证 | 在源码树外解压运行，普通公网可通；在同一窗口核对在线、仅 GitHub 不可达、恢复在线三个阶段；故障期间完成本地办单，并观察远端门禁拒绝放行 | 主线整包的 Windows 启动、正常退出、工程重开与隔离、1.3.3 升级、原 Run 接续、旧版切回和工件读回 |
| 回执 | [专项运行](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/runs/47840987225) · [包摘要、三阶段观测和限制](https://github.com/baiyangfu-hash/SW008-Cockpit/issues/16#issuecomment-7485449841) | [主线 Windows 运行](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/runs/47846375695) · [正式包和校验文件](https://github.com/baiyangfu-hash/SW008-Cockpit/releases/tag/v1.3.4) |

两次构建的产品树相同，内层 ZIP 摘要不同。完整三阶段试验绑定左列 ZIP。最终 ZIP 的启动和升级结果见右列；右列包独立重跑完整三阶段场景仍未验。[主线产物绑定](https://github.com/baiyangfu-hash/SW008-Cockpit/issues/16#issuecomment-7487285610)

**观察什么。** 在线时记录普通网站能访问、仓库可读；选择性屏蔽时，同一普通网站仍返回成功，GUI 报 GitHub 暂不可达。此时可建本地草稿，合成工单从岗位解析走到签收；工位打开在有限等待后使用可核验的本地基线，并提示远端未同步。缺少远端门禁时发布检查拒绝放行。解除屏蔽后，同一窗口恢复仓库可读状态。专项使用真实 Qt 控件的离屏运行；人工桌面观感和真实整机断网仍待分别验证。[三阶段回执](https://github.com/baiyangfu-hash/SW008-Cockpit/issues/16#issuecomment-7485449841)

**开发者踩坑。** 首次取证的夹具换行影响了质检。复核时保留原产品 ZIP，只修合成文件的换行，再跑同一套场景。记录产品摘要、取证脚本版本和被拦截端点，才能分辨产品变化与夹具变化。[复跑记录](https://github.com/baiyangfu-hash/SW008-Cockpit/issues/16#issuecomment-7485449841)

**升级与回退。** 从正式发布页下载 ZIP 和 `SHA256SUMS.txt`，在 Windows PowerShell 用 `Get-FileHash .\SW008-Cockpit-Windows-x64.zip -Algorithm SHA256` 核对下载文件。完整解压到新目录，正常关闭旧程序，再用新版打开原工程，核对原任务号与 Run。保留 1.3.3 程序目录；需要切回时先关闭新版，再从旧目录打开同一工程。本次覆盖业务账本 v8、工作室状态库 v1；升级后新增的工作记录仍在原账本。其他格式、现场设备和应用内自动更新另行验收。[升级与回退范围](../release-notes/v1.3.4.md)

[返回手册索引](README.md)
