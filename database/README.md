# database（SQLite 数据库目录）

存放关系型数据库表结构定义（[schema.sql](schema.sql)）及运行时生成的 SQLite 数据库文件（默认 `guoxuan_library.db`）。

## 核心表说明

1. `libraries`：多图库注册与配置
2. `tasks` & `task_steps`：任务编排、Agent 分工、工具调用与进度证据追踪
3. `drawings`：图纸资产台账、SHA-256、识别置信度与人工审核状态
4. `excel_records`：Excel 图纸目录行快照与匹配状态
5. `audit_issues`：核对异常与待审事项
6. `file_audit_logs`：修改前备份、回滚与 SHA-256 审计日志
7. `ai_usage_logs`：DeepSeek API 调用与月度预算统计
8. `sandbox_experiments`：自主研发沙箱实验与发布门禁台账
9. `system_state`：首次启动引导状态与系统级持久化键值
