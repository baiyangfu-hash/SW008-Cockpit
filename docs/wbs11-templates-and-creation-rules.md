# WBS-11：旧模板与新建规则对照实证（脱敏版）

> **依据来源**：只读对照历史基准快照 `WorkSpacePM`（提交 `2e02ef613e963359a71d809a716bd04ab7f4cc33`，仅作脱敏规则比对，并非公开模板分发源，也不随驾驶舱安装包分发）与新驾驶舱当前基线，严格遵守「模板与真实项目分仓、不搬整库、不写入私有规范原文或真实项目信息」。

---

## 一、模板入口对照

| 模板名称 | 用途 / 模式 | 旧仓形态 | 驾驶舱内置形态 | 说明 |
| --- | --- | --- | --- | --- |
| `plc-standard-project` | PLC 标准单机 / 整线（`mode=standard-project`） | `templates/plc-standard-project/` | 未整套内置 | 新建默认查找 `plc-standard-project`；仅 Siemens 默认可选 `plc-starter` 起步模板，非 Siemens 品牌或专标项目须挂载外部模板仓 |
| `plc-shared-library` | PLC 公共库（`mode=shared-library`） | `templates/plc-shared-library/` | 不回退 `plc-starter` | 需 `library_name`；不把标准单机起步模板误用于公共库 |
| `plc-test-suite` | PLC 公共库验证（`mode=test-suite`） | `templates/plc-test-suite/` | 不回退 `plc-starter` | 扁平测试工程模板 |
| `python-tool` | Python 工具（`stack=python`） | `templates/python-tool/` | 可回退 `python-starter` | 旧模板支持 `package_name` / `cli_command` 从 `project_id` 派生 |
| `plc-standard` | 历史早期 PLC 标准模板 | `templates/plc-standard/` | 已被 `plc-standard-project` 取代 | 仅作旧项目 `_src_path` 历史识别对照 |
| `plc-starter` / `python-starter` | 产品随包的合成起步模板 | — | 内置 `auto_pm/templates/` | 用于零外部配置开箱起步与安装验证，不取代分仓专标模板 |

---

## 二、分仓挂载方式（禁止搬整座工作空间）

外部本地专标模板库目录（由维护者在本机另行检出/准备，并非自动从远程下载的公共源）与真实工程仓库、产品安装包保持分离；运行时仅从下列已核验来源解析模板（严格拒绝符号链接与整仓挂载），增量更新以项目 `.copier-answers.yml` 实际记录的本地有效 `_src_path` 为准：

1. **CLI 偏好绑定**：`auto-pm template library set <templates_dir>` / `show` / `clear`（配置保存在用户配置目录 `template-library.txt`，不修改目标模板库与工程仓库）。
2. **环境变量覆盖**：`AUTO_PM_TEMPLATES_DIR=<templates_dir>`。
3. **整仓与符号链接防护**：拒绝将含有 `SYS-2026-001_WorkspaceGovernance/workspace_registry.json` 的整座工作空间目录直接绑定为模板库，并拒绝任何包含符号链接模板目录或符号链接 `copier.yml` 的目录，以及不含 `copier.yml` 模板子目录的空目录。

---

## 三、项目类型、模式与落点目录规则

| 维度 | 合法枚举 / 约定（正本：`auto_pm/application/core/constants.py`、`paths.py`） |
| --- | --- |
| 技术栈（`stack`） | `plc`、`python` |
| PLC 模式（`mode`） | `standard-project`（默认）、`shared-library`、`test-suite` |
| 项目类型（`project_type`） | `single_machine`、`line_project`、`retrofit_project`、`maintenance_project`、`shared_library`、`test_suite` |
| 业务线（`business_line`） | `SW`、`DJ`、`ZD`、`XT`、`WX`（`resolve_business_line` 白名单唯一正本校验，拒绝非法前缀落盘） |
| 默认落点（`resolve_project_destination`） | `plc` → `<workspace>/0100_PLC自动化/<id>_<name>`；`python` → 若工作空间存在 `01_Project自动化项目管理/Python自动化项目总库/02_在研项目` 则落入其中，否则 `<workspace>/0100_项目/<id>_<name>`；禁止落入工具发布目录 |

---

## 四、项目编号生成规则（防撞号）

1. **格式**：`{业务线}-{年份}-{序号:03d}`（例如 `DJ-2026-001`、`SW-2026-001`）。
2. **按技术栈取默认业务线**（CLI `project create --auto-id` 与工作台 GUI 对齐）：
   - 未显式传 `--business-line` 时，`stack=plc` 默认取 `DJ`，`stack=python` 默认取 `SW`。
3. **防撞号扫描范围**（`ProjectService.generate_project_code`）：
   - 同时扫描工作空间磁盘上可见项目 **以及** `SYS-2026-001_WorkspaceGovernance/workspace_registry.json` 中的全部已登记项目编号（含 `status="deleted"` 已删除保留占位条目），按 `max_seq + 1` 生成，防止已搬离或软删的编号被重新分配导致后续历史冲突。
4. **工程边界**：`project create` 只生成项目骨架与 `.copier-answers.yml`，不暗中修改团队登记表或批准登记；PLC 新建仍以只读规范库与品牌匹配为准。
