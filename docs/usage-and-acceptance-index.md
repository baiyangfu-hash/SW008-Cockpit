# 驾驶舱使用与验收索引

先选操作路线，再查对应版本的验收。命令可发现、PR 已合入、自动化通过、Windows 成品实测，是不同的证据。

## 按今天要做的事选入口

| 情境 | 操作者 | 入口与停点 |
| --- | --- | --- |
| 首次设置工程 | 负责人 | 从工程中心新建或接管原目录，核对工程身份和体检。普通目录可先只读和留草稿。确需受管执行时，再按[上班协议](../auto_pm/contracts/agent-desk.md)核对工作室、Git 基线、审批登记和主办身份；确需签发时由负责人本人办理。 |
| 已有工程，换 Agent 或开新对话 | Agent | 负责人复制当前工程的「Agent 入门入口」。Agent 沿原参数只读体检，回报当前工程、原任务、当前状态和下一步责任人。未批准、身份冲突、多单不明或证据不可读时停下；不因换对话重新登记或设口令。 |
| 续办已批准的原单 | 原授权主办 | 以体检和原单查询对齐同一工程、事项、Work、Run、工位、断点及批准范围。仅在当次条件已核实、有效授权和所需本人确认均齐备时继续；不补造授权、不另开替代工单、不自续过期租约。按原卡记新断点并正式交件后，等待本人验收。 |

GUI 的点击顺序见[本机使用说明](../packaging/windows/本机使用说明.md)，CLI 日常办理见[主办流程](../roles/shared/refs/desk_workflow.md)。不同 Agent 共用驾驶舱协议，但应使用各自正式授权的身份；不要共用或在聊天中粘贴口令、凭据内容。

## 功能、操作说明和证据入口

| 功能 | 如何操作 | 从哪里核对结果 |
| --- | --- | --- |
| 工程接管、搜索与重开 | [Windows 本机使用说明](../packaging/windows/本机使用说明.md)；同名时核对目录与登记号，预览不等于进入工程 | [#62 工程中心相关 WBS](https://github.com/baiyangfu-hash/SW008-Cockpit/issues/62)；分别核 GUI、CLI、原生 EXE 的适用证据 |
| 审批与主办凭据 | [Agent 上班协议](../auto_pm/contracts/agent-desk.md)；工程登记、恢复营业、工单审批、凭据签发分别判断 | [WBS-13 的隔离源码回执](https://github.com/baiyangfu-hash/SW008-Cockpit/issues/62#issuecomment-7866852610)；不能代替正式成品或其他主办身份的验证 |
| 断点与跨会话续办 | [本机使用说明](../packaging/windows/本机使用说明.md)；通过当前工程的原入口查原单 | [WBS-07 的实测边界](https://github.com/baiyangfu-hash/SW008-Cockpit/issues/62#issuecomment-7868301606)及 [#97](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/97)；找回原单或 PR 合入不等于形成有效期内的新断点与正式交件 |
| 规范与版本 | [功能资产总表](feature-assets.md)；原文和维护工具留在规范库，驾驶舱核对显式绑定的版本 | [#89 规范专项](https://github.com/baiyangfu-hash/SW008-Cockpit/issues/89)；分别核实离线读取、外部预检、产品拒绝、正式发布及实际采用 |
| 安装包与升级 | [本机验收清单](../packaging/windows/本机验收清单.md)与[发版及升级验收](windows-release.md) | 核对对应发行版、候选提交和具体安装态回执，不能用源码或不同版本的绿灯补证 |

历史边界：[ #65 ](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/65)补的是首次口令登记指引；[ #66 ](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/66)让个人 Git 工程的原窗口恢复营业不必先提交批准人登记，不改变工单批准或主办凭据的核验依据。

## 换人时怎么复用验收

1. 从[功能资产与验收清单](feature-assets.md)或[#62 迭代总账](https://github.com/baiyangfu-hash/SW008-Cockpit/issues/62)找到对应动作，再打开原始回执。
2. 核对版本或提交、平台、实际入口、正反例和结果。如果是合成夹具、源码、安装包或真实对话，按实际证据注明，不互相替代。
3. 回报已证实结果、原始出处、未验证事项及下一步负责人；找不到原件就标「未核验」。不要让使用者复述历史，也不要擅自重测、复用旧批准或替负责人签收。
