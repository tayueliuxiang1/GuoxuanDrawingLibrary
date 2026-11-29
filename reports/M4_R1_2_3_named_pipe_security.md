# M4-R1.2.3 Named Pipe 与 SID 验证

使用真实本机 Windows Named Pipe，字节流长度前缀 8192 字节上限，拒绝远端模式，首实例创建受控。服务调用 Windows 客户端模拟和线程 token API，取得真实 SID 和组 SID，恢复服务身份后执行对应动作。普通进程测试实际读到了本会话 SID 和 11 个已启用组。查询/审核/备份管理权限按真实 token 映射。客户端在实验中核对管道服务 PID 与信任父子进程握手，不能移用为生产双向认证方案。

| 项目 | 状态 |
| --- | --- |
| 同一真实 Windows SID 授权连接、查询、草稿读取和保存 | PASS |
| 未列入管道显式 DACL 的真实 SID | PASS。内核返回访问拒绝。并未验证分账号正式服务拓扑 |
| 伪造用户名、伪造角色 | PASS。协议拒绝额外字段 |
| 任意 SQL、ATTACH、外部数据库路径 | PASS。协议拒绝，不执行任意 SQL |
| 超长帧、部分帧断开 | PASS。拒绝超长，故意中断的客户端没有开启写操作，后续正常请求成功 |
| 重复写入、只读角色写入 | PASS。重复请求只写一份收据。重启为只读角色后写操作被拒绝 |
| 受控备份与重启后读取原草稿 | PASS |
| 正式 SCM 服务身份、不同 SID 的 Agent/pytest 拒绝、生产级服务端认证 | BLOCKED 或 UNVERIFIED |
| 事务执行中失联和恶意慢客户端限时 | UNVERIFIED。当前单实例串行演示，无生产超时和防拥塞承诺 |

原型只暴露固定查询、草稿、状态及备份方法。没有开放 ConfirmReview、正式入库、通用 SQL、路径、DDL 或任意 PRAGMA。Authorizer 为进一步保护，生产边界仍需文件 ACL 及身份分离。

[协议源码](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/protocol.py) · [管道结果](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/runs/pipe_1keferp0/result.json) · [真实 DACL 反例](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/platform_result.json)
