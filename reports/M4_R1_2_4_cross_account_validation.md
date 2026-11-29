# M4-R1.2.4 跨账号实测矩阵

独立服务身份未注册，当前环境未取得可用于本轮的不同 Windows 令牌。**下列项目均未达到通过条件。** 未用同 SID 案例替代跨账号。

| 编号 | 验收项 | 结论 |
| --- | --- | --- |
| 1 | 独立服务身份正常访问合成库 | BLOCKED_SERVICE_IDENTITY |
| 2 | 普通账号直接读 DB 被拒 | BLOCKED，当前工具 SID 的读实际成功 |
| 3 | 普通账号读 WAL/SHM 被拒 | UNVERIFIED |
| 4 | 独立 Agent 直接读 DB 被拒 | BLOCKED。可见工具宿主与当前命令同 SID，该令牌对现有合成库可读 |
| 5 | 独立 pytest 直接读 DB 被拒 | BLOCKED。本轮没有 pytest 进程 |
| 6 | 独立 Agent 连接正式样式原型 pipe 被拒 | BLOCKED |
| 7 | 独立 pytest 连接正式样式原型 pipe 被拒 | BLOCKED |
| 8 | 不同未授权 SID 被内核拒绝 | UNVERIFIED。上轮仅有单令牌相对一份不包含它的 DACL 的反例 |
| 9 | 服务身份无法改项目治理文件 | BLOCKED。应在隔离工位用同 ACL 的治理替身文件验证 |
| 10 | SCM 服务重启后 ACL 持续有效 | BLOCKED。普通进程重连证据不适用于此项 |
| 11 | 独立服务异常退出后恢复 | UNVERIFIED。另有合成事务中断证据，SCM 生命周期未验证 |
| 12 | 跨账号访问及重启前后 DB 数据和结构一致 | UNVERIFIED。跨账号及 SCM 部分未运行 |

最小权限还需验证服务令牌没有管理员权限，也不能任意访问其他用户文件、源码或无关系统目录。验证必须使用隔离替身文件和真实 token，不以当前账号探针或静态 ACL 计算代替。普通进程在默认业务管道上的正例和工作簿事务证据均单独列出。

[本轮 Windows 令牌与进程](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_4_identity_evidence/environment.json) · [权限拒绝和实际读反例](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_4_identity_evidence/access_probe.json)
