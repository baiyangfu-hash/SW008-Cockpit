# WBS-11 模板与新建规则能力对照

本文只列公开产品能力和合成验证范围。外部模板须由维护者另行准备。随包起步模板不包含完整历史模板，本文也不提供私有模板内容、来源或迁移承诺。

## 创建时选择模板

| 场景 | 模板选择 | 边界 |
| --- | --- | --- |
| PLC 标准工程 | 优先 `plc-standard-project` | 仅匹配 Siemens 的标准模式可用随包 `plc-starter` 起步 |
| PLC 公共库与验证工程 | 分别使用 `plc-shared-library`、`plc-test-suite` | 不用标准工程替代 |
| Python 工具 | 优先 `python-tool` | 缺少时可用随包 `python-starter` 起步 |

`template library set / show / clear` 管理本地模板库偏好。创建时环境变量 `AUTO_PM_TEMPLATES_DIR` 优先于本地偏好，外部库优先于随包模板。只绑定独立模板目录，不绑定整个工作空间。切换偏好不会迁移已有工程。

## 更新已有工程

`template update` 沿用已有运行身份检查和显式 `--overwrite` 要求。更新依据是工程答案记录中的原始本地绝对路径、原 Git 仓库及可解析的历史版本。原来源或配置不能核实时停止更新，保留原件。不会从当前库或安装包选择同名模板代替。仅看到模板名或预览信息不足以确认可以更新。

## 自动编号

`project create --auto-id` 默认对 PLC 使用 DJ，对 Python 使用 SW。显式业务线沿用现有白名单。只计算本工作空间、该业务线、当年的号段。

- 扫描当前可识别工程和登记表，已删除或移走但仍有登记的编号继续占号。
- 取最大序号加一，范围为 001 至 999。扫描不完整、登记不可读、相关编号无法解析或号段已满时停止发号。浏览仍可展示可读记录。
- 自动发号不等于登记、审批或跨工作空间占号。新建和更新均沿用原业务检查。

## 核对入口

模板选择见 `constants.get_template_name` 和 `template_library.resolve_template_dirs`，更新见 `TemplateService.update_template`，编号见 `ProjectService.generate_project_code` 与 `ProjectScanner.scan`。合成用例位于 `tests/unit_portable/test_wbs11_templates_and_creation.py`。
