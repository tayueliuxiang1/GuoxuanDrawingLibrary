---
name: guoxuan-development-governance
description: >-
  Unified development governance workflow for GuoxuanDrawingLibrary. Use on any code
  change, bugfix, refactoring, or Agent maintenance task to perform baseline loading,
  Git/SHA-256 impact analysis, L0-L3 risk grading, targeted/integration/L3 test
  selection, boundary enforcement, and traceable verification reporting.
---

# 国轩图库统一开发治理工作流

按需按以下七步执行，遵循 [AGENTS.md](../../../AGENTS.md) 与 [governance/policy.yaml](../../../governance/policy.yaml)。研发试验期对普通变更保持高效自动验证，仅对高风险/受保护操作触发门禁。

## 标准七步闭环

1. **任务分析**：提炼本次开发目标、受影响模块、验收条件及写入范围（确认不触碰 `original_dataset/`、`golden_dataset/`、`production/`、`backups/` 与 630 条总账；普通授权开发可在正式对应目录增量改动，自主试验、高风险验证与破坏性测试应先入 `sandbox/`）。
2. **开发后与验收前采集真实状态**：运行前置校验检查当前快照、规则一致性、环境及已有测试基线有效性（源码变化则历史通过记录自动标记 `STALE`；若仓库无 Git 提交历史则不虚构差异）：
   `python tools/governance/preflight.py --workspace . --output .governance_runs/preflight.json`
3. **变更影响分析与风险分级 (`L0`—`L3`)**：
   - 基于 `baseline_state.json` SHA-256（及可用 Git 差异）统一规范化真实路径，防止 `..`、绝对路径或大小写别名绕过；`--changed-files` 仅作补充提示，绝不隐藏真实高风险改动。
   - **L0**：纯文档/说明（边界核验）。
   - **L1**：普通工具函数/局部修复（仅受影响单元测试）。
   - **L2**：跨模块接口、数据库、拆分/导出引擎、工作台（单元测试 + 集成测试）。
   - **L3**：图号自动确认、Reviewer、幂等账本、安全权限、Schema、策略与规则文件、Golden/原始资产（不可跳过专项安全/反例/契约测试 + 人工审批门禁）。
4. **增量开发实施**：每次聚焦一个逻辑完整单元，遵守已有业务契约并保留用户既有修改；若代码在测试后再次修改，必须从第 2 步重跑全套校验以绑定最新源码快照。
5. **测试选择、实测执行与失败归因**：
   `python tools/governance/select_tests.py --workspace . --preflight .governance_runs/preflight.json --output .governance_runs/selection.json --run`
   - 失败、选择器故障、退出码非 0 或缺少对应 JUnit XML 证据一律阻断通过；严格区分 `PASS` / `FAIL` / `SKIPPED` / `NOT RUN` 并按 `baseline_failure` / `env_failure` / `current_regression` 归因。
6. **越权校验与阶段全量回归**：
   `python tools/governance/verify_changes.py --workspace . --preflight .governance_runs/preflight.json --output .governance_runs/verify.json`
   - 检测越权写入、受保护资产及策略削弱/自扩权；阶段结束或准备合入发布前在 `select_tests.py` 追加 `--stage-end` 运行全量回归。
7. **可追溯报告生成与受控基线更新**：
   `python tools/governance/generate_report.py --preflight .governance_runs/preflight.json --selection .governance_runs/selection.json --verify .governance_runs/verify.json --output-dir .governance_runs --update-baseline`
   - 严禁复用旧产物或篡改 JSON 宣布通过；仅当 `acceptance_decision == APPROVED`（无阻断、无待审 `NEEDS_HUMAN_APPROVAL`、无遗留 `STALE` 测试）时才更新 `baseline_state.json`。

详细等级矩阵、JSON 契约与 Agent 复用说明见 [references/risk_and_workflow.md](./references/risk_and_workflow.md)。
