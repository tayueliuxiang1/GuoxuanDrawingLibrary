# M4-R1.2 专项验证

**结论 HOLD。** 生产资产保护通过。Windows 符号链接实物用例未完成，暂不申请 M4-R1.3 全量回归。正式封版继续 HOLD。

| 验证 | 结果 |
| --- | --- |
| 读写、只读、URI、绝对/相对路径、大小写、路径穿越 | 在 SQLite 实际打开前拒绝 |
| 硬链接与 Windows 目录联接 | 合成库文件身份和联接目标均被识别并拒绝 |
| Windows 符号链接实物 | 跳过。操作系统拒绝当前进程创建链接，仍缺实物验证 |
| 普通 Python 子进程、原生 Python SQLite 入口及 ATTACH | 子进程启动继承防护。底层连接及 ATTACH 拒绝 |
| 隔离建库、正常读写、备份恢复到空测试目录 | 相关用例通过，全部使用临时数据库 |
| 正式初始化分支 | 合成库兼容时主库 SHA-256 不变。落后结构或缺失库拒绝补建 |
| 入库专项与 E2E | 独立入库用例通过。移除原正式库 SQL 探针后的 E2E 单例通过 |
| 生产 DB/WAL/SHM | 本轮开工及结束只读文件哈希一致，正式库没有成功建立 SQLite 会话 |
| R1 旧成绩和治理 | 原 680 项记录、依赖与治理基线保留。对照 R1.1 清单核验 43 项，无哈希漂移 |

短新目录中的最终针对性回归为 **41 通过、1 跳过**，E2E 另 **1 项通过**。保留两次诊断记录。首次运行在符号链接权限断言失败后将该权限不足情形单列为跳过。较深临时目录运行时，截面 GUI 用例未生成新裁图并失败。改用短根目录后，同一源码及断言通过。原失败的异常消息未被捕获，暂未确认是否由 Windows 路径长度导致。

## 复现入口

使用项目 `.venv\Scripts\python.exe -B -m pytest`。设置 `QT_QPA_PLATFORM=offscreen`，使用新的短路径 `--basetemp`、`-p no:cacheprovider` 和单独的 JUnit 输出。42 项专项涵盖 SQLite 隔离、数据库与任务、诊断与环境检查、单机备份安全、总账行、单项分组入库及审核 OCR 草稿。E2E 单独运行 `tests/integration/test_e2e_business_loop.py`，只执行该文件。没有运行全量套件。

如后续回归需要新的运行器、非 Python SQLite 或其他不继承启动钩子的程序，先补相应访问边界和负向验证。符号链接实物通过并确认受控入口后，再申请 M4-R1.3。事故首次建表进程仍标记 `ORIGINAL_SCHEMA_CREATION_PROCESS_UNRESOLVED`。

[最终专项 JUnit](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_evidence/guard_short.xml) · [单独 E2E JUnit](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_evidence/e2e.xml) · [文件哈希、源码指纹和全部测试结果](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_evidence/final_evidence.json)
