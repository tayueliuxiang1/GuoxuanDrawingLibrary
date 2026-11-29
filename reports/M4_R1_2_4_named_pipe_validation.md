# M4-R1.2.4 本机管道的跨账号权限

本轮只读枚举时没有活跃的已知实验管道名称。当前无端点对象可读取有效 DACL，**当前管道 ACL 为 UNVERIFIED**。上轮原型在进程退出后没有常驻服务。此次没有重启同 SID 管道测试来填补跨账号证据。

| 项目 | 本轮状态 |
| --- | --- |
| 独立服务身份签发受信端点 | BLOCKED_SERVICE_IDENTITY |
| 授权 GUI 用户的真实跨账号连接与业务操作 | BLOCKED |
| 未授权普通用户、Agent、pytest 的跨账号拒绝 | BLOCKED |
| 普通客户端能否冒用服务身份或抢占端点 | UNVERIFIED；需验证真实服务 token、端点 ACL 和客户端对服务端身份的验证 |
| 跨账号伪造用户名、角色、SID | UNVERIFIED。上轮用户名和角色额外字段请求被拒，未证明所有身份仿冒场景 |
| 任意 SQL、数据库路径、ATTACH | 上轮合成原型白名单可拒绝。不同账号客户端下的验证未运行 |
| 测试账户不可调用写入方法 | 本轮 BLOCKED；上轮同 SID 只读映射拒绝草稿写入，不能当作跨账号证明 |

下一轮分别采集服务、获批 GUI、未授权用户、Agent 和 pytest 真实 token。实际测试 pipe 的访问权、服务身份对客户端的可信验证、只读与写操作粒度、拒绝远端和错误工作区。避免用可由客户端变更的用户名、PID 字段或角色字符串代替 token。保留内核返回与服务拒绝原因。

[当前端点枚举](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_4_identity_evidence/access_probe.json) · [上轮协议和授权设计](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/M4_R1_2_3_named_pipe_security.md)
