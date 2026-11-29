# M4-R1.2.5 独立账户与进程边界设计

**本页为实施方案。各拟用身份的真实 SID 待实验环境创建并在活跃令牌中核验。**

| 身份 | SID / 账号方案 | 目录、数据库与备份 | Named Pipe | 服务、源码与治理 |
| --- | --- | --- | --- | --- |
| A 数据库服务 | 拟用 `NT SERVICE\GuoxuanDbLab` 的服务虚拟账户和服务 SID，验收分别记录 TokenUser、组及限制 SID | 数据根和批准的备份、临时、日志目录内按对象授予读写、创建、重命名及回收 SQLite 旁车所需权限。ACL 所有权受维护控制，避免由 SQLite 可写权限顺带取得 `WRITE_DAC`、`WRITE_OWNER`。检查服务自己创建文件的所有者权限 | 独占服务端实例创建，查验客户端真实令牌，按业务角色授权 | SCM 启停由维护方管理。服务对部署程序只读执行，对项目工作区与治理文件无写权限 |
| B GUI 普通用户 | 独立本地标准账户，真实 SID 待分配 | 用户配置目录自用。无任何私有数据根文件权限 | 只允许规定的业务方法，按 SID 或实验授权组映射，写方法另验权限。不得建服务端实例 | 无服务管理权。只读执行客户端部署件，不可改服务包或治理文件 |
| C Agent 受限用户 | 独立本地标准账户，真实 SID 待分配 | 只读输入与专用可写工作区。无私有数据、旁车、备份或日志访问权 | 不可连正式样式管道。如需实验接口，使用独立测试端点和数据根 | 无 SCM 写权。可在工作副本研发，不能修改运行中的服务包、受保护治理文件。无服务凭据和维护凭据 |
| D pytest 测试用户 | 独立本地标准账户，真实 SID 待分配 | 独立临时目录和独立合成测试库。无私有数据根访问权 | 不可连正式样式管道。允许显式指向仅使用合成数据的测试端点 | 无 SCM 写权。可读测试源与依赖，结果写专用输出目录，不能改服务包和治理文件 |
| E 管理员维护账户 | 独立维护管理员，须记录实际登录和有效管理员令牌 | 拥有受审计的实验所有权、恢复和维护能力 | 维护能力与 GUI 业务权限独立分配 | 在批准时段登记、启动、停止、移除实验服务，管理实验 ACL 和部署件。治理变更仍需单独批准 |
| 未授权对照 / Worker | 未授权对照为另一个标准 SID。Worker 优先独立交互式账号，实际 SID 待核验 | 对照无访问。Worker 只访问分配的交接工作副本 | 对照不可连接。Worker 只接收限定任务与回执，不获 GUI 写角色 | 两者均无 SCM 写权，无服务包和治理写权限 |

普通账户的边界依赖 Windows 令牌和文件 DACL。维护管理员的接管能力属于信任边界。Agent 和 pytest 不能由提权维护会话、GUI 权限令牌或其可复制凭据启动。私有根与服务程序根分离。父目录还需限制 `FILE_DELETE_CHILD`、`DELETE`、重命名和目录替换，防止名称正确但实际对象已被替换。

## Named Pipe 复核与下一轮验证

- 原型当前 DACL 只放行服务进程自己的 SID，启动器也只给自身 SID 分配业务角色。换为真实独立服务 SID 后，授权 GUI 目前一样无法通过。保留现有协议与业务白名单，下一轮只在实验配置中为明确 GUI SID 增加客户端读写权限与角色映射。不要给 GUI `FILE_GENERIC_WRITE` 或 `FILE_CREATE_PIPE_INSTANCE`，也不要给 Agent、pytest、未授权 SID 连接权限。
- 服务按实际客户端令牌判定。GUI 提交请求前还需验证句柄关联服务端是已登记的实验服务及预期令牌 SID。原型的启动器已知 PID 校验可作为一项证据。如何可信绑定 PID、服务实例和身份，须在下一轮验证。保留首实例与拒绝远程连接，评估客户端识别级别的 SQOS，并在真实跨账号下确认能取身份而不能代客户执行业务。
- 下一轮登记每个真实进程 SID、认证会话、管道 DACL 和结果。GUI 验证允许业务成功及越权业务被拒。Agent、pytest、未授权 SID 验证连接失败。另检验伪造用户名或角色、任意 SQL、路径、ATTACH、重启后 ACL 与服务端身份校验。当前没有活动原型端点，跨账号结果仍 BLOCKED。

[原型身份采集](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/protocol.py:62) · [原型管道权限](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/protocol.py:81) · [服务端 PID 校验](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/protocol.py:122) · [当前角色映射](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/service.py:140) · [管道访问权限](https://learn.microsoft.com/en-us/windows/win32/ipc/named-pipe-security-and-access-rights) · [客户端识别级别](https://learn.microsoft.com/en-us/windows/win32/secauthz/impersonation-levels)

## Excel Worker 交接

现有 Worker 继续在交互会话操作获批 XLS 工作副本。服务和 Worker 通过限定交接目录或独立受限端点交换任务 ID、预期输入哈希、工作副本和回执。服务只接受与原任务和输入版本匹配的回执，复核输出内容和哈希，在服务受控目录中固化交付物，经现有事务流程发布。Worker 无数据库及权威工作簿访问权限，服务不运行 Excel COM。权威副本变化、超时、版本不符、回执丢失或部分提交时保留事务证据并进入待核验。上轮交互原型通过，异身份交接 UNVERIFIED。

[Excel 上轮实测](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/M4_R1_2_4_excel_compatibility.md) · [Microsoft Office 无人值守运行说明](https://learn.microsoft.com/en-us/office/client-developer/integration/considerations-unattended-automation-office-microsoft-365-for-unattended-rpa)
