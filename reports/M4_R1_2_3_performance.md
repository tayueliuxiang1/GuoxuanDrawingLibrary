# M4-R1.2.3 原型性能

同一 Windows 工位、项目 Python、合成库。同 SID 独立进程的 Named Pipe 与 SQLite 直连使用同一业务 dispatch 和同形独立数据库。样本规模小，时间包含本轮请求边界的连接建立及事务。Windows SCM、异身份 ACL 和正式业务容量未测。

| 操作 | 样本 | IPC P50 / P95 | 直连 P50 / P95 |
| --- | ---: | ---: | ---: |
| 查一张图纸 | 20 | 2.590 / 2.926 ms | 2.255 / 2.965 ms |
| 草稿持久写 | 10 | 9.343 / 10.363 ms | 9.241 / 13.985 ms |

3 个并发客户端共 12 次查询 64.052 ms，共 6 次草稿写 58.801 ms。服务端单实例串行。正常退出后重新创建进程并首次读取原草稿 308.752 ms。前三项仅说明实验内实现开销相近，样本不足以断言 IPC 或直连更快。

| 其他项目 | 实测 |
| --- | ---: |
| Excel 直接调用，相同三步含一张截面图 | 23.081 s |
| 交互式工作器内相同三步 | 22.846 s |
| Excel 发布后进程退出的补偿 | 21.527 ms |
| DB 已提交后的确认收尾 | 8.816 ms |
| DB 事务内失败后的补偿 | 59.002 ms |

Excel 工作者计时不含匿名管道子进程启动。原型数据量、磁盘、工作簿和并发强度不足以得出生产 SLA。正式负载、独立服务身份与长时并发为 UNVERIFIED。

[管道采样](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/runs/pipe_1keferp0/result.json) · [Excel 与恢复计时](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/runs/excel_qrah1vd0/result.json)
