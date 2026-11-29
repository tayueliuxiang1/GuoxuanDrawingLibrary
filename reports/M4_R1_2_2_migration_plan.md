# M4-R1.2.2 实施与 Schema 生命周期

## 分批实施及回滚

| 批次 | 准备修改或新增的区域 | 业务验收及回滚 |
| --- | --- | --- |
| 0 隔离原型 | 在独立验证根建立合成库、服务/GUI/测试身份、受限 pipe 和句柄验证。预计新增服务安装和测试样例，业务代码无需进入原型 | 先验证目标 Windows 确实能拒绝普通和测试账号的 DB/旁车/pipe，并验证双向认证。仅回收隔离环境 |
| 1 业务端口 | `core/query_repository.py`、`apps/desktop/context.py`、`views/query_page.py`、`views/review_page.py`、`views/import_page.py`。新增业务协议和 Local/Remote adapters | 查图分页、草稿及截面回填做同契约对比。隔离环境内切回本地适配器即回退 |
| 2 服务写入 | `core/database.py`、`core/admission.py`、`core/ledger_editor.py`、版本替换与清理服务、`core/agent/ledger.py`、`core/agent/orchestrator.py`、`core/library_backup.py`、`modules/ledger_admission.py`、HTML 同步与诊断工具 | 重点回归材质及尺寸证据、图组、Excel/图片、版本恢复、崩溃补偿、备份包和上线后同步。产物与权限分离前不切生产。隔离写入出错时保留工作副本及 journal |
| 3 授权切换 | `apps/desktop/main.py`、首次启动界面、配置与安装配套、生产迁移/备份流程 | 先停旧写入口并验证一致备份，在另一个受控目录接管，启动权限负向验证。切换前可恢复原安装和配置。切换后有新写入时不能直接换回旧库，须处理回写差异或获批恢复，以免丢失业务 |

不以重写现有模块作为服务化前提。复用入库、作废、恢复、审校规则和 SQLite 查询逻辑。GUI 后台 worker 留给传输、文件预览及运算，事务边界由服务拥有。Agent 的正式业务凭据、OCR/CAD 文件访问、Excel 工作器、HTML 发布状态、诊断与备份需逐项改造。当前成熟主流程受影响最深的是总账高保真写回和空工位启动。

## 首次启动四态

向导先于 AppContext，检查 Windows 环境、服务与权限、明确显示本地库和共享图纸/总账/HTML 路径。配置激活是最后一步。

- **全新**。授权创建独立本地库。服务在同卷隔离候选目录独占初始化批准的完整 Schema，验证完整性和指纹后无覆盖发布。配置及必要目录验证成功后进首页。目标 DB 或同名旁车出现则停止。
- **已有兼容库**。只读核查版本、关键表、索引、权限和未决事务。不补表、不迁移。需要零旁车变化时先检查已保全的一致副本。确认后切配置和工作台。
- **已识别旧库**。展示来源/目标版本、DDL、备份、权限与影响。用户明确授权后，由服务专用维护入口迁移，向导建库分支始终不触碰该目标。
- **损坏或未知**。停止正常入口，保全 DB/WAL/SHM 及事务，生成脱敏诊断，提示校验备份及独立恢复。任何自动重建都不可进入该分支。

## Schema 与切换规程

当前声明 V1。设计候选 V2 区分 V1 缺决策表、V1 已有同构决策表和未知状态，也要纳入 Agent 四张表的存在和契约。先重做全调用链无启动 DDL 检查，避免只收口主库初始化。获得数据库维护授权后，停旧写、锁定版本和计划、复制可校验 SQLite 一致备份并保全相关 Excel/图纸/journal。DDL 与版本号及事务内记录一起提交，在外部受控日志另记操作者 SID、计划、时间、前后指纹、备份指纹、SQL 版本与退出状态。重跑迁移须识别已提交状态。已同构的对象明确登记，缺表按获批 SQL 补建，未知指纹停止。禁止删除现有决策对象。失败时先按持久化标记区分回滚或人工核验，避免错误恢复覆盖新写入。恢复演练使用隔离环境，切换需再次批准。 [现有启动](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/apps/desktop/context.py:100) · [Agent 启动 DDL](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/agent/ledger.py:164) · [SQLite 快照文档](https://www.sqlite.org/backup.html)
