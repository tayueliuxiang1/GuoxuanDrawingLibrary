# M4-R1.2 Schema 初始化治理

**ORIGINAL_SCHEMA_CREATION_PROCESS_UNRESOLVED。** R1.1 已证明现行初始化 SQL 可重现事故结构，日志也能确认桌面曾打开正式库。现有证据无历史进程记录或逐条 DDL 审计，无法确认谁第一次建表。

`review_decisions` 存储工程审查中允许或拒绝继续的裁决与证据指纹，绑定图纸版本、派生文件、总账和规则策略，入库时可记录消费。业务匹配索引用于查找对应图纸版本和未消费裁决，自动索引承载 UNIQUE 约束。旧代码在 `DatabaseManager.initialize` 中无条件调用这段 `IF NOT EXISTS` DDL，即使已有 `user_version=1`。旧冷备条件仅在版本号落后时触发，因此这段同版本结构新增可能绕过升级冷备。

本轮把正式库启动改为查询当前版本、图纸表和 `review_decisions` 相关结构。决策表、索引和 DDL 来自同一初始化函数生成的内存参照，禁止启动时把缺失结构补进生产文件。缺少库、版本不匹配、决策表结构不匹配时明确失败。这个检查覆盖本次结构变更，未取代完整生产 Schema 合同验证。缺失正式库的全新工位也需要走单独授权的建库流程，现有首次启动引导尚未适配该流程。

## 独立迁移方案，待批准

1. 为审校决策结构引入单独版本，候选为 V2，记录 V1 缺表和 V1 已有同构表两种来源。先以副本检查既有版本、对象、外键、完整性及所有未完成事务。指纹不匹配停止。
2. 维护窗口取得授权和独占控制后，制作一致备份并核验 DB/WAL/SHM、文件哈希与恢复可读性。迁移记录需含来源指纹、目标版本、操作者、时间、批准凭据和 SQL 版本。
3. 在单事务内应用获批 DDL 并记录版本。同构表采用明确验收与登记，不删除已有表及索引。失败回滚事务并保留诊断。事务结束后复查完整性和业务契约。已提交后的恢复需要另行批准并核对是否已有新业务写入。
4. 隔离库保留独立初始化能力。未执行 V2、正式库迁移、恢复或治理基线变更。

[正式库只读检查](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/database.py) · [审校规则门禁](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/rules/engineering_admission_gate.py) · [R1.1 写入证据](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/M4_R1_1_write_path_trace.md)
