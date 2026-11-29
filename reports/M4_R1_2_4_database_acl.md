# M4-R1.2.4 数据库目录 ACL

**HOLD。** 当前 Codex 工具令牌对上轮合成主库能实际打开并读取 SQLite 文件头，也能获得 `FILE_WRITE_DATA` 句柄。只申请并关闭写权限句柄，未写入。合成备份同样允许当前令牌申请读取句柄。此结果是本轮实际访问反例，不能用于替代不同 Windows 账户测试。

| 路径对象 | 只读观测 | 验收状态 |
| --- | --- | --- |
| sandbox、原型根、runs 父目录 | DACL 未阻断继承，分别观察到 4 个 ACL 条目。当前令牌对运行目录的父目录可取得 `FILE_DELETE_CHILD` 权限句柄，未删除 | 父目录仍需纳入有效权限实测 |
| 上轮 pipe 实验运行目录 | 阻断继承，3 个显式 ACL 条目。当前令牌可取得 `WRITE_DAC`。这是上轮生成的目录配置 | 无独立服务身份，不构成隔离通过 |
| 合成主库、测试库与备份 | 3 个继承 ACL 条目。上行合成主库和备份的当前令牌实际权利如上 | 普通、Agent、pytest、服务等跨账号验证 BLOCKED |
| WAL / SHM | 上轮在真实合成 WAL 写连接开启时读取到各 3 个继承条目。本轮未建立跨账号 WAL 写入环境 | UNVERIFIED |
| 日志、临时文件、备份目录与恢复副本 | 本轮未建立新服务运行目录，无法做不同 token 下的读取、修改、重命名或父目录删除验证 | BLOCKED |

下一次获批的隔离工位实验应创建一套新合成文件。服务至少拥有 SQLite 建立和删除旁车、读取及必要写入权。用服务、普通、Agent、pytest 及未知账号分别测试 DB、WAL、SHM、备份、日志、临时文件和父目录。测试需包含父目录删除和重命名，不能只核对 ACE。还应为脚本、治理和用户文件安排已知内容的隔离替身测试服务越界，禁止对真实项目文件写入测试。

[实际文件句柄探针](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_4_identity_evidence/access_probe.json) · [ACL 与父目录清单](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_r1_2_4_identity_evidence/environment.json) · [上轮旁车继承证据](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/m4_database_service_prototype/runs/acl_sidecars_a48uqc78/result.json)
