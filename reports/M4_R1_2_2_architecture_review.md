# M4-R1.2.2 数据库安全架构评审

**最终决策 B. 有条件推荐，需要补充验证。** 首选技术方案 B，由独立 Windows 服务身份独占本机 SQLite，GUI 使用本机 Named Pipe。当前可申请合成数据、隔离工位的原型验证。生产部署、M4-R1.3 和正式封版保持 HOLD。

## 现有调用链

| 业务入口 | 数据访问与文件路径 | 适配影响 |
| --- | --- | --- |
| 桌面启动 | `create_application → AppContext → DatabaseManager.initialize → check_production_schema`。主加载的正式分支检查 V1 与决策表。AppContext 仍会运行清理恢复、入库恢复、默认馆初始化 | 将向导预检、授权建库/迁移、业务恢复与工作台打开分开 |
| Agent 启动 | `AppContext → LocalFirstDrawingAgent → LocalFirstAgentLedger.__init__ → initialize → executescript`。仍直接执行四张 Agent 表的 `CREATE TABLE IF NOT EXISTS`，不经过前述正式库只读检查分支 | 必须迁移该 DDL 到受控入口。该源码发现不等于已确定历史决策表的首次建表者 |
| 查询与审核 | 有 `core/query_repository.py` 的 SQL 投影，查询页仍直接取连接。审核页直接查询，手动截面经 `_persist_manual_section` 比对版本、旧路径和元数据后写库。OCR/CAD 尺寸运算使用文件、图像和区域 | 抽离直连、SQL 和文件引用。复用视图、尺寸算法、候选确认与版本保护 |
| 导入与识别 | 导入页通过 `ctx.db` 管理运行、暂存及总账索引。编排器与 Agent 账本在同一管理器内记录任务租约、结果与历史 | 工作进程处理输入、裁图和证据。正式任务状态由服务提交，入库审批单独授权 |
| 入库、作废、替换和总账 | 当前负载通过 `AdmissionService.execute/_commit`、版本替换及 `LedgerEditorService.save`，持有库级锁和 Excel 锁。文件和工作簿先受控发布，SQLite 用 `BEGIN IMMEDIATE` 记录状态及回执。库旁 journal 支持中断恢复 | 将业务编排整体移到受信侧，包括文件、Excel 和提交证据。保留已有规则、锁、哈希及补偿顺序 |
| 同步、诊断、备份 | HTML 同步进程读取 DB 旁 journal。诊断或离线评估可打开指定/默认库。治理指纹直接连接并可回落普通连接。备份复制 SQLite 快照与业务文件，恢复写新目录 | HTML 使用服务投影或发布状态。生产诊断用受限接口，开发与治理查已核验副本。备份和恢复由指定角色执行 |
| SQLite/pytest | `DatabaseManager.connect → open_database → sqlite3.connect → DB/WAL/SHM`。短连接启用外键，提交或回滚。pytest 与普通子进程安装钩子及 authorizer。清除 authorizer 后，内部 ATTACH 不经过 Python connect 钩子。未发现应用启用扩展加载调用 | 保留程序内防误触，正式边界落在 Windows 文件权限与 IPC。服务显式关闭扩展加载及任意 ATTACH、DETACH、URI |

静态关联清单为此前 58 个文件、195 处调用，含构造和初始化；本轮追踪上表的关键路径，未做全仓库动态枚举。当前目录与 DB 的 ACL 均观察到继承规则，并未从普通或测试 SID 实测有效权限。 [静态清单](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_evidence/connection_inventory.json) · [Agent 账本 DDL](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/agent/ledger.py:160) · [入库提交](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/admission.py:337) · [裁图写库](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/apps/desktop/views/review_page.py:548) · [绕过证据](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/r121_q8ked8vs/bypass.json)

## 三种方案的源码适配

| 方案 | 做法 | 边界及成本 |
| --- | --- | --- |
| A 桌面直连加固 | 抽出查询和业务接口、关闭启动 DDL、测试账号单独授权、ACL、authorizer 纵深防御 | 改动少、无 IPC 开销，能降低误操作和测试误连。同一用户既能用 GUI 直连，又要禁止该用户或同 token 的进程读库，两项要求冲突。可作为重构过渡 |
| B 本机服务 | 服务端复用 SQLite、Admission、LedgerEditor 和恢复代码，GUI 换适配器，隔离账户独占文件 | 达到单机安全目标的优先方案。增加安装、ACL、IPC、服务升级及恢复成本。Excel COM 和跨文件事务决定切换风险 |
| C 中心化 API | 沿用业务契约，以 TLS API 和服务器存储实现多工位写入 | 增加身份接入、网络、服务器、备份和维护。只读 HTML 经 SMB 分发可以维持现状。禁止 SQLite 在 SMB 上多机并发。 [SQLite WAL](https://sqlite.org/wal.html) |

`DrawingRepository` 负责面向用例的图纸查询与读取，审核、导入和入库用窄业务接口。服务和隔离验证用 `LocalSQLiteRepository`，GUI 用 `RemoteRepository`。传输 DTO、不传 SQLite 连接、游标、路径或 SQL。按屏幕批量返回投影，避免行级往返。性能待实测 P50/P95 首屏、切图、队列深度、入库恢复时长、吞吐和内存。无新实测延迟承诺。事故首次建表进程仍为 `ORIGINAL_SCHEMA_CREATION_PROCESS_UNRESOLVED`。
