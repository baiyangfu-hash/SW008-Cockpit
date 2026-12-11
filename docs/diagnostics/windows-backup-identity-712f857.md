# Windows 正式门禁：有效备份被误拒
     
## 受测范围
- [首轮正式门禁](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/runs/47668950516)，受测提交 `712f857ecea4e14324bbd20c0ab0affcd2adf829`，树 `db64b50014b44e426fdb15530f8822d8c18dc8fe`，wheel SHA-256 `a620c27437383192680b90cde342000510767fc885b795a29f75ede60f403166`。对应[首轮 Windows 工作流门禁](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/runs/47668950516/job/146143728110)及[原始 JUnit](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/runs/47668950516/artifacts/15995523001)。
- 84 项中有一项失败：两个同名封存备份的正例期待成功，实际退出 1 并报告“打开时源文件发生变化”。这与 #27 的 OCR 或旧串行超时无关，失败发生在真实安装版的备份核验命令。
     
## 已修正和仍须区分的证据
- 旧代码把路径查询和已打开句柄查询的多项元数据直接相等比较。修正后跨接口只比较文件身份，各接口内再单独核对元数据变化，保留摘要及事件链复核。由源码和行为可知这是 Windows 路径／句柄元数据比较的兼容性问题；没有逐字段首轮遥测，不能断言已实测哪个字段不一致。
- [修正后的作业](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/runs/47669851325) 使用新提交 `eeb9ccb1eb27f6f4daa66142ab9406461c837b0a`、树 `079651baf094ac683fd6ce4e0c44e8d1cda375e3`、wheel `d1e214ae39f3fc09aeff485214a974a76256bdef9853352ad44dcf6f7dec196d`。Windows 218/218、Linux 39/39，均包含 14 项副本核验；真实修改输入仍被拒绝。不称为同包重跑。
- [修正合入后的候选](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/runs/47672286218) 提交 `042a3b411d8b15b3df80ac610f157cac8b8c8361`，与已审修正树无文件差异。本草稿从这一已受测候选建立，以保证仅有诊断文档的差异。通过的是安装版对封存副本的检查，不是替换账本、来源认定或可在网络盘使用。
     
## 审计问题
1. 请核对 Windows/Python 路径及句柄文件身份与时间字段的语义是否与修正假设相符；如果文件身份拿不到，是否应明确拒绝，而不是退回只看文件名或时间？
2. 请确认没有用放宽正例断言来消除红灯，且两平台继续识别复制期间的真实变更、旁文件、硬链接、活动库和目标冲突。
3. 是否应在同一 Windows runner 保留去敏的路径/句柄身份与时间字段差异证据，并补测不同 Python/本地文件系统的支持边界？保持网络盘、异常中断和未经验证布局的结论独立。
     
仅记录合成测试证据，不改产品、测试、流程或权限；不请求合并、发布或启动审查机器人。