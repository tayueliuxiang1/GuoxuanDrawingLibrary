# M4-R1.2.3 业务兼容性与 Agent 账本

## 原型与正式业务的对应

| 业务 | 已验证或计划 |
| --- | --- |
| 图纸查询 | 真实管道已访问合成图纸。正式查询映射到 Repository，保留分页、筛选与权限 |
| 审核草稿、OCR 宽高回填 | 草稿按 SID 读写和幂等已验证。GUI 后续通过数据契约提交确认后的值。原 OCR、CAD、宽高推荐源码无需改造算法，本轮未接 GUI。 |
| 人工审核和入库 | 继续复用规则、图组、乐观版本、来源哈希及正式入库门禁。原型没有 ConfirmReview 或生产批准的远程方法 |
| Excel 总账 | 交互会话可复用现有 `append_native_xls`；需要单独验证真实总账复杂样式、公式、多类截面图及独立身份下的任务通道 |
| 文件移动、入库回执及恢复 | 合成图纸及工作簿的补偿和持久标记已验证。生产须复用原 AdmissionService 的文件权限、工作簿锁、图组和日志，服务统一协调 |

## Agent 四张表

| 表 | 业务用途 |
| --- | --- |
| `agent_tasks` | 任务计划、幂等、阶段状态、最终报告引用 |
| `agent_steps` | 编排步骤依赖、租约、版本、重试和结果 |
| `agent_effects` | 图纸与工作文件的预期操作、前后哈希和提交状态 |
| `agent_events` | 任务审计事件、操作者及动作结果 |

现在这四张表与正式业务使用同一 `DatabaseManager` 及实际数据库。`AppContext → LocalFirstDrawingAgent → LocalFirstAgentLedger.__init__ → initialize` 会在构造时执行四张表的 `CREATE TABLE IF NOT EXISTS`。Agent 账本直接读写，编排、恢复、审校暂存和任务事件依赖这些记录。它们是用于正式流程的运营、幂等与审计数据。纯识别中间产物可在工作区。建议目前把四张表纳入**受控正式 Schema 迁移**，先保留现有归属，禁止工作者直接读库。后续若要拆分 Agent 库，需证明租约、效果落地、回执与业务恢复不会失配。现有归属与源码均未修改。

[表定义与构造链](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/agent/ledger.py:90) · [编排构造](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/agent/orchestrator.py:75) · [桌面装配](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/apps/desktop/context.py:142) · [现有入库事务](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/admission.py:493)
