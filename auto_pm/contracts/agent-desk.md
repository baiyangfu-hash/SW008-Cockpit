# 驾驶舱 Agent 上班协议

适用于用户在驾驶舱中指定主办的工单。Codex、Claude、Gemini 使用同一个 JSON 接口。负责人先登记提供方，在已登记工作室用本人口令签发该提供方的本机凭据。将凭据文件留在工程和共享目录之外，设置该 Agent 进程的 AUTO_PM_DESK_CREDENTIAL_FILE 指向文件。授权按提供方生效。Windows 上请将文件放在仅当前用户可读的个人目录，访问权限由该目录的 NTFS 权限决定。能读取同一份凭据的进程具有同等权限。


负责人可在安装 wheel 的终端中运行以下示例。把两个路径换成本机路径，目标文件须位于工程和 Git 仓库之外且尚未创建。在提示处输入本人口令。便携版可把命令开头的 `auto-pm` 换成解压目录下的 `.\runtime\python.exe -I -B -X utf8 .\trial_cli.py`。

```powershell
auto-pm -w "D:\工作空间" agent credential gemini --output "$env:LOCALAPPDATA\SW008-gemini.key"
```

给主办 Agent 配置 `AUTO_PM_AGENT=gemini` 和 `AUTO_PM_DESK_CREDENTIAL_FILE`，后者取上述文件的完整路径。交接工单时只复制窗口提供的操作信息。

1. 人在日常窗口提出需求、确认分诊和批准范围。若另有在办任务，由人决定何时切换。把窗口复制的交接内容给主办 Agent。它包含工程号、事项号和当前安装的命令参数。
2. Agent 用交接里的参数调用 agent desk orient，读取 next_action、原事项、允许改的文件、实际规范正文与验收标准。每次操作都带上相同的 --project-id 和 --request-id。
3. 收到 CLAIM 后调用 agent desk claim，取得 run_id 和 workstation。只在该工位中处理授权清单。需要等待负责人、前置工作未完成或租约过期时，保持原单。退出后仍用 orient 查询该事项。
4. 工作完成后调用 agent desk submit。品控用工位实际差异和已批准的验收命令判定。品控失败时，接口返回原因与非零退出码。用原事项号调用 orient，返回的 SUBMIT 表示可在原工位修正后重新交件。重复提交已通过的工单会返回原签收断点。收到 AWAIT_HUMAN_ACCEPTANCE 后交回本人签收。
5. 工位路径、凭据、私人草稿和账本留在自己的驾驶舱。共享文件由负责人另行选择。
