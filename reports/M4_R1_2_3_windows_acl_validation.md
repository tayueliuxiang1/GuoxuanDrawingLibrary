# M4-R1.2.3 Windows 身份与 ACL

| 验证 | 状态与证据 |
| --- | --- |
| 服务控制管理器注册权限 | **BLOCKED**。对 SCM 请求 `SC_MANAGER_CREATE_SERVICE` 返回 Win32 错误 5。仅查询权限可用。没有创建、修改或启动 SCM 服务 |
| 实际独立服务身份和 Service SID | **BLOCKED**。原型进程与普通客户端同一当前 Windows SID，无已取得的独立低权限服务 token，未用 LocalSystem |
| 本机 Named Pipe DACL 真实拒绝 | **PASS**。测试端点仅授权当前令牌以外的 SID，当前令牌的 `CreateFile` 返回拒绝 5。此例没有用 SYSTEM 运行服务，也没有创建或更改账户 |
| DB、WAL、SHM 与备份跨账号隔离 | **BLOCKED**。没有独立服务、操作员、测试账号可做父目录继承和文件实际访问反例。同一 SID 的进程仍可能直接打开合成库，不能计为隔离成果 |
| Agent 与 pytest 实际账户拒绝 | **UNVERIFIED**。本轮未以独立 Agent/pytest 账号测试库或管道 |
| 最小权限及父目录继承 | **UNVERIFIED**。需核对目录创建删除、DB/WAL/SHM/journal、备份和旧快照的真实权限，再验证写入新建旁车时 ACL 是否继承 |

注册受控原型服务、投放专用账号及调整原型根 ACL 必须在获授权的独立工位，由管理员配置。选专用虚拟账号或独立本地服务身份。不要向 GUI、Agent 或 pytest 暴露服务身份凭据。本轮没有修改文件或目录 ACL，也没有更改生产 Windows 设置。

已读取父目录、实验根、运行目录、合成 DB 以及备份的 ACL。实验父目录存在上层继承项。Python 创建的本次运行目录启用了独立继承边界，三个 ACL 条目由 DB 与备份继承。另在合成 WAL 写连接持有期间确认 WAL 和 SHM 也继承了三个 ACL 条目。这里核对的是 ACL 结构，尚未证明第二个 Windows 身份的有效访问权限或父目录删除边界。 [父目录和备份 ACL](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/acl_inventory.json) · [旁车 ACL](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/runs/acl_sidecars_a48uqc78/result.json)

[实际权限探针](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/platform_probe.py) · [结果](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/platform_result.json)
