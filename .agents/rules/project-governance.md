# 国轩图库管理系统研发与数据安全治理规则

1. **真实性铁律**：禁止虚构真实测试结果或空仓库 Git 历史；禁止将模拟数据测试描述为真实生产验证；测试结论必须对应真实退出码、JUnit 证据与源码 SHA-256 指纹。
2. **基准与资产保护铁律**：`original_dataset/`、`golden_dataset/`、`production/`、`backups/`、正式数据库与 630 条历史总账为受保护区。禁止开发 Agent 修改标准答案、删改失败样本、放宽断言或绕过治理策略检查。
3. **研发分级与沙箱隔离铁律**：研发试验阶段，允许在 [governance/policy.yaml](file:///C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/governance/policy.yaml) 明确授权的开发目录（`apps/`、`core/`、`modules/`、`skills/`、`tests/`、`docs/`、`governance/`、`tools/`）内按 `L0`—`L3` 规则直接进行增量开发，无需将普通研发任务全部强制放入 `sandbox/`；但**自主试验性改动、高风险探索性验证与破坏性/批量压力测试**必须在 `sandbox/` 中隔离执行，严禁直接篡改 `production/`。
4. **原始资料只读与高危变更门禁**：任何业务流程禁止直接覆盖原始 DWG、原始 PDF、原始 Excel 与黄金基准文件。涉及正式生产发布、高危安全/策略调整或图号自动确认规则核心变更，必须先备份、校验 SHA-256、具备可回滚方案并等待独立人工明确审批（CLI 标记不构成人工身份认证）。
5. **不猜测图号原则**：无法高置信度确认的图号必须标记为待人工审核，不得猜测或强行自动登记。
6. **AI 成本与降级原则**：Python 确定性规则优先，仅在复杂或模糊场景调用 DeepSeek API；严格遵守每月 10 美元预算限制，不允许无限重试，API 故障时本地流程必须继续可用。
