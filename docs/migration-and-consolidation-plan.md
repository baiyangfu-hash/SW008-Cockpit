# 驾驶舱独立仓：拆仓与融合迁移执行清单

## 裁决（Deprecation Decision Record）

| 项 | 内容 |
| --- | --- |
| 被退役对象 | 混装"大仓"（旧工作空间 + 部署源码 + 实际工程 + Obsidian 规范 + `00_Infrastructure` 产物 + 旧母体 `SW-2026-008` 同处一仓） |
| 替代物 | **`SW008-Cockpit` 作为驾驶舱独立仓**（原地保留、不改名、继续公开），发布链沿用其 GitHub + exe 路线 |
| 保留物 | 全治理（工位 / 账本 / 护栏 / roles / gates）在独立仓内继续存在并 dogfood；母体文档与技术事实搬入独立仓 |
| 理由 | 大仓无单一职责、无法独立发版、无法安全拆分；独立仓已有可运行的发布链与超集代码 |
| 结束态 | 一个驾驶舱产品仓（公开）+ 一个规范库仓（spec-vault）+ 若干工程仓（proj-*）+ 一个私有账本仓（复用 `WorkSpacePM-state`）；大仓只读归档后退役 |
| 支持窗口 | 无外部用户依赖旧发布（用户确认"旧发布没人用，另一台电脑自用"），故不设对外公告期，仅设本机观察期 |

**先写入本文件，不改任何代码，不移动任何目录。** 本清单是执行前的唯一施工依据。

## 已核实事实（Usage Inventory）

| 项 | 静态 / 实测证据 | 结论 |
| --- | --- | --- |
| 新仓 vs 母体代码 | `SW008-Cockpit\auto_pm`（v1.3.5，git 检出，最新提交 2026-12-09）对旧母体 `...SW-2026-008...\auto_pm`（v1.3.3，非 git 检出，447 文件）做 Compare-Object + SHA-256 | **新仓是超集**：`OLD_only=0`、`NEW_only=58`、`common=447`、内容分叉 191。**母体没有新仓缺失的功能** |
| 母体副本的 git 状态 | `WorkSpacePM-main\WorkSpacePM-main` 及其上级目录均**无 `.git`** | 母体只是**快照**，不能"切分支/挑提交"，只能整体冻结归档 |
| 旧发布指针 | `00_Infrastructure\auto_pm\active_release.json` = `1.3.3-51ea07b`（2026-11-30） | 旧发布现役指针在 `00_Infrastructure`，转归档 |
| 旧副本 | `00_Infrastructure\auto_pm\auto_pm\旧副本不维护说明.md`（1.2.4） | 早已声明不维护、不发布 |
| 账本异地备份配置 | `...SW-2026-008...\scripts\state_backup.json` → `https://github.com/baiyangfu-hash/WorkSpacePM-state`（私有，main，stale 24h） | 账本仓 = `baiyangfu-hash/WorkSpacePM-state` |
| 账本本机痕迹 | `.auto-pm` 目录 mtime = 2026-12-01 09:47；**本机无 `continuity.db`** | 活账本已不在本机；备份仓大概率陈旧（远超 24h 阈值） |
| 母体已知缺陷 | `docs/architecture-assessment.md` 点名三处：`paths.py` 从包位置推算偏好、控制根默认落进工程 `.auto-pm`、发布运维依赖工程根脚本 | 新仓已按此重构并发布 `release-notes\v1.3.5.md`（解除接管 + 恢复重绑定） |
| 唯一快照位置 | 用户自述：git 快照在**另一台已损坏的电脑**上 | 当前**没有任何独立 / 不可变副本**，备份冗余 = 0（最高风险项） |

## 依赖分类与迁移批次

批次以"维护成本小、可理解、可回退"为准；每批含动作 / 验收证据 / 回退 / 停止条件。

| 批次 | 范围 | 依赖方 | 可回退 | 依赖前置 |
| --- | --- | --- | --- | --- |
| B0 | 冻结 + 第一份快照 | 全部 | 是（只加副本） | 无（最先做） |
| B1 | 定仓 | 驾驶舱本体 | 是（不删原物） | B0 |
| B2 | 搬母体文档进独立仓 | — | — | **取消（2026-12-10）** |
| B3 | 发布链合一 | exe 发布 | 是（旧链留归档） | B1 |
| B4 | dogfood 接线 | 治理自身 | 是 | B3 |
| B5 | 拆旁支（规范库 / 工程） | 规范库、工程 | 是 | B0、清引用 |
| B6 | 退役大仓 | 全部 | 否（最终） | B1、B3–B5 全部静默 |

## 分批执行

### B0 冻结 + 第一份快照 —— 完成（2026-12-10）

