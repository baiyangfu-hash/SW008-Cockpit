# 角色包与上岗

**要回答的问题。** 已批准一张合成 Python 工单。另一位主办只拿到窗口复制的工程号和事项号，需要找到该读的岗位说明、允许改的范围，以及交件时该附什么。安装包已经提供这条路径。[协作入口](../../AGENTS.md) · [上班协议](../../auto_pm/contracts/agent-desk.md)

1. 从原工程复制接手信息。用交接给出的安装版命令和原号运行 `agent desk orient --project-id <PID> --request-id <REQ>`。先核对目标、范围、验收条件和 `next_action`。
2. 读取 `role.status`、`role.role_id`、`role.source` 与 `skill_path`。已有工位时沿用其回执岗位；首次按登记工程的技术栈解析。本例在安装版得到 `resolved / fullstack-engineer / bundled`。照岗位说明读取共享交接规则，并核对 `gates` 与 `receipt_fields`。[岗位解析](../../auto_pm/application/core/agent_desk.py) · [全栈岗位配置](../../roles/fullstack-engineer/role.json)
3. 获准领单后在返回的工位内执行。全栈岗位列出 pytest、ruff 和 mypy；工单批准的检查及范围决定该单实际如何验收。交付回执带工程号、事项号、Run、改动文件、质检结果和回退方案。本人在待签收状态核对成果。[共享流程](../../roles/shared/refs/desk_workflow.md)
4. 若返回 `missing_pack`、`invalid_pack` 或 `unresolved`，保留原号和 `reason`，核对安装资源、岗位清单与登记技术栈。岗位提示标为 `advisory_only`；授权仍由工单裁定。[解析与诊断](../../auto_pm/application/core/role_pack_service.py)

**迁移决定。** 公开产品随包提供产品 PM、全栈、测试、UI 和 PLC 电气五类通用岗位。业务工程已有的同名 `roles/` 目录可能只存业务代码，安装版应识别真正的岗位库，避免覆盖业务文件。团队私有规范独立只读接入。[通用岗位库](../../roles/) · [岗位库测试](../../tests/unit_portable/test_role_pack_library.py)

**验收与踩坑。** 只跑 `role list` 能证明包可枚举。验证上岗还需从源码树外用原事项号查询，并在同一单上完成领取、交件、质检与本人签收。候选 Windows ZIP 已有这条正例。安装版回归还包含业务同名目录、缺包、岗位身份不符和技术栈无法解析；核对负例时应读具体状态与原因。真实 DeepSeek 执行以及真实 PLC 编译、下载仍未验。[安装版正反例](../../tests/unit_portable/test_installed_role_orient.py) · [候选整包实测](https://github.com/baiyangfu-hash/SW008-Cockpit/issues/16#issuecomment-7485449841)

[返回手册索引](README.md)
