# M4-R1.2.1 路径安全专项

**HOLD。** 最小探针只使用与项目正式库无关的根外合成库及受防护的内存连接。

| 检查 | 本轮实测 |
| --- | --- |
| 绝对路径直接连接合成保护库 | 拦截 |
| `mode=ro` URI 直接连接同一合成库 | 拦截 |
| 默认 authorizer 下的 SQL `ATTACH` | 拦截 |
| 清除 authorizer 后的只读 SQL `ATTACH` | 成功读取根外合成库标记。绕过成立 |
| 合成保护库 DB/WAL/SHM | 探针前后哈希或不存在状态相同 |
| 正式 DB/WAL/SHM | 本轮前后文件哈希一致。未建立生产 SQLite 会话 |

原生 SQLite 的 SQL `ATTACH` 不会回流到 Python `sqlite3.connect` 的审计事件。连接对象允许替换或清除 authorizer，因此直接连接反例通过仍不足以说明所有访问路径安全。确认绕过后按停止条件停止专项执行和改动。首次运行尝试中的内存连接未显式开启 SQLite URI 处理，根外 URI 无法打开。复跑明确开启该选项后成功读取。

绝对/相对路径、大小写、穿越、硬链接和 Windows 目录联接的通过证据来自 R1.2，本轮未重跑整套矩阵。Windows 符号链接维持 R1.2 的 **SKIP**，本机无已验证的创建权限，本轮未重跑。URI 参数变体及可控身份替换没有动态验收。

**TOCTOU 仍存在。** 当前实现先 `resolve/samefile`，再由 SQLite 根据路径打开文件。若这两步之间有权限替换文件、硬链接、目录重解析点或旁车文件，文件打开目标可能不同。Python SQLite 标准接口不提供让调用方以已验证文件句柄安全打开原库及旁车的能力。本轮未运行竞态注入，不能宣称已消除。

拟采用受限测试进程或独立 Windows 工位，确保生产目录在该进程权限下不可读写，同时禁止绕过受控的子进程启动。短期保留路径校验、创建受控临时根、限制重解析点和链接、重复核对文件身份，并封住测试连接的 authorizer 替换入口。Python 封装只能加固误用边界，不能代替系统权限。修复后必须复测底层连接、authorizer 重置、ATTACH、URI 参数与 Windows 符号链接及重解析竞态。

[隔离绕过证据](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/r121_q8ked8vs/bypass.json) · [正式文件收尾哈希](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/sandbox/r121_q8ked8vs/protected_after.json) · [R1.2 专项](C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/reports/M4_R1_2_isolation_tests.md)
