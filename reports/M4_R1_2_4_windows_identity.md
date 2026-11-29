# M4-R1.2.4 Windows 身份与权限调查

**BLOCKED_SERVICE_IDENTITY。** 本轮请求 SCM 连接权限成功。请求包含 `SC_MANAGER_CREATE_SERVICE` 的句柄时系统返回 Win32 错误 5。收到拒绝后停止一切需要提权的操作。没有调用服务注册、修改账号或设置 Service SID 的接口。

| 调查项 | 只读结果 |
| --- | --- |
| Windows | Windows 11 专业版，版本 10.0.26200，内部版本 26200 |
| 当前 SID | `S-1-5-21-1706351619-752023218-966499798-500` |
| 当前令牌 | Session 1，交互环境。WindowsPrincipal 检查没有有效管理员角色。组 SID、属性和令牌权限分别归档。账号 SID 的 RID 与当前进程是否提升应分开判断 |
| Service SID / 服务运行账户 | 无本轮服务 SID 或账户。已知原型服务名称未发现注册实例，管道命名空间未发现活跃原型端点 |
| 身份分离 | 可查询的 Codex 桌面及 Codex 代码执行宿主的 owner SID 与当前命令令牌 SID 相同。一个 Session 0 的 Codex 自有基础设施进程查询返回 2，未确认其 owner，且未作为原型服务使用 |
| pytest 当前实际身份 | 可见匹配进程中无运行中的 pytest。本轮未启动 pytest 或独立 Agent 账户。不能给它们赋予未经验证的 SID |
| 隔离目录 DACL 权限 | 当前令牌对上轮合成运行目录取得 `WRITE_DAC` 句柄，随后关闭。未修改 DACL |
| 服务 SID 创建与配置 | 由于 SCM 创建权限拒绝且没有获授权的现成隔离服务，未发起 SID 配置调用，状态 BLOCKED |

检测程序仅查询 SCM 和隔离目录。未关闭安全机制，未改变 UAC、系统账户、进程令牌或 Windows 服务。

[环境、组 SID、进程和 ACL 清单](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_4_identity_evidence/environment.json) · [实际 SCM 与文件权限探针](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_4_identity_evidence/access_probe.json) · [组属性](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_4_identity_evidence/token_groups.csv) · [令牌权限](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_4_identity_evidence/token_privileges.csv)
