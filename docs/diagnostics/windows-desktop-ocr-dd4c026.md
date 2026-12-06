# Windows 正式候选桌面验收首轮失败：草稿可见性取证

## 受测版本与结果
- #15 候选提交 `dd4c0263f40bc937ecf5093b4fa990d335ab8f9e`，树 `9f1b2742e7cfc60605e5d095a5534e858b2db7ed`，wheel SHA-256 `167edf0cf7eee3f38075b1e8acc2070a4e18e4910afd6bafe25f49b7b5b2e4e5`。
- [正式候选作业](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/runs/47661023208) 首轮桌面验收失败。[失败步骤](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/runs/47661023208/job/146122895886) 是在真实 EXE 的两个独立工作区重新打开草稿时进门禁失败，错误为 `Saved rows absent on reopened desktops`。
- 第二次使用相同提交和 wheel 通过[桌面验收](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/runs/47661023208/job/146125367248)及[独立整包回读](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/runs/47661023208/job/146127620870)。通过包的内层 ZIP SHA-256 是 `e754e5021141ca85ba91f089fe667120fcf4f0991c768e1915209a610231bb82`。[第二次桌面、升级与绑定记录](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/runs/47661023208/artifacts/15993736541)。两轮抽测记录的 EXE 摘要不同，不宣称两次是同一 EXE 字节或可复现构建。

## 已核对与未排除
- 首轮[合成诊断工件](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/runs/47661023208/artifacts/15993263619)的报告记录 B 重新打开时的预期行及任务号。原始窗口截图确实显示 `Blue ocean` 和对应任务号，而 OCR 输出把字母 o 识别为数字 0（`Blue 0cean`）。
- 本次证据支持“首轮判定在 OCR 环节出现误报”，不支持“首轮产品丢失该草稿”。也不能仅用该截图证明所有工作区隔离、所有下游步骤或首轮整包通过。
- Astra 报告首轮 Windows OCR 超时；原窗口、回执及识别结果可核对，但导致超时／误识别的负载、显示缩放、Qt 可访问树覆盖及每次打包的 EXE 摘要差异尚未解释。GitHub Windows runner 与原 Codex 云容器不是同一环境。

## 请审计的问题
1. 读取桌面上实际可见草稿行的可访问文本和任务号，能否稳定替代 OCR，而不把数据库、CLI 或隐藏 UI 元素误当作用户可见证明？
2. 如何保留正反两类断言：正确工程同一任务号可见、其他工程任务号不可见；可访问树不完整或无法读取时仍明确失败，不静默放宽门禁？
3. 怎样在独立 runner 记录缩放、OCR 耗时、真实界面证据和固定产物摘要，区分测试判定、产品及运行环境，且分别保留首轮失败和重跑结论？

本草稿仅保留去敏的合成测试诊断，不改产品、测试、工作流或权限，不是合并、R1 总验收或发版申请。