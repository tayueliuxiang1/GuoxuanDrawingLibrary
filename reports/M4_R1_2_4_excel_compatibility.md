# M4-R1.2.4 交互式 Excel Worker 兼容复测

在本轮新建的 `excel_jc7oizok` 目录内重跑既有隔离脚本。只复制项目的合成 XLS 夹具。本次调用的 SQLite 是事务恢复探针新建的合成数据库，Excel 工作者只处理命名工作副本和合成图片。独立 SCM 服务未运行，因此**异身份服务与交互 Worker 的权限交接仍为 UNVERIFIED**。

| 检查 | 结果 |
| --- | --- |
| 真实交互式 Excel COM | PASS。工作器在 Session 1，未在非交互服务中自动化 Office |
| 工作副本与权威副本分离 | PASS。现有写回适配器在两个独立工作副本上逐字段对比一致，包含两行追加、一次材质和宽高修改、一张截面图锚点 |
| 工作簿锁定或非法输入 | PASS。占用时拒绝，哈希不变，非法文件拒绝 |
| 发布门槛 | 合成驱动只在 Worker 成功回执后进入文件发布测试。生产版跨身份发布门禁 UNVERIFIED |
| Excel 发布后协调进程退出 | PASS。先保留事务意图，补偿时恢复原工作簿和图纸状态 |
| SQLite 提交失败及提交后退出 | PASS。提交失败后补偿回滚，已提交则读标记并补齐日志，重复请求不再次发布 |
| Excel 直接打开正式库 | 本轮脚本未连接生产库。对一个独立 Worker Windows 账号执行正式样式拒绝测试仍 BLOCKED |
| 权威工作簿提交后被外部改动 | 本轮未重复注入。上轮合成探针进入 needs_reconcile 并保留外部改动 |

本轮现有原生写回代码未改。直连适配器约 16.40 秒，子进程内工作器约 17.95 秒，均为同样三步合成操作。未运行正式 GUI、入库集成测试或任何生产 SQL。

[本轮逐字段和恢复结果](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/runs/excel_jc7oizok/result.json) · [上轮外部改动拒绝](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/runs/postcommit_drift_ytqd6l0r/result.json) · [工作器](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/excel_worker.py)
