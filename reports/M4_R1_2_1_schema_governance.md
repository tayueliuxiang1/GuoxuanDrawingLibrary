# M4-R1.2.1 Schema 版本治理

**HOLD。** 当前声明版本为 V1，V2 为候选迁移版本。未执行正式迁移、补表、自动修复或恢复。

`review_decisions` 归属工程审校决策，绑定图纸版本、派生文件、总账及规则策略指纹，并可记录入库消费。其业务索引用于匹配对应裁决，SQLite 自动索引支撑表内 UNIQUE 约束。历史上此结构通过 `initialize → _init_review_decisions` 的 `IF NOT EXISTS` 在 V1 内补建，旧版号未区分含表和缺表两种状态。

R1.2 为已认定的正式库提供结构检查分支。查询当前 `user_version` 和对象定义，在内存库生成决策表及索引定义进行对照。正式分支没有调用写入初始化。静态检查能说明代码分支意图。本轮止于防护绕过，**未执行**正确库完整桌面启动、缺表、版本不符、字段不符、索引不符和失败后内容不变的六项隔离矩阵。

| 治理项 | V2 设计 |
| --- | --- |
| 当前识别 | 区分 V1 缺决策表、V1 已有同构决策表，以及未知或冲突结构 |
| 迁移前 | 只在可信副本检查 schema 指纹、外键、完整性和未完成业务事务，确认可恢复备份与维护窗口 |
| 授权 | 显示实际库路径、拟执行 SQL、目标指纹、备份和停机影响。明确获批后才启动迁移 |
| 执行 | 已有同构表核对并明确登记，缺表分支按获批 DDL 创建，不删除现有表和索引。未知分支停止 |
| 记录 | 记录迁移 ID、操作者、审批、开始和结束时间、来源及目标指纹、备份指纹、SQL 或版本、退出状态和异常 |
| 结果 | 完整性、外键差异、关键业务表及版本验收均通过后才激活。以事务控制 DDL、版本及内部记录。结果另写受控外部审计记录 |
| 失败与回滚 | 提交前回滚事务并保全现场。提交后需要回退时，另行授权并评估后续业务写入，使用已验证的一致备份 |
| 首次建库 | 仅对全新目标使用获批的完整初始 Schema。既有库永远进入检查或单独迁移分支 |

事故首次建表进程依然为 `ORIGINAL_SCHEMA_CREATION_PROCESS_UNRESOLVED`。由于防护绕过已确认，**不满足恢复 M4-R1.3 的条件**。待进程隔离整改、路径反例与启动矩阵全部取证后，再申请下一阶段。

[正式库检查代码](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/database.py:250) · [决策表定义](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/database.py:387) · [事故链路](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/M4_R1_1_write_path_trace.md)
