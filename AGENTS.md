# 国轩图库管理系统 — 项目开发治理规则（V1.0）

> 说明：本文件与 [.agents/rules/project-governance.md](file:///C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/.agents/rules/project-governance.md)、[docs/safety_rules.md](file:///C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/docs/safety_rules.md) 及 [governance/policy.yaml](file:///C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/governance/policy.yaml) 保持一致，详细执行流见 [.agents/skills/guoxuan-development-governance/SKILL.md](file:///C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/.agents/skills/guoxuan-development-governance/SKILL.md)。

1. **先读状态再动手**：研发任务启动时优先读取 [governance/baseline_state.json](file:///C:/Users/Administrator/Desktop/GuoxuanDrawingLibrary/governance/baseline_state.json)；无 Git 提交历史时严禁虚构提交历史，统一依据工作区 SHA-256 基线对比真实变更；源码变化后历史测试结果自动失效。
2. **授权直改与沙箱分层**：当前处于研发试验阶段，已在 `governance/policy.yaml` 授权的正式开发目录（`apps/`、`core/`、`modules/`、`skills/`、`tests/`、`docs/`、`governance/`、`tools/`）允许直接增量修改，无需把全部普通任务强制放入 `sandbox/`；但**自主试验性改动、高风险验证及破坏性/大批量测试**仍必须在 `sandbox/` 中隔离进行。
3. **真实变更识别与不可降级**：`--changed-files` 仅作补充提示，绝不隐藏真实文件变动或路径别名（`..`、绝对路径、大小写别名）；实际涉及 `L3`（图号自动确认、Reviewer、账本、权限、Schema、策略与规则）的改动不得声明降级为 `L0`/`L1`/`L2`。
4. **分层自动化回归与真实证据**：`L0`/`L1`/`L2` 普通开发变更免繁琐生产审批，按 `L1`（单元测试）/`L2`（含集成测试）自动选跑并保留真实 `JUnit XML` 与退出码证据；`L3` 必须执行不可跳过的专项安全/反例/契约测试；阶段结束前执行全量回归。
5. **诚实报告与严禁伪造**：所有报告必须绑定当前源码 SHA-256 与同快照执行产物（禁止复用旧 `preflight.json`/`selection.json`/`verify.json`），严格分列 `PASS` / `FAIL` / `SKIPPED` / `NOT RUN`；缺少证据、测试失败或结果与 JUnit 不一致时一律阻断通过。
6. **高危资产与策略保护门禁**：`original_dataset/`、`golden_dataset/`、`production/`、`backups/`、正式业务库与 630 条总账保持保护；CLI 参数（如 `--approve-policy-change` 或 `--rebuild-reason`）不能替代真实人工审批，仅可将需审批操作标记为“检测到需审批”。
