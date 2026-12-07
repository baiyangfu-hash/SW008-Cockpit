# 外部 Agent 受控领单与交付流程（`agent-desk.v1`）

> 适用于由用户在驾驶舱登记并授权主办的外部 AI（如 Gemini、DeepSeek、Claude、Codex）。命令细节以 `auto_pm/contracts/agent-desk.md` 为准。

## 1. 上岗前准备（由负责人本人完成）

1. 在目标工程目录执行 `auto-pm -w "<工程目录>" studio open`（个人单工程）或使用已登记工作空间。
2. 负责人登记外部提供方并签发工程外凭据文件：`auto-pm -w "<工程目录>" agent register <provider>` 与 `auto-pm -w "<工程目录>" agent credential <provider> --output "<凭据路径>"`。
3. 给外部 Agent 进程注入 `AUTO_PM_AGENT=<provider>` 与 `AUTO_PM_DESK_CREDENTIAL_FILE=<凭据路径>`；凭据文件严禁放入工程目录或 Git 仓库。

## 2. 领单、实施与交件四步

1. **查询工单（`orient`）**：调用 `auto-pm -w "<工程目录>" agent desk orient --project-id <PID> --request-id <REQ>`，检查 `next_action`、原话需求、允许改动清单、外挂规范正文与验收标准。未获批或未聚焦时按返回状态等待，不擅自改动任何文件。
2. **领取工位（`claim`）**：仅当 `next_action` 为 `CLAIM` 时调用 `agent desk claim`，获取专属 `run_id` 与独立 Git worktree `workstation`。所有文件编辑严格限定在该工位目录与批准清单内，绝不直接改写原工程主目录。
3. **自检与提交（`submit`）**：完成改动并自跑测试后调用 `agent desk submit`。驾驶舱将独立校验工位基线、实际改动清单、验收命令及技术栈质量门（Python 含 `pytest`/`ruff`/`mypy`）。
4. **失败修正与交回终验**：品控拒绝后返回非零退出码与失败原因；再次 `orient` 若为 `SUBMIT`，在原工位修正后重提，不重复新建 Run。返回 `AWAIT_HUMAN_ACCEPTANCE` 后立即交回用户本人验收与收口。

## 3. 安全与隔离说明

- 越界新增或修改未申报文件会在 `submit` 阶段被直接拒收，且原工程目录在人工签收前保持不变。
- 上述机制属于工作树与事后门禁控制，不等价于操作系统级进程文件系统沙盒；切勿将拒收机制表述为宿主权限隔离。
