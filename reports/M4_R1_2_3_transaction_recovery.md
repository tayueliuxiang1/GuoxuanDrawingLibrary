# M4-R1.2.3 事务协调与恢复

恢复原型处理合成 SQLite、原版/已由 Excel 工作器准备的 XLS 与独立图纸文件。流程为：生成并验证 XLS 工作副本 → 保全权威版 → 持久化意图与哈希 → 发布工作簿 → 移动合成图纸 → SQLite 提交唯一标记 → 收尾 journal。三个资源没有共享原子事务。原型用固定路径、单操作与简单补偿验证顺序。现有 AdmissionService 的生产约束、锁、跨卷、图组与文件版本尚未接入。

| 注入点 | 实际结果 |
| --- | --- |
| Excel 已发布，DB 提交之前进程异常退出 | 子进程在写入 Excel 后退出。恢复还原原工作簿哈希，图纸留在待入库，状态 rolled_back |
| 图纸及 Excel 已发布，SQLite 事务内抛错 | SQLite 标记回滚。恢复还原工作簿和图纸位置，状态 rolled_back |
| DB 已提交，收尾意图写入前退出 | 持久标记与文件哈希验证通过，补记 committed。重复提交返回原状态，不重复移动 |
| DB 已提交后发现外部改写工作簿 | 恢复进入 needs_reconcile，保留未知内容，不盲目反写 |
| 工作器失败、关闭 Excel、专用 Excel 进程异常退出 | 未获得发布回执，权威 XLS 未变化。未验证 SCM 到工作器的端到端超时与异常交接 |

正常顺序要求验证 Excel 工作副本并安装成功后才允许 DB 提交。DB 提交后再发现文件异常的处理是锁定待核验，不能假设 DB 可以回滚。生产恢复要求重做持久化、磁盘满、掉电、工作簿互斥、重复/并发提交、图片保真和真实服务重启；本轮进程退出证据不能等同掉电测试。

[恢复源码](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/recovery.py) · [三个注入结果](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/runs/excel_qrah1vd0/result.json) · [提交后外部变更](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/runs/postcommit_drift_ytqd6l0r/result.json)
