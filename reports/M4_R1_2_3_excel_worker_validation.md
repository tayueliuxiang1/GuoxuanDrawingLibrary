# M4-R1.2.3 交互式 Excel 工作器

本轮在 Windows 交互会话 **Session 1** 运行真实 Excel COM。工作器检查非 Session 0 且存在交互 Shell，仅允许本次合成目录内固定命名工作簿和图像。测试驱动通过继承的匿名管道发出固定业务任务并接收回执。普通 SQLite 服务进程没有启动 Office。本轮未验证异身份 SCM 服务到交互工作器的端到端身份、派工及响应通道。

| 用例 | 实测结果 |
| --- | --- |
| 单行、两行追加 | 使用独立的旧 XLS 模板副本，先追加 A，再追加 B，均成功。校验回执、序号与原行保留 |
| 宽高和材质更新 | 更新 A 为 22.5 × 33.75 mm、6061-T6，B 保持对应 40 × 50 mm 与 6061-T6 |
| 截面图 | 给 A 插入合成 PNG。原生适配器在重开工作簿时核验实际图片锚点 |
| 与现有逻辑比较 | 直接入口与工作器均复用现有 `append_native_xls`。两个副本的工作表与全量单元格投影、已记录流及回执相同。这证明进程包装保持原写回语义 |
| 工作簿被占用与非法内容 | Windows 独占句柄阻止工作器访问，工作副本哈希保持。非法 XLS 输入拒绝 |
| 用户关闭、Excel 异常退出 | 只操作由探针新建且验证身份、只含一份合成副本的 Excel 进程。实际执行关闭不保存、终止该专用 Excel 进程。两种情况均无发布回执，独立权威副本哈希不变。工作副本字节均已变化，重读可用且未见未保存单元格标记 |
| 生产总账保真 | UNVERIFIED。仅合成数据。复杂合同格式、WPS 私有图像、宏和打印配置未覆盖，工作簿高保真不能从合成结果外推 |

最初中断探针错误地要求工作副本字节不变，首次在 Excel 关闭后失败。改为分别检查权威副本、可丢弃工作副本及是否生成发布回执。这个结果说明即使未主动保存，也不能把 Excel 工作副本当成未受影响的权威文件使用。交互工作器不得获得生产 DB 访问权限或自行发布正式工作簿。

[工作器](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/excel_worker.py) · [逐字段与图片验证](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/runs/excel_qrah1vd0/result.json) · [实际关闭/崩溃探针](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/runs/office_stop__nwafs05/result.json) · [现有原生 XLS 适配器](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/modules/ledger_admission.py:192)
