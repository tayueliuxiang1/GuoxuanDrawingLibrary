# M4-R1.1 写入来源追踪

| 北京时间 | 已核实证据 |
| --- | --- |
| 11-25 00:33 | M4-05 报告记录旧 DB SHA-256 及受保护结构锚点匹配。 |
| 08:36:36 | R1 单元、GUI、黄金/治理第一批 JUnit 开始。初轮集成日志同期建立。 |
| 08:57:56 | 生产日志 `APP_START` 明确记录正式 DB 的绝对路径与 `isolated_db=false`。日志由 `AppContext` 返回后发出。缺少 PID、启动者、运行源码指纹。 |
| 08:59:07、08:59:28、09:00:58、11:45:59 | 框选保存事件与事故副本 4 条记录的路径和 `updated_at` 对应。最后一条记录更新为 11:45:59.299，事件为 11:45:59.468。 |
| 11:46:36–12:11:31 | 最终集成回归 237 项的 JUnit 时间；在最后一条已证实业务写入之后开始。早一轮测试确实与应用启动在时间上重叠。 |
| 12:25–12:31 | 有直接使用 `mode=ro` 的现场诊断脚本和治理指纹脚本。无逐进程文件 I/O 记录。 |

**结构机制已复现。** `create_application → AppContext → DatabaseManager.initialize → _init_review_decisions → CREATE TABLE IF NOT EXISTS + CREATE INDEX IF NOT EXISTS`。初始化在桌面启动日志前执行。即便已有 `user_version=1`，审校决策表仍会检查并创建，旧版号因而不会触发升级冷备条件。对全新隔离目录内的旧结构副本执行一次初始化，记录实际 SQL，得到与事故库**完全相同**的结构指纹。正式应用启动是具体已有证据的入口。尚无历史 PID 或有签名的当时源码版本，不能证明该启动第一次建表，亦不能判定是手动启动还是测试发起。

**业务写入已证实。** 人工框选流程的 `apply_manual_section_crop → _persist_manual_section → db.connect → UPDATE drawings SET section_image_path=?, metadata_json=?, updated_at=?` 与四条现场记录、相应应用事件一致。该 UPDATE 不创建结构。现场 DB 最后写入时间与最后一条此类事件相符。

**集成测试路径缺口已证实。** `test_e2e_business_loop_isolated_db_import_review_save_search` 业务流程显式用临时库，但在前后检查中直接连接生产绝对路径，并执行 `sqlite_master`、`PRAGMA table_info` 和 `COUNT`。隔离副本单独复现此种 `mode=ro` 打开，观察到 WAL 和 SHM 文件被创建，主库哈希未变。现有源码链没有来自此调用的 CREATE 或业务写操作。治理结构指纹工具另有常规连接兜底，现场亦存在调用该工具的探针，它会污染连接隔离证据，未见其执行 DDL。不能据此归因主库结构变化。

Windows Security 4688 在所查窗口无匹配日志，Sysmon Operational 日志不可用。缺少从具体历史测试到生产 DDL 的证据链，不将时间重叠当作归因。运行前是否注入过独立 DB 环境变量，现有原始命令和 JUnit 无法证明。

[应用启动入口](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/apps/desktop/main.py:44) · [配置与初始化](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/apps/desktop/context.py:40) · [DDL](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/database.py:360) · [业务 UPDATE](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/apps/desktop/views/review_page.py:548) · [集成测试连接](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/tests/integration/test_e2e_business_loop.py:119) · [治理连接兜底](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/governance/policy_loader.py:190) · [复现证据](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_1_incident_20261125_123559_188/reproduction.json) · [进程日志查询](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_1_incident_20261125_123559_188/process_history.json)
