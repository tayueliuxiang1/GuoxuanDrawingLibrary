# 流水线阶段依赖与交付物校验规范

## 阶段 DAG 依赖矩阵

| 阶段编号 | 阶段名称 | 前置依赖 | 负责 Skill | 必须交付物 |
| :--- | :--- | :--- | :--- | :--- |
| S0 | 前置检查与备份锁 | 无 | 核心安全引擎 | `env_snapshot.json`, `source_sha256_manifest.json` |
| S1 | 图纸格式解析与拆分 | S0 | `autocad-automation`, `drawing-split` | `split_drawings_manifest.json`, 单页 DWG/DXF/PDF 及截面图 |
| S2 | 图库交叉核对 | S1 | `library-audit` | `audit_report.json`, 缺失/孤立/重复/错配清单 |
| S3 | 人工审核确认门禁 | S2 | 审核工作台（人工） | `confirmed_decisions.json`（零未决疑似图号） |
| S4 | Excel 同步与二次核对 | S3 | `excel-file-match`, `library-audit` | `backup_receipt.json`, 更新后 Excel 及二次核对零错配报告 |

## 暂停与恢复原则

1. 每次阶段切换前向 SQLite `tasks` 与 `task_steps` 写入持久化检查点。
2. 恢复任务时，通过比对检查点记录的输入文件 SHA-256 确认上下文未漂移；若源输入发生变化，禁止直接续跑，须重新从 S0 启动。
