# M4-R1.1 生产数据库完整性事件

**结论 HOLD。** 已定位生成结构变化的初始化代码，也确认当天桌面端曾连接生产数据库并提交四次截面更新。缺少历史进程身份与事故前即时数据库副本，无法确认首次执行 DDL 的具体进程，也无法排除其他业务数据变化。M4-R2 与封版继续暂停。

## 现场与冻结

11 月 25 日 12:35–12:36（北京时间）记录 DB、WAL、SHM 并逐个保全。每个源文件在读取前后及副本上的 SHA-256、大小和修改时间一致，WAL 为 0 字节。采用连续复制与前后校验，未取得原子文件系统快照。副本三件齐全，采集边界内未观察到漂移，无法保证复制间隙绝无瞬变。未使用原库 SQLite 连接。Restart Manager 分别查询三件均成功且未报告使用者。查询仅覆盖当时 Restart Manager 可见的使用进程。进程清点仅发现两项无关 Python MCP 进程。未终止用户业务。

| 文件 | 大小 | 北京时间最后修改 | SHA-256 |
| --- | ---: | --- | --- |
| DB | 192536576 | 11-25 11:45:59.359 | `b45f6a85779440a138d669c1b585c55cab9e6d12c82e25f9255dbba374bf55f9` |
| WAL | 0 | 11-25 11:54:26.008 | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855` |
| SHM | 32768 | 11-25 12:31:01.839 | `fd4c9fda9cd3f9ae7c962b0ddf37232294d55580e1aa165aa06129b8549389eb` |

M4-05 记录的旧 DB 原始 SHA-256 为 `5ef4a133af0a8a93536e2fbe8211a906cda7b99e462c408b60a296fa2de145ce`。旧结构指纹为 `schema-v1:a374251030081aa39a956a8916769ac160dd4254f974ed43979b52b7fe7751a1`。现结构指纹为 `schema-v1:14a5643801a299775f6977feb7e6ff296f7268c5b8268aa71759235adec0277a`。

## 处置

- 主库结构完整性检查为 `ok`。外键检查为 29 条既有同组同键问题（审核历史引用图纸），与匹配旧结构的 11-21 副本相同。
- 628 条总账业务行身份及指定字段（材质、宽高等）、628 条截面资源内容哈希在两份副本一致。图纸内容身份差异显著，比较跨了四天，不能定性为此次事故造成。
- 没有旧生产字节副本或完整的审计记录，整体数据损失不能确认或排除。现有证据不支持直接回退或人工补数。匹配旧结构的 11-21 副本并非 M4-05 时点数据，恢复会使已证实的后续业务变更面临丢失风险。
- 建议先核对 08:57 桌面启动来源，以及 M4-05 到当日启动前的备份或审计记录。以事故副本为基准核实人工保存和改动来源，再决定是否需要受控的生产处置。已知新增表为审校决策证据表，现场无记录，暂无证据表明新增结构阻断既有业务。
- 生产 DB/WAL/SHM、治理策略、封版基线本轮均未写入。未恢复或清理任何生产资产。测试冻结期间仅对副本执行独立 SQL 复现及防护原型，不启动整套回归。

[现场清单](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_1_incident_20261125_123559_188/capture.json) · [句柄调查](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_1_incident_20261125_123559_188/handles.json) · [业务差异统计](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_1_incident_20261125_123559_188/logical_difference.json) · [收尾哈希核验](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_1_incident_20261125_123559_188/final_check.json) · [M4-05 记录](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/M4_05_governance_audit.md)
