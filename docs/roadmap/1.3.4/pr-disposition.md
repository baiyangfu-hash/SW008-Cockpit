# 1.3.4 候选分支与历史 PR 归属

2026-12-05 的盘点以 `main` 的 `b37682a1d064d82be9db289ebe0de48f7411eed7` 和 #15 的 `2d6afd0412a54cf06f1ed36f83ed2508420339ea` 为快照。归属结论仅适用于表中提交。关闭旧 PR 前应复查 head 是否变化。关闭保留讨论与原分支。[集成候选 #15](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/15) · [GitHub 阶段交接 #16](https://github.com/baiyangfu-hash/SW008-Cockpit/issues/16)

## 当前交接

- #15 是指向 main 的集成草稿。负责人于 2026-12-05 授权将通过独立复核与 Windows 验收的 R1/R2 切片合入 #15 的候选分支。主线合入和正式发布仍由负责人单独决定。历史 PR 关闭按归属另行处置。
- #17 已于北京时间 10:55 合入候选。切片为 `af2972366f0835db00e058635266273cc067c25a`，候选合并提交为 `312e6b3011656bfe605a3a9aa7829cc22d8ae6dd`，合入后的代码树和 Windows 受测代码树均为 `dedda809e8067aa620c39ee107dd716c452317ce`。[独立复核](https://github.com/baiyangfu-hash/SW008-Cockpit/issues/16#issuecomment-7430495531) · [合并记录](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/17) · [集成候选作业](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/runs/47470355389)
- #18 直接指向 #15 的候选分支。对照更新后的候选，新增量为一笔提交、五个文件，GitHub 试合并代码树与 #18 实测对象相同。每次合入仍须核对当时的对象、独立复核回执和 Windows 结果。出现冲突或合成代码树有变化时，对最终组合复验。[#18 候选差异](https://github.com/baiyangfu-hash/SW008-Cockpit/compare/312e6b3011656bfe605a3a9aa7829cc22d8ae6dd...3d922e66e1634f6f74869526020c07a13be21df7)

## 13 张历史 PR

表中“相同”按文件路径、Git 对象和文件模式比对，也计入两侧均已删除的路径。分母是该 PR 相对自身合并基点改动的路径数。完整提交进入 #15 的历史后，后续改动仍可能修改同一文件；未在其历史中的提交，则需检查是否有等效实现。

