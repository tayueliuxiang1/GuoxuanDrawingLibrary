# M4-R1.2.2 威胁模型

| 对象 | 保护目标与方案 |
| --- | --- |
| A 业务误操作 | 正式写操作仅走角色授权、用户确认、预检、版本与哈希门禁，并有明确回执 |
| B pytest 及子进程 | 非管理员专用测试账号或独立 VM，只有合成库、测试 pipe、临时根。在系统访问边界拒绝生产文件和 pipe |
| C Agent | 开发 Agent 与测试使用隔离身份。业务识别进程仅能领取任务、处理已分配源文件与提交证据。审批和正式库文件不对其开放 |
| D GUI、插件与内部越权 | 客户端无正式库文件权限。服务二进制、配置和加载目录禁止普通用户写入。同一用户 token 启动的任意程序可具有相同 IPC 权限，不能凭进程名或用户名分辨 Agent |
| E 错误 URI、ATTACH 和路径 | IPC 明确操作白名单及严格参数。服务端固定数据库路径，拒绝任意 SQL、ATTACH 和扩展。ACL 为最终文件边界，authorizer 为辅助 |
| F 操作员直接读库 | 实际以普通 token 验证 DB/WAL/SHM、journal、备份和旧副本。客户端仅见守卫允许的业务投影 |
| G 进程异常退出 | 短事务、持久化操作状态、文件与工作簿 journal 补偿、断线重试去重、异常停止后受控恢复 |
| H 恶意管理员 | 完整本机管理员可接管 ACL、替换服务、读取或冒用身份。不能承诺系统可抵御此主体 |

普通操作员只获授权业务 pipe 和业务输出。独立服务身份仅获本机库、旁车及其受控工件权限，无管理员或交互登录用途。测试账号无生产文件或生产 pipe 权限。SYSTEM 与提升后的管理员属于系统维护信任边界，日常服务不得以 SYSTEM 降低分离强度。需要禁止业务 Agent 使用操作员权限时，必须分配受限身份，不能继承桌面 token 或 pipe 句柄。 [服务 SID](https://learn.microsoft.com/en-us/windows/win32/api/winsvc/ns-winsvc-service_sid_info) · [Named Pipe 权限](https://learn.microsoft.com/en-us/windows/win32/ipc/named-pipe-security-and-access-rights)
