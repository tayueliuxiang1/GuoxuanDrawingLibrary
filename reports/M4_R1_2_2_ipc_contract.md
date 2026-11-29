# M4-R1.2.2 Named Pipe 业务契约草案

## 双向信任

生产 pipe 仅允许本机。首个实例采用独占创建，端点冲突时停止启动，启用 `PIPE_REJECT_REMOTE_CLIENTS`，使用显式 DACL。仅授予服务建立实例的权限，客户端采用必要的具体读写权限，不授予可创建实例的 `FILE_GENERIC_WRITE`。生产、测试和维护端点各用不同名称与 ACL。客户端在发送凭据、敏感数据或写命令前验证真实服务身份。首实例标志本身不能替代这一验证。候选采用 Windows SSPI 的双向认证与消息完整性，若目标工作组的安全包无法满足双向认证，则验证经受信安装配置绑定证书的成熟安全通道，拒绝降级到仅靠名称或 PID。 [Pipe ACL](https://learn.microsoft.com/en-us/windows/win32/ipc/named-pipe-security-and-access-rights) · [服务端创建](https://learn.microsoft.com/en-us/windows/win32/api/namedpipeapi/nf-namedpipeapi-createnamedpipew)

服务读取有大小上限的完整请求后，在该连接线程调用 `ImpersonateNamedPipeClient`。通过 `OpenThreadToken` 与 `GetTokenInformation` 取实际用户 SID、组、安全上下文，映射到库和角色。每条写命令核对主体与连接一致。模拟失败拒绝请求，恢复服务身份失败关闭处理进程或工作端，避免错用 token。授权完成并恢复服务身份后才读写服务文件。客户端声明的用户、角色和 PID 不作认证依据。 [Windows 客户模拟](https://learn.microsoft.com/en-us/windows/win32/api/namedpipeapi/nf-namedpipeapi-impersonatenamedpipeclient) · [读取线程 token](https://learn.microsoft.com/en-us/windows/win32/api/processthreadsapi/nf-processthreadsapi-openthreadtoken)

## 请求、响应和权限

用长度前缀承载 UTF-8 JSON，帧长度、并发连接、页大小、输入字符串及截止时间均有服务端上限。拒绝不支持的协议版本、未知字段、重复 JSON 键和超限输入。路径用服务端登记好的逻辑 ID，图像等大对象通过独立受控工件凭据传递，工件 ID 限定当前 SID、动作和有效期。所有 SQL 由服务端实现。

<table>
<tr><th>方法</th><th>请求关键项</th><th>权限及返回</th></tr>
<tr><td>service.status / library.search / drawing.detail</td><td>库 ID、组合筛选、分页、图纸 ID</td><td>已认证查图角色。受限 DTO、页游标、版本或服务状态</td></tr>
<tr><td>review.save_draft / review.record_decision</td><td>图纸 ID、预期版本、草稿或明确决策、依据引用</td><td>审核角色。当前版本及审校回执</td></tr>
<tr><td>agent.claim / agent.submit_evidence</td><td>任务 ID、租约、输入版本、证据工件 ID</td><td>独立工作器。限分配任务，不允许批准或迁移</td></tr>
<tr><td>admission.preflight / admission.commit</td><td>图组和版本、先决条件、服务签发的预检标识、用户确认</td><td>授权入库角色。预检仅返回计划，提交返回操作 ID 和回执。服务重新校验状态和哈希</td></tr>
<tr><td>operation.status</td><td>操作 ID</td><td>原请求者或授权运维。状态及可继续操作</td></tr>
<tr><td>maintenance.*</td><td>计划 ID、获批维护凭证</td><td>独立维护端。单独授权建库、迁移、备份和恢复，无任意 SQL</td></tr>
</table>

公共信封字段 `version`、`request_id`、`method`、`params`。写操作另需 `idempotency_key` 与涉及对象的 `expected_version`。响应含 `request_id`、`status`、`code`、`operation_id` 和受限业务正文。生产协议不接收 SQL、ATTACH、路径或客户端身份字段。错误码统一为 `UNAUTHENTICATED`、`FORBIDDEN`、`INVALID_ARGUMENT`、`UNSUPPORTED_VERSION`、`VERSION_CONFLICT`、`IDEMPOTENCY_CONFLICT`、`BUSY`、`WORKBOOK_LOCKED`、`NEEDS_MIGRATION`、`NEEDS_RECOVERY`、`UNAVAILABLE`。失败响应无栈和正式绝对路径。

同一 SID、库、方法和幂等键绑定规范化请求指纹，成功回执与 DB 提交同事务写入。相同重发返回原结果，不同正文返回冲突。连接超时不宣告回滚，客户端先查操作状态再使用原键重试。审计主体来自服务 token 映射。协议兼容、端点认证和角色矩阵未运行验证。
