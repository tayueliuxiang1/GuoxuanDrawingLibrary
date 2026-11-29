# M4-R1.2.5 权限先决条件

**BLOCKED_WINDOWS_SERVICE_PROVISIONING。** 对 SCM 仅查询句柄。请求 `SC_MANAGER_CONNECT` 成功，请求包含 `SC_MANAGER_CREATE_SERVICE` 的句柄返回 Win32 错误 5。两个请求均没有调用服务注册或变更 API。

| 条件 | 现场结论 |
| --- | --- |
| 当前令牌 | 账户属于 Administrators，但当前中等完整性令牌的管理员组为 deny-only。没有建立服务所需的有效 SCM 权限 |
| 现成账号 | 可枚举的本地账户只有当前账户启用，另外 3 个内置账户停用。系统报告未加入域。没有经授权、可用于本实验的独立账户或登录方式 |
| Service SID | 还没有该实验服务注册记录或实际服务令牌。创建服务后按批准配置服务 SID，随后在服务实际启动时分别核对服务账户 TokenUser、服务 SID 和限制 SID |
| 隔离 Windows 环境 | 可见虚拟化运行层，`vmcompute` 运行。未发现可用的 `vmms` 服务、`Get-VM` 或 Windows Sandbox 命令，也没有确认任何已获授权且能安装服务的来宾环境 |
| 下一轮选址 | 建议独立 Windows 虚拟机，其次为专用测试机。真实 Windows ACL 验证不强制使用虚拟机。当前生产工位受本轮边界约束，现有条件无法提供获批的服务与跨账户环境 |

## 下一轮需要明确批准的范围

1. 指定一台独立 Windows 测试机或虚拟机，由具备权限的维护人员在该环境登记实验服务、配置 Service SID 和服务控制权限、准备独立标准账号。优先评估专用虚拟服务账户。若采用专用本地服务账户，需核对服务登录授权和凭据保管。Agent、pytest 和 GUI 各用真实标准账户运行。
2. 允许维护人员仅在新建实验目录及其专用父目录配置 ACL。服务以受保护的独立程序目录中的实验包启动。只带合成样本、所需程序与依赖。实验来宾不挂载生产目录、生产共享或生产凭据。
3. 允许受控服务生命周期及新合成文件的写、删、改 ACL 哨兵实验，允许真实标准账户登录开展文件和管道验收。如同步验证 Excel，来宾还需具备单独的 Excel 许可、交互式桌面和工作帐号。登记服务名、账户 SID、实验根和回滚点后才开始。

维护人员权限只用于实验基础设施。用户批准和 Windows 实际授权分别留证。服务注册、SCM 管理、账户管理、ACL 配置、安装办公室组件均未在本轮执行。

[SCM 权限](https://learn.microsoft.com/en-us/windows/win32/services/service-security-and-access-rights) · [服务虚拟账号配置](https://learn.microsoft.com/en-us/windows/win32/api/winsvc/nf-winsvc-changeserviceconfigw) · [Service SID 模式](https://learn.microsoft.com/en-us/windows/desktop/api/winsvc/ns-winsvc-service_sid_info)
