# M4-R1.2.1 SQLite 连接审计

**HOLD。** 现有防护能阻止 Python 直接打开生产路径，不能在 SQLite 连接上的 authorizer 被清除后阻止 SQL `ATTACH`。隔离探针确认后已停止专项测试和源码修改。首次建表进程仍为 `ORIGINAL_SCHEMA_CREATION_PROCESS_UNRESOLVED`。

## 清单口径

上轮受版本化源码清单有 **58 个文件、195 个关联调用点**，包含连接、管理器构造和初始化入口，不能把 195 当作不同物理连接点。根据源码中的调用类型重新核对，清单中有 10 处直接 `sqlite3.connect(...)` 表达式，含测试断言和内存库。测试函数内的动态别名及子进程字符串另外列入下表口径。历史实验目录存在曾经直连正式库的诊断脚本，不属于已验证的运行入口，本轮未执行。停止条件触发后，完整仓库的逐入口动态追踪未完成。

| 调用文件和函数 | 连接入口 | 实际路径及访问模式 | 防护状态 |
| --- | --- | --- | --- |
| `apps/desktop/main.py:create_application` → `apps/desktop/context.py:AppContext.__init__` | `DatabaseManager.initialize` 及共享管理器 | 配置中的当前库。测试显式传临时库。正式入口检查结构用只读，其后正常业务可写 | pytest 中普通直接打开有连接钩子。产品正常运行的授权业务读写不使用测试钩子 |
| 审核、导入、入库、库内恢复 | 共享 `DatabaseManager.connect` → `core.sqlite_access.open_database` | 上下文绑定库。正常事务读写 | 测试中直接打开受钩子管控，不能把它视为所有 SQLite SQL 的安全边界 |
| `core/database.py:initialize, check_production_schema, _cold_backup` | 管理器、只读连接、内存连接 | 已识别的正式库只读检查，DDL 对照在内存。隔离库允许初始化。冷备源只读、目标是副本 | 正式默认路径的启动行为受 R1.2 检查约束。本轮未对实际桌面运行链执行验证 |
| `core/library_backup.py:LibraryBackupService` | `open_database` 或当前管理器 | 当前库取快照，独立备份目标写入，校验包只读，恢复目标为新目录 | pytest 中直接连接受控，本轮未执行恢复 |
| `tools/diagnostics/bundle_exporter.py:get_db_health_snapshot`、`tools/eval_rule_engine_readonly.py:get_readonly_connection` | `open_database` | 传入库或工具默认库，只读 URI | pytest 中受控，独立启动工具时没有 pytest 边界，不能作为冻结期间的生产核验入口 |
| `governance/policy_loader.py:sqlite_schema_fingerprint` | 直接 `sqlite3.connect` | 参数指定的库，只读优先，出错可回退常规连接 | 未统一到应用入口。正常受控 Python 测试中的直接打开受钩子覆盖，本轮未运行涉及生产库的治理命令 |
| `tools/env_check.py:check_sqlite_capability`、测试夹具及清理 | 直接临时连接、内存连接、管理器及故障注入别名 | 临时文件或内存，合成读写 | 正常测试入口有边界，故障注入需保留原业务断言 |
| Python 子进程 | `tests/_sqlite_bootstrap/sitecustomize.py` | 继承当前测试临时根 | 普通启动可继承。忽略 `sitecustomize` 的启动方式及其他进程未形成系统级隔离 |

在运行目录的 Python 源码搜索中未见项目采用 APSW、SQLAlchemy、aiosqlite 或 Qt SQLite 连接封装。这个结果不证明依赖树或外部进程不存在其他 SQLite 打开方式。全项目统一防护不能判定完成。

[上轮逐行清单](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_evidence/connection_inventory.json) · [防护源码](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/sqlite_access.py) · [治理直连](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/governance/policy_loader.py:190) · [本轮动态证据](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/r121_q8ked8vs/bypass.json)
