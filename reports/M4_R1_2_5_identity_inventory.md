# M4-R1.2.5 Windows 身份盘点

**桌面与可读的 Codex 组件、命令宿主和 Python 探针使用同一账户 SID、同一登录会话。各被采样进程的 Token ID 不同。独立 Agent、pytest 和 Excel Worker 的实际身份仍待核验。**

使用项目解释器以 `-B` 从标准输入运行探针。先用 `GetShellWindow` 定位桌面 shell，再通过 `OpenProcessToken(TOKEN_QUERY)` 读取主令牌的 SID、会话和 `TokenStatistics`。进程名和命令行只用于定位，未归档命令行。以下 ID 是本次采样值。

| 对象 | PID | Windows 账户 SID | 会话 / AuthenticationId / TokenId | 结果 |
| --- | ---: | --- | --- | --- |
| 交互桌面 Explorer | 11568 | `S-1-5-21-1706351619-752023218-966499798-500` | 1 / 81906506 / 82070168 | 主令牌实测 |
| Codex 主工作链 | 7284 | 同上 | 1 / 81906506 / 2674851154 | 主令牌实测 |
| Codex 代码执行宿主 | 26828 | 同上 | 1 / 81906506 / 2700942967 | 主令牌实测 |
| Codex 当前 PowerShell 工具宿主 | 30192 | 同上 | 1 / 81906506 / 2736278336 | 主令牌实测 |
| 本轮工具启动的 Python 探针子进程 | 33404 | 同上 | 1 / 81906506 / 2736284196 | 主令牌实测。只证明这次工具派生的普通子进程 |
| Codex 自有 Session 0 基础设施 | 31784 | 未读取 | Session 0，访问错误 5 | UNVERIFIED。无证据将其归为国轩 Agent 或数据库服务 |
| 独立国轩 Agent 子进程 | — | 未读取 | — | UNVERIFIED。可见快照中未识别到可核验实例 |
| pytest | — | 未读取 | — | UNVERIFIED。可见快照中无匹配进程，未启动 pytest |
| Excel Worker | — | 未读取 | — | UNVERIFIED。可见快照中无 Worker。R1.2.4 产物证实历史测试在 Session 1，未记录 Worker 令牌 SID |
| 国轩数据库服务 | — | 未分配 | — | BLOCKED。没有已确认注册的原型服务 |

同一账户 SID 与 AuthenticationId 表示同一登录身份。Token ID 的差异不能证明存在跨账户隔离，也不能据此认定各进程的组与权限完全相同。项目原型 Excel 工作器由 `subprocess.run` 普通启动，上轮调用未指定备用凭据。该调用链只能说明预期继承方式。

## 当前命令令牌

- Windows 11 专业版，10.0.26200。系统本地管理员组成员枚举包含当前账户。当前命令令牌为 Medium Integrity `S-1-16-8192`，Administrators `S-1-5-32-544` 和 Local account and member of Administrators `S-1-5-114` 都是 deny-only。
- 启用的常规组 SID 包括 `S-1-1-0`、`S-1-5-32-545`、`S-1-5-4`、`S-1-2-1`、`S-1-5-11`、`S-1-5-15`、`S-1-5-113`、`S-1-2-0`、`S-1-5-64-36`。另有一个关联登录身份组，报告省略其账户映射。
- `SeChangeNotifyPrivilege` 启用。令牌所列的 `SeShutdownPrivilege`、`SeUndockPrivilege`、`SeIncreaseWorkingSetPrivilege`、`SeTimeZonePrivilege` 均停用。当前枚举未列出 `SeDebugPrivilege`、`SeBackupPrivilege`、`SeRestorePrivilege`、`SeTakeOwnershipPrivilege`、`SeImpersonatePrivilege`。
- 目录遍历检查可被 `SeChangeNotifyPrivilege` 跳过。验证必须对已知完整路径直接测试文件权限，同时单独检查目录枚举。

[上轮 Excel 结果](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/runs/excel_jc7oizok/result.json) · [Worker 普通启动调用](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/run_excel_cases.py:36) · [Python 子进程启动入口](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/run_lab.py:27)
