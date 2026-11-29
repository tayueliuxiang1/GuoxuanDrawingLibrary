# M4-R1.2.4 安全结论

**HOLD。安全边界未建立。** SCM 创建权限请求返回 Win32 错误 5，独立 Windows 服务 SID 和服务账户不可验证。当前执行工具令牌实际能够读取既有合成主库及取得写权限句柄。有效隔离不能从目录的继承状态、当前未监听的 Pipe 或上轮同 SID 测试推断。

未注册或启动 SCM 服务，未修改 Windows 账号、权限、ACL、UAC、Defender、正式库及任何旁车。未修改正式源码或封版基线。没有启动 M4-R1.3 或生产迁移。本轮记录的合成 Excel 兼容证据独立于跨账号验收。不得因其通过放行数据库服务。

待用户批准后，在有授权管理员的隔离 Windows 工位配置独立低权限服务身份与测试账号。用合成数据先验证真实文件与管道访问，再验证服务停止、崩溃、重启和 WAL/SHM 生命周期。辅助进程持普通操作员 token 时，文件和 pipe 拒绝必须由实际系统访问结果证明。审批前禁止将方案接入正式 GUI 或应用到真实数据库。

回滚方式：本轮只有以只读方式获取的权限证据、合成验证产物和报告。没有 Windows 权限或服务配置变更需回滚。保留证据，待用户批准后仅清理本轮证据目录和本轮新建的合成运行目录。生产资产一律排除。

[环境](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/M4_R1_2_4_windows_identity.md) · [数据库 ACL](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/M4_R1_2_4_database_acl.md) · [跨账号矩阵](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/M4_R1_2_4_cross_account_validation.md) · [管道权限](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/M4_R1_2_4_named_pipe_validation.md) · [Excel 兼容](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/M4_R1_2_4_excel_compatibility.md)
