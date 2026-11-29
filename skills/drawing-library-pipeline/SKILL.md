---
name: drawing-library-pipeline
description: >-
  国轩图库管理系统总工作流编排器。当用户下达图库导入、多来源工程图纸拆分、图号核对、
  Excel 目录补齐或图库全链路维护任务时激活，负责目标解析、阶段依赖调度、交付物校验、
  暂停恢复控制及最终汇总。
---

# drawing-library-pipeline（总工作流编排器）

本 Skill 负责编排工程图库处理的全生命周期流水线，协调下游 4 个专业 Skill（`autocad-automation`、`drawing-split`、`library-audit`、`excel-file-match`），严禁绕过阶段门禁与安全备份检查。

## 核心职责边界

1. 接收自然语言任务并拆解为受控阶段计划。
2. 维护阶段依赖关系：
   - **Stage 0（环境与安全前置）**：确认原始资料只读保护、建立任务记录、检查 AutoCAD/Excel 环境。
   - **Stage 1（解析与拆分）**：按格式调度 `autocad-automation` 与 `drawing-split`。
   - **Stage 2（图库交叉核对）**：调度 `library-audit` 对比图纸资产与 Excel 目录。
   - **Stage 3（人工审核门禁）**：所有低置信度图号、重复图号、作废疑义图纸必须挂起等待人工确认，禁止猜图号。
   - **Stage 4（受控写回与二次核对）**：备份目标 Excel 与图库后调度 `excel-file-match`，并二次执行 `library-audit` 实现零错配。
3. 控制任务暂停（`pause_task`）与断点恢复（`resume_task`），检查各阶段交付物清单是否齐全。

## 专业规范与脚本分离

- 阶段依赖与交付物门禁规则见：[pipeline_stages.md](./references/pipeline_stages.md)
- 人工审核与异常处理规范见：[escalation_rules.md](./references/escalation_rules.md)
- 确定性阶段计划生成器：[plan_pipeline.py](./scripts/plan_pipeline.py)

## 执行与校验步骤

1. 读取目标图库上下文与任务输入清单（确认所有源路径均属于合法只读输入，非直接覆盖目录）。
2. 调用 [plan_pipeline.py](./scripts/plan_pipeline.py) 生成结构化阶段依赖图与预期交付物清单。
3. 依次驱动各阶段执行；每阶段结束核对输出 Artifact 是否存在及 SHA-256 完整性。
4. 如遇用户暂停指令或出现 `uncertain_no` / `mismatch` 阻断项，立即切换任务为 `paused` 并保留断点证据。
5. 所有阶段通过后生成汇总报告，核验任务状态转为 `completed`。
