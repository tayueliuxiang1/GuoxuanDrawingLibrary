# M4-R1.2 数据库连接防护

## 入口

应用正常读写继续走 `DatabaseManager.connect()`，底层复用 `core.sqlite_access.open_database()`。备份、快照校验、诊断包和规则抽样工具也通过同一文件连接函数选取读写模式。SQLite 版本、日常事务行为及业务入库规则保持原有语义。

pytest 在收集测试前创建本次专用临时根并安装连接防护。测试桌面启动必须显式传入数据库路径，或提供受控的 `GDL_DB_PATH`。治理、诊断、夹具和留用的直接连接也经过解释器级校验。普通 Python 子进程通过会话环境与 `sitecustomize` 安装相同防护，启动安装失败时终止。

## 拦截

- SQLite 文件打开前检查真实路径。拒绝根外路径、生产路径及指向同一文件身份的别名，覆盖大小写、相对路径、`..`、URI、符号链接、Windows 目录联接和硬链接。同时校验 `-wal`、`-shm`、`-journal`。只读 URI 与读写连接同样受限。
- 拒绝不经过防护入口的原生 Python SQLite 调用。连接的 SQLite authorizer 拒绝 `ATTACH`。内存库允许在防护下使用。
- 显式 `--basetemp` 必须是沙箱或系统临时目录下的新目录，拒绝复用旧目录或指定生产目录。临时库及旁车随同一会话根隔离，由 pytest 临时目录保留与清理机制管理。
- 入口和收尾只用文件哈希检查生产 DB/WAL/SHM。文件新增、消失或字节变化都会让测试会话失败。E2E 原生产库 SQLite 探针改为三件文件的前后哈希核查。

防护作用于本项目已审查的 Python 测试入口。刻意绕过 conftest、禁用 Python 的 `site` 启动、使用外部 SQLite 程序或本机库绕过 Python 时，不能依赖此防护作为操作系统级隔离。后续回归须使用带防护的入口，并在无法获得该边界时阻止运行。正式库未作为测试输入被打开。

[防护实现](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/core/sqlite_access.py) · [pytest 入口](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/tests/conftest.py) · [Python 子进程入口](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/tests/_sqlite_bootstrap/sitecustomize.py)
