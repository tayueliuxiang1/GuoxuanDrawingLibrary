# M4-R1.2 SQLite 连接审计

静态清单见 connection_inventory.json，包含 58 个 Python 文件、195 处数据库入口及相关调用。动态路径按实际参数和配置分支记录，不能凭字符串扫描确认历史进程使用过的路径。项目目录下历史事故脚本、第三方依赖及隔离运行产物未作为生产入口扫描。

| 调用模块 | 连接入口 | 路径 | 模式 |
| --- | --- | --- | --- |
| GUI、审核、导入、入库、查询及自动恢复 | `AppContext → DatabaseManager.connect → open_database`，各服务共用上下文中的管理器 | 正常运行用配置中的数据库路径，测试显式传入独立库 | 普通短连接，外键开启，按现有事务提交或回滚 |
| 正式启动的结构校验 | `DatabaseManager.initialize → check_production_schema → open_database` | 配置正式库、仓库正式库及其别名 | `mode=ro`。DDL 对照只在 `:memory:` |
| 初始化和迁移逻辑 | `DatabaseManager.initialize/connect` | 测试、验证工具或明确选取的非正式工作库 | 初始化 DDL。需冷备时源只读、目标为工作区快照 |
| 备份、校验、独立恢复 | `LibraryBackupService → DatabaseManager/open_database` | 当前管理器、备份包新 `database.db`、校验包内 DB、新恢复目录 | 生成备份时源经现有事务入口，目标写；校验只读；恢复只写独立新目标 |
| 诊断包、离线规则评估 | `open_database(..., readonly=True)` | 诊断传入库；规则评估默认扫描仓库正式库 | `mode=ro`，测试进程对生产路径一律拒绝，本轮未运行真实数据评估 |
| 环境自检 | `sqlite3.connect` | `TemporaryDirectory/wal_test.db`，测试时临时目录位于本次隔离根 | 合成 WAL 读写能力验证，未用真实库 |
| 治理结构指纹 | 独立 `policy_loader.sqlite_schema_fingerprint` | 治理脚本参数指定的库 | 现存只读优先、常规连接兜底。测试中的两条分支均被同一防护管控。本轮未运行会打开正式库的治理预检，未改治理源码或策略 |
| 单元、GUI、集成、夹具和清理 | 测试约定的管理器、受保护的直接连接、子进程启动钩子 | `tmp_path` 下明确的 SQLite 路径或内存库，E2E 仅哈希生产文件 | 合成读写或隔离副本，只读同样受保护 |

原 E2E 直连生产库的 SQL 探针已移除。16 处 GUI/集成测试桌面调用已补独立 DB 路径。stage1 的直接建库夹具与相应界面使用同一临时文件，业务断言保持原语义。现有源码中未见测试启动 SQLite 命令行或采用会禁用 `sitecustomize` 的 Python 启动选项。审计 hook 与 authorizer 的覆盖边界见防护报告。

[逐文件清单](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_evidence/connection_inventory.json) · [E2E 文件核验](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/tests/integration/test_e2e_business_loop.py:116)