| PR | 当时目标 | 源提交 | 完整提交在 #15 历史中 | 与 #15 相同的改动路径 | 对这张旧 PR 的建议 |
|---|---|---|---|---:|---|
| [#1](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/1) | `main` | [deca4823](https://github.com/baiyangfu-hash/SW008-Cockpit/commit/deca4823cc85069fc79a8c9b6537e9b18625053f) | 否 | 2/8 | 保留，R3.1 核对功能去向 |
| [#2](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/2) | `codex/remember-last-workspace` | [33b69e36](https://github.com/baiyangfu-hash/SW008-Cockpit/commit/33b69e36d0e809617028e42e721fd729b0c0a10a) | 否 | 2/24 | 保留，R3.1 核对功能去向 |
| [#3](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/3) | `codex/separate-workspace-data` | [a8956653](https://github.com/baiyangfu-hash/SW008-Cockpit/commit/a8956653ec71ff9beb22d5664dbe689fe550f039) | 否 | 0/20 | 保留，R3.1 核对功能去向 |
| [#4](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/4) | `codex/pause-workspace-management` | [d0d29fe3](https://github.com/baiyangfu-hash/SW008-Cockpit/commit/d0d29fe375b093acf2811d54b532025c14f84c9c) | 否 | 24/40 | 保留，R3.1 核对功能去向 |
| [#5](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/5) | `codex/shared-spec-vault` | [073b562a](https://github.com/baiyangfu-hash/SW008-Cockpit/commit/073b562ac44bd08ede7f549cefd67d4d0d36ce7a) | 否 | 0/31 | 保留，R3.1 核对功能去向 |
| [#6](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/6) | `codex/idempotent-completion` | [90d92592](https://github.com/baiyangfu-hash/SW008-Cockpit/commit/90d92592cfdc5711b85dc5202e713e7787956cec) | 否 | 0/19 | 保留，R3.1 核对功能去向 |
| [#7](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/7) | `codex/recover-interrupted-release` | [f2650058](https://github.com/baiyangfu-hash/SW008-Cockpit/commit/f26500581d78e8824f9f5a093f57bf0fa2ce7738) | 否 | 0/23 | 保留，R3.1 核对功能去向 |
| [#9](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/9) | `main` | [00f92451](https://github.com/baiyangfu-hash/SW008-Cockpit/commit/00f9245152fb53581ef3af4ad533b25515715f37) | 是 | 54/123 | 已吸收，可在授权后关闭 |
| [#10](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/10) | `codex/personal-cockpit-workflow` | [886fc1ff](https://github.com/baiyangfu-hash/SW008-Cockpit/commit/886fc1ff89412b85ef96608ae255ede4aba285dd) | 是 | 21/53 | 已吸收，可在授权后关闭 |
| [#11](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/11) | `main` | [536fd35d](https://github.com/baiyangfu-hash/SW008-Cockpit/commit/536fd35d79ed0475fd7a479a389cc1bd7e70aceb) | 否 | 6/8 | 变量表实现和专项验收已覆盖，详见下文 |
| [#12](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/12) | `codex/m1-protect-project-data` | [79403ce8](https://github.com/baiyangfu-hash/SW008-Cockpit/commit/79403ce848006380f9f13714d3d8cb2aebaa3def) | 是 | 33/76 | 已吸收，可在授权后关闭 |
| [#13](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/13) | `codex/m1-studio-controls` | [b924476d](https://github.com/baiyangfu-hash/SW008-Cockpit/commit/b924476dee72fb95929a08e28b7c455cb5e7d239) | 是 | 22/43 | 已吸收，可在授权后关闭 |
| [#14](https://github.com/baiyangfu-hash/SW008-Cockpit/pull/14) | `codex/m2a-daily-triage` | [396a2a7a](https://github.com/baiyangfu-hash/SW008-Cockpit/commit/396a2a7af1dbbca4ece0a827b96c07df21a88fee) | 是 | 93/108 | 已吸收，可在授权后关闭 |

#13 的目标是 #12 所在分支，#14 的目标是 #13 所在分支。历史 PR 中直接指向 main 的是 #1、#9、#11。旧链若改变中间分支，后续 PR 的差异也随之变化。经过归属确认的历史 PR 应关闭并链接接替者。

## #11 的单独证据

八条改动路径中，六条在 #15 具有相同的 Git 对象和模式，包含变量表模型、编辑界面、编码处理和专项测试。第七条 `delivery_bridge.py` 的三个相关方法 `_var_table_path`、`loadVarTable`、`saveVarTable` 的 Python 语法树逐项相同，另有对规范报告的后续修改。第八条是安装验收驱动。#11 单独生成 `variable-table.xml`，#15 已把同一批用例并入 `project-data-checks.xml`，实际 Windows 记录中三项均通过。若有人仍按旧报告文件名取数，需要改用合并后的报告。[#11 独立提交](https://github.com/baiyangfu-hash/SW008-Cockpit/commit/536fd35d79ed0475fd7a479a389cc1bd7e70aceb) · [#15 Windows 验收](https://github.com/baiyangfu-hash/SW008-Cockpit/actions/runs/47336103273)

## #1–#7 的后续验收

这七张的 head 均未进入 #15 的提交历史。#2–#7 各有改动路径在 #15 仍与各自基点相同，例如 #2 的工程数据定位、#5 的变更状态日志和 #7 的 GitHub 连接模块。路径差异还不能判定功能遗失或废弃。R3.1 按功能查找替代入口和真实验收结果，给出“已有等效实现、接受退役、需单独补卡”之一。#1 则需核对同路径后续改写的语义。完成归属和处置授权后再更新 PR 状态。[R3.1 WBS](wbs.md)

**复核方法。** 对每张 PR，取 GitHub 报告的 head 和 base，计算 `git merge-base BASE HEAD` 及 `git diff --no-renames --name-only MERGE_BASE HEAD`，再用 `git ls-tree -r` 逐径比较。提交包含关系用 `git merge-base --is-ancestor HEAD TARGET`；#11 另查桥接方法、测试文件及安装报告。上述路径计数用于定位复核点。
