# M4-R1.2.3 数据库服务隔离原型

**结论 HOLD。** 已验证普通进程版本的 SQLite 服务、真实本机 Named Pipe、交互式 Excel 工作器及合成事务恢复。独立 SCM 服务身份、生产等价的跨账号数据库 ACL 与服务端集成尚未通过。

```mermaid
flowchart LR
    C[普通测试客户端] --> P[本机 Named Pipe]
    P --> S[独立进程 SQLite 服务]
    S --> D[合成原型库和独立测试库]
    L[隔离驱动] -->|匿名管道| W[交互会话 Excel 工作者]
    W --> X[隔离 XLS 工件]
    X --> R[独立事务恢复探针]
    R --> J[合成 DB、XLS、图纸与 journal]
```

实际数据库服务进程通过项目 Python 以本会话身份运行。它没有注册为 SCM 服务，未获得专用服务 SID，未使用 LocalSystem。测试的正向管道客户端与服务是同一 Windows SID。SCM 创建权限检查返回拒绝，详见 ACL 报告。

- 固定每个实验目录里的 `prototype_library.db`、`prototype_test.db`。支持业务查询、按 SID 的草稿、写入去重、内部备份。普通启动走只读检查和完整性探针。合成测试撤掉一张表后验证拒绝且不补表。
- 建库使用明确的隔离命令、独占目标和 V1 schema。另用独立副本验证 V1→V2 的事务迁移，包括新索引、迁移日志、版本号、完整性及外键。故障注入后版本和哈希回到原值，V1 服务拒绝超前 V2 库。本次迁移只针对合成库。
- Excel 工作器与事务协调单独运行，采用已有适配器和合成文件。未将真实业务入库/审核确认暴露到管道。尚未接通 SCM 服务到异身份 Excel 工作者的安全任务传输。
- 生产数据库未打开或作为原型输入。未修改业务源码、治理文件、生产 ACL 或正式服务。本轮不启动 M4-R1.3。

[原型入口](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/run_lab.py) · [SQLite 服务](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/service.py) · [原型迁移证据](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/runs/schema_cr3tcebr/result.json) · [平台权限证据](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/platform_result.json)
