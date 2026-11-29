# M4-R1.1 结构差异

事故副本 WAL 为空，使用 SQLite `mode=ro&immutable=1` 查询。以 11-21 事故前冷备的字节副本比较。该冷备的结构指纹与 M4-05 旧结构锚点逐位匹配。尚未找到 SHA-256 等于 M4-05 原库的字节副本。

| 分类 | 差异 |
| --- | --- |
| 新增表 | `review_decisions`，14 列，现有 0 行。包含图纸 ID、图纸版本、派生图哈希、总账引用和指纹、规则指纹与策略版本、决策与原因、操作者、创建时间及消费记录。 |
| 新增外键 | `drawing_id → drawings(id) ON DELETE CASCADE`。 |
| 新增 CHECK | `decision IN ('approve','reject')`。 |
| 新增索引 | `idx_review_decisions_match`，覆盖 `drawing_id, drawing_version, rule_fingerprint, decision, consumed_operation_id`。 |
| 新增内部索引 | `sqlite_autoindex_review_decisions_1`，承载表内 UNIQUE 约束，覆盖图纸、图纸版本、规则指纹、总账指纹、策略版本与决策。 |
| 既有对象 | 未发现删除或修改。既有对象相对顺序、根页、DDL、表字段、外键均相同。无新增触发器或视图。 |
| SQLite 元数据 | `user_version` 均为 1。内部 `schema_version` 从旧冷备的 1 到事故副本的 55，不能从差值推断变更次数或时点。页大小均 4096，页数 37156→47006，空闲页 1630→27，`application_id` 均为 0，编码均 UTF-8。 |
| 数据页 | 文件哈希及页计数变化独立于结构差异。旧冷备与事故副本跨多个正常业务时段，不能逐页归因。 |

两份 `integrity_check` 均 `ok`。两份 `foreign_key_check` 均发现相同的 29 项 `review_history → drawings` 缺失引用。曾用自增 ID 比较，发现大量重编号或替换。随后按业务键核对，总账的 628 条身份、材质、宽高和图像哈希多重集合一致。图纸以源/派生哈希、类型和图幅位置的组合比较，旧副本 246 条中有 243 条组合未在当前副本匹配。现有副本距事故数日，不能认定这些组合差异发生于本次事故。更多业务行及对应文件的时点一致性未核实。

[完整 sqlite_master、字段和外键清单](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_1_incident_20261125_123559_188/schema_inventory.json) · [结构差异 JSON](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_1_incident_20261125_123559_188/schema_diff.json) · [逻辑对比](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_1_incident_20261125_123559_188/logical_difference.json)
