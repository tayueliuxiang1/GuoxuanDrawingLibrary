# M4-R1.2.2 本机数据库服务设计

```mermaid
flowchart LR
    G[桌面 GUI] --> P[本机业务 Pipe]
    P --> S[独立身份服务]
    S --> R[复用现有业务与 SQLite 适配]
    R --> D[私有 DB 与旁车]
    R --> J[私有事务清单与备份]
    S --> W[受限 CAD 与 OCR 工作进程]
    S --> X[交互会话 Excel 工件]
    S --> H[只读 HTML 投影]
    T[测试账号] --> T2[隔离服务与合成库]
```

## 权限和状态

授权安装器经 SCM 注册独立进程服务。首选候选为虚拟账号 `NT SERVICE\GuoxuanDatabase`，需验证目标 Windows 客户端。等价选择为独立低权限本地服务账号。服务 SID 可配限制作纵深防御，并验证进程 token、目录、事件日志、工作文件及备份行为。服务不得与普通 GUI 共享有效文件权限。安装器与维护角色独占服务二进制和关键配置的修改权。 [虚拟服务账号](https://learn.microsoft.com/en-us/windows/win32/api/winsvc/nf-winsvc-createservicew) · [服务 SID](https://learn.microsoft.com/en-us/windows/win32/api/winsvc/ns-winsvc-service_sid_info)

专用本机目录关闭宽泛继承，核验 owner、DACL、父目录删除权限。服务需要对 SQLite 私有根和 DB/WAL/SHM/journal 有必要的读写、创建、删除权限，所有新文件继承配置。普通操作员、测试用户及旧共享组无访问权。事务、备份、日志密钥、恢复副本也纳入保护，公开 HTML 放独立目录。更改 ACL 和清理旧副本均另行批准。 [SQLite WAL](https://sqlite.org/wal.html)

SCM 启动先校验路径、版本与待恢复事务，进入 Ready、NeedsMigration、NeedsRecovery 或 Unavailable。正常启动不执行任何 DDL。受控停止时暂停接收、限时排空，完成或保留可恢复 journal。服务异常按有限退避恢复，先核对 WAL 与持久标记，歧义状态禁止写入。备份使用 SQLite 一致快照和业务文件清单，验证后才发布。恢复到独立目录，先演练验证，切换和维护另批。升级保持上一版二进制、配置和协议兼容证据。 [SQLite Backup API](https://www.sqlite.org/backup.html)

有限读连接、写队列或现有库级锁串行写入。事务内写入幂等回执和提交标记。文件、工作簿和 SQLite 跨资源按原 journal 做补偿，长计算放在写事务之外。客户端断开时，尚无持久副作用的操作可取消，已进入持久准备的操作由服务完成或恢复，客户端按操作 ID 查询。审计包含 SID、库、动作、对象、版本、结果、关联 ID、耗时和恢复状态。

## Excel 写回前置条件

现有原生 XLS 写回用 Excel COM。候选不在 Session 0 直接运行 Office 自动化。先验证登录会话中的低权限 Excel 工作器，只接收限时任务及受控工作副本。服务校验工件内容、目标行、截面图、版本和哈希，以服务权限提交正式文件与 DB。工作器无生产 DB 权限，路径、任务与工件通过租约及逻辑 ID 绑定。如果无法保证高保真与可信验证，生产切换维持 HOLD。另一个候选是受支持的无 Office 处理器，但须实测图片、公式、样式、打印设置与故障回滚。 [原生写回入口](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/ledger_admission.py:238) · [Microsoft Office 非交互自动化](https://learn.microsoft.com/en-us/office/client-developer/integration/considerations-unattended-automation-office-microsoft-365-for-unattended-rpa)