- **动作 / 结果**
  1. 只读冻结标记：`_FROZEN_迁移冻结.md`（新增，不改动原内容）。
  2. 本机归档：`_migration\B0\` 下 3 个 git bundle（`_v135_test_copy` / `DJ-2026-005` / `SW008-Cockpit`，均 `git bundle verify` = `is okay`）+ `源程序` / `图纸` / `规范` 三个 zip；母体 `WorkSpacePM-main.zip`（201 MB）留原位。
  3. 校验：`_migration\B0\SHA256SUMS-B0.txt`（UTF-8 无 BOM）。
  4. **离机副本**：用户裁定 `_v135_test_copy` / `DJ-2026-005` 仅为测试文件，不要求离机；离机闭环转由 B2（文档）与 B5（规范库）承担。
- **验收证据**：`SHA256SUMS-B0.txt` 校验通过；bundle `verify` 全绿；无"独有且无离机副本"的资产遗留。
- **回退**：纯新增副本，无需回退。
- **Red flag 覆盖**：防止"旧系统退役后仍留数据/成本" —— 归档是本机可恢复副本，离机由 B2/B5 补。

### B1 定仓

- **动作**：确认 `SW008-Cockpit` 为驾驶舱独立仓（原地、不改名、继续公开）；更新其 `README.md` / `AGENTS.md` 的定位描述，指明它是母体的后继与唯一发布源。
- **验收证据**：仓库可独立 `clone`、独立构建、独立出 exe。
- **回退**：仅文档改动。
- **停止条件**：若发现独立仓缺关键文件导致无法独立构建，停并先补全。

### B2 搬母体文档 —— 取消（2026-12-10）

经逐目录实测，**母体没有必须搬进新仓的文档**，本批次取消。原判断（"把母体文档复制进 `docs/legacy-mother/`"）基于未核实的目录名，已作废。

实测依据：

| 目录 | 实测内容 | 性质 | 结论 |
| --- | --- | --- | --- |
| `01_Project自动化项目管理` | `Python自动化项目总库\{02_在研项目,03_归档,智能体团队}`（含母体 SW-2026-008 本体）、`.trae\rules`、`00_通用规范` | 实际工程库 | 无关，归 B5 工程仓 |
| `0100_PLC自动化` | `DJ-2026-000/005/009/011`（`OB1`/`FB100`/`DB1`/`PRD`/`Test`）、`01_SharedLibraries`、`_archive` | 实际 PLC 工程 | 无关，归 B5 工程仓 |
| `docs` | `handover\`（28 份操作手册）、`design\`、`功能清单.md` | 母体操作手册 | 引用 `SW8/`、`roles/shared/refs/agents_附录/`、`reviews/tools/audit_pr.py`、`.trae/`——新仓无这些路径；搬入即制造第二本冲突规则书 |
| `reviews` | 审计报告、签字检查、`patches\`、`rel7-switch-evidence\`（`d07m_db_backup.txt`、`d07m_deploy*.out`） | 审计/部署证据 | 无关，属历史证据，留归档 |
| `roles` | 6 个角色包（`role.json`+`SKILL.md`） | 角色包 | 新仓已有一模一样的 6 个，无需搬 |
| `SYS-2026-001_WorkspaceGovernance` | 治理项目文档 | 独立治理项目 | 归 B5 工程仓 / 归档 |
| `管理工具测试` | `.gitkeep`+`README.md` | 占位 | 无 |

- **验收证据**：新仓 `AGENTS.md` / `HANDOFF.md` / `roles/` / `docs/` 已自成一套，可独立构建、独立发布，不依赖母体文档。
- **回退**：无需（未执行任何复制）。

### B3 发布链合一 —— 重界定（2026-12-10）

实测结论：**新仓发布链已强于旧链**，本批不是"合并两条链"，而是"归档旧链 + 登记唯一差异"。

| 能力 | 旧链 `00_Infrastructure` | 新仓 |
| --- | --- | --- |
| 版本切换 | `active_release.json` 指针 + `releases/<ver>/` | `release deploy`：preflight → books → build → switch → 自检 → 自动回滚 |
| 发布门禁 | 无 | `release ship <commit>` 拉该 commit 的云端 gate 裁决 + 审计签字 |
| 构建期完整性 | — | `packaging/windows/build.ps1` 校验 MinGit SHA-256，不匹配即拒绝 |
| 启动期完整性 | `launcher/launch.py` → `resolve_release`：每次启动校验载荷 SHA-256，失败改上一版或拒绝启动（fail-closed） | `packaging/windows/Launch.cs` **不校验载荷**，只做环境隔离 + 退出码处理 |

- **动作**
  - (a) `00_Infrastructure`（**旧发布区唯一归属**，B2 已排除）整体转只读归档：`releases/` 7 个 `1.3.3-*` 载荷、`launcher/`、`active_release.json` / `previous_release.json` 指针、`deployment_manifest.json`、`bin/pm-as-agent.ps1`。
  - (b) **已登记的已知差异：决定不补、只记录**（2026-12-10 用户拍板）。新 exe 启动器不做启动期载荷校验。理由：新模型是"整包 zip 整体替换"，完整性由下载 + Release 公布 SHA-256 保证（`release check-update` 会比对）；旧模型是"就地切版本"，才必须在启动时校验。**需要补校验的触发条件**：便携包局部解压失败、磁盘损坏、被就地篡改 —— 这些场景下新模型不会在启动时拒绝。
- **验收证据**：旧链归档完整、可还原；新链路能出新版本（`release deploy` 自检 + 自动回滚可复现）；差异已登记且触发条件写明。
- **回退**：保留旧链归档；新链发布失败由 `release deploy` 自动回滚。
- **停止条件**：`release deploy` 自检或回滚实测不通过则停止发布。
- **注**：正式打 tag / 出 Release / 产物晋级前，须另读 `release-build-reproducibility` 与 `production-readiness-review` 两个 specialist 并产出对应评审件（本节不豁免该流程）。

### B4 dogfood 接线

- **动作**：用**自己发布的 exe**治理独立仓自身（工位 / 账本 / 护栏 / roles / gates 全部启用），跑通一张完整任务卡（澄清 → 起草 → 隔离工位执行 → 独立验证 → 用户终验）。
- **验收证据**：该卡在独立仓账本内留下可查询记录；`pm missions` / `pm pending` / gates 结果可复现。
- **回退**：停用自治理入口，回到人工流程。
- **停止条件**：若 exe 无法治理自身（能力缺陷），停止并先修能力，**不得**以"人工替代"掩盖。

### B5 拆旁支

- **动作**
  - `00_Obsidian_Base全局规范文件仓库` → **spec-vault 独立仓**（私有，只读挂载）。
  - 实际工程 → **proj-\* 独立仓**：`01_Project自动化项目管理`（含 `Python自动化项目总库` 与母体 `SW-2026-008_auto-pm`）、`0100_PLC自动化`（`DJ-2026-000/005/009/011`、`01_SharedLibraries`）、`SYS-2026-001_WorkspaceGovernance`。
- **前置（缺一不动）**：① 私有规范库与各工程仓**各自先有离机副本**；② `spec_registry.json` 内指向旧工作空间路径的引用清点完毕并改为新仓地址；③ 本批只在 B3 / B4 稳定后进行（真实工程数据搬运不可逆，排在最后）。
- **验收证据**：各新仓可独立 clone；规范库只读挂载仍可用（`auto-pm spec vault set "<路径>"`）；工程绑定不污染工程目录。
- **回退**：新仓是复制，原件留归档。
- **停止条件**：存在未解决的路径引用则停止该支。

### B6 退役大仓（要用户原话授权）

- **动作**：disable（停止作为工作入口）→ watch（至少一个代表性业务周期，观察无引用/无脚本/无任务依赖）→ delete。
- **验收证据**：watch 期内无任何入口指向大仓；引用扫描为零。
- **回退**：**无**（故必须用户明示同意后才执行）。
- **停止条件**：watch 期内任一引用出现即回退到 disable 状态。

## 反滑坡控制（Backsliding Prevention）

- 独立仓 `README.md` / `AGENTS.md` 明示：禁止再把工程 / 规范 / 部署产物写回产品仓。
- 规范库与业务工程通过**外挂只读 / 显式绑定**接入，不复制进产品仓。
- 旧发布入口在归档中标"已退役"，防止新文档继续引用旧路径。

## 账本处置结论（Ledger Disposition）

- **不复用活账本**：本机无 `continuity.db`，备份仓 `baiyangfu-hash/WorkSpacePM-state` 大概率陈旧（>24h）。
- **只作历史证据留存**：旧备份保留在归档中，不作为新仓活账本。
- **新仓重建账本**：独立仓在 B4 用自身 exe 重建 `.auto-pm/continuity.db`（不入 Git），异地备份继续指向**私有** `WorkSpacePM-state` 仓。
- **公开 / 私有边界**：代码仓公开、账本仓私有；push 前仍走脱敏 + 事件链校验（`lease_token → REDACTED:<fingerprint>`）。

## 最终退役清单（Final Retirement Checklist）

- [ ] 代码 / 配置 / 数据 / 凭证 / 告警 / 看板 / 运行手册 / 文档 / 成本项均已在独立仓重建或明确保留理由
- [ ] 旧发布指针 / 旧副本 / 旧 `00_Infrastructure` 全部转只读归档并标注退役
- [ ] 对应旧路径的引用扫描为零
- [ ] 快照（本机 + 远端）留存且有保留期与处置日
- [ ] watch 期内无引用回流

## 例外 / 期限策略与观察窗指标

- **B6 的 `delete` 无期限**：不进入任何自动排期，只认用户**明确原话**授权；未授权前永久停在 disable + watch。
- **冲突默认停手**：B2（文档复制）、B5（拆旁支）遇同名文件内容冲突时，默认"停下人工裁决"，**不做静默覆盖**；B3（发布链）遇 fail-closed 实测不通过即停止发布。
- **B6 观察窗唯一放行证据**：引用扫描为零 **且** 无脚本 / 计划任务 / 入口指向大仓；watch 期内任一引用出现即回退到 disable。
- **例外需留痕**：任何跳过验收证据的操作，须在独立仓 `docs/` 记录原因、范围与恢复方式。

## 待用户确认的逃生口

- 母体文档以"复制"进独立仓（原件只读归档）：默认走。
- 母体 `.auto-pm/decisions|artifacts|reports`：只读归档，不 restore。
- 大仓 `delete`：仅在你给出**明确原话**后执行。
