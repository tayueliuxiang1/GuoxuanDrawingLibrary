# M4-R1.2.5 环境就绪与安全验证清单

**HOLD。当前合成数据库不具备真实跨账户隔离，服务部署条件为 BLOCKED_WINDOWS_SERVICE_PROVISIONING。**

本轮只复读旧实验 ACL、重查令牌与 SCM、审阅现有原型。当前实验运行目录、DB 和备份的所有者仍为末尾 `-500` 的桌面账户，目录阻断继承但显式给 OWNER RIGHTS `S-1-3-4` 完全控制，DB 和备份继承该项。父 `runs` 目录另外向该账户授予完全控制。Codex 使用同一账户，因此旧实验中即使管理员组只用于拒绝，仍能借所有者权限读取 SQLite 文件头、取得 DB 写权限句柄和目录 `WRITE_DAC` 句柄，且父目录允许取得 `FILE_DELETE_CHILD` 句柄。以上读写句柄的实测来自 R1.2.4。本轮复读确认相关 ACL 与其一致。没有实际写、删或改 ACL。

## 新合成数据验收设计

在批准后的独立 Windows 环境建立私有实验根、单独部署目录、账户私有工作根及合成交接目录。使用新建 SQLite 与已知测试记录，以活动 WAL 模式产生真实旁车，并创建备份、日志和临时文件。每个身份分别记录实际令牌 SID、对象及父目录所有者、DACL、期望、操作、Win32 结果、文件身份及可用的前后哈希。SQLite 内部保留一条金丝雀记录，复核完整性、结构和事务结果。

| 步骤 | 记录与判定 |
| --- | --- |
| 列目录 | 分别检查父目录、数据根、备份、日志、临时目录。已知完整路径的直接打开单独验证 |
| 读取句柄 | 对 DB、WAL、SHM、备份、日志和临时文件分别申请最小 `FILE_READ_DATA`，记录句柄结果 |
| 读取文件头 | 在独立读操作中尝试读取已知头或哨兵内容，记录字节数与匹配结果。分享冲突或文件缺失不能算权限拒绝 |
| 写权限句柄 | 分别请求 `FILE_WRITE_DATA` 和适用的追加权。遇到越权成功立即记 FAIL 并关闭句柄。句柄成功与字节修改分别记录 |
| 实际写入 | 获批后在预置的可丢弃同 ACL 哨兵上尝试并核对字节与哈希。服务的正向验证走合成 SQLite 事务，覆盖真实 DB/WAL/SHM 生命周期。对照测试不写活库旁车 |
| 删除和改名 | 区分对象 `DELETE`、父目录 `FILE_DELETE_CHILD` 及哨兵实际操作。使用可丢弃同 ACL 哨兵试删及改名，覆盖父目录改名或替换风险 |
| ACL 修改 | 区分申请 `WRITE_DAC`、所有者身份与哨兵实际 DACL 更改。逐个对照记录，不改验证中主库的 ACL |
| 恢复及反复运行 | 记录正常启停、异常退出和重启后 WAL、SHM、锁及 ACL。服务可恢复并保持结构与业务数据一致，非授权账户仍须被拒 |

一项未授权访问权句柄成功即判对应断言 FAIL。只用静态 ACE、Python Authorizer、同 SID 运行、无文件、无活动服务、SQLite 锁冲突或未采集真实令牌都不能取得 PASS。发现真库路径、挂载或凭据时停测并保留已采集证据。

## 待验证和回滚

- 服务身份、真实的 A/B/C/D/E 令牌、未经授权的对照账号、私有文件全链 ACL、实际跨账户访问及 IPC 均 BLOCKED。异身份 Excel 权限交接 UNVERIFIED。无当前端点，实际端点 DACL UNVERIFIED。此前同 SID 和交互 Excel 结果只列为历史验证。
- 下一轮先做环境快照和权限记录，再执行获批实验。结束后保存脱敏证据，由维护人停止并移除实验服务和实验账户，恢复专用实验目录权限或回滚独立机器快照。不要将试验策略带回生产工位。
- 本轮边界内交付四个报告。没有启动国轩服务、pytest、Excel Worker 或 M4-R1.3，没有注册服务、创建实验账户、改 ACL、改业务源码或读写生产 DB/WAL/SHM。未执行可能遍历生产资产的治理检查。本轮核对前后 SHA-256，`governance/policy.yaml` 为 `6C5FA1B0E97410187F7D89F2AEC2B45E32B2A5B8814CA92FB390CF902BE10073`，`governance/baseline_state.json` 为 `D64D63EACEF539242EB17BA068AA80FC6B862774DEC585AAAB72266D86BF6B87`。

[上轮实测句柄和文件头](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_4_identity_evidence/access_probe.json) · [上轮 ACL 原始证据](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_4_identity_evidence/environment.json) · [上轮数据库隔离裁定](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/M4_R1_2_4_database_acl.md)
