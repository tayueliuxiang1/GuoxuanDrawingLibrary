# 国轩图库开发治理参考矩阵与 JSON 契约

## 一、L0—L3 风险分级与测试策略

| 风险等级 | 典型范围 | 研发阶段审批 | 自动化测试范围 | 阶段/发布门槛 |
| :--- | :--- | :--- | :--- | :--- |
| **L0** | `*.md`、`docs/`、`SKILL.md` | 无需审批 | 边界核验与规则冲突检查 | 边界检查通过 |
| **L1** | 独立工具函数（`core/hashing.py`、`modules/env_probe.py` 等） | 无需审批 | 仅直接受影响单元测试 | 阶段末全量回归 |
| **L2** | 跨模块接口、SQLite、拆分/导出引擎、工作台 UI | 无需审批（高效迭代） | 受影响单元测试 + 集成测试 | 阶段末全量回归 |
| **L3** | 自动确认规则 (`drawing_identity.py` / `reviewer.py`)、账本、权限、策略文件、Golden/生产写入 | **高危审批门禁** | 单元测试 + 集成测试 + **不可跳过专项安全/反例/契约测试** | 全量回归 + 真实样本/Golden/回滚演练 |

## 二、测试状态四分法、快照绑定与安全门禁

1. 任何报告强制分开输出 `PASS` / `FAIL` / `SKIPPED` / `NOT RUN`，并明确列出 `unverified_scopes` 与 `pre_baseline_history_status`。
2. `preflight.json`、`selection.json`、`verify.json` 与 `pytest_results.xml` 均严格绑定当前工作区 `workspace_snapshot_sha256`、`policy_sha256` 与 `junit_sha256`；源码或配置任一改动后旧证据即失效，禁止复用或篡改 JSON 计数伪造 `APPROVED`。
3. `--changed-files` 仅用于补充范围，永不屏蔽真实 `L2`/`L3` 变更；所有路径统一规范化并拦截工作区外越权路径与别名绕过。
4. 本地工具对需审批项仅标记“检测到需审批 (`DETECTED_NEEDS_HUMAN_APPROVAL`)”且 `human_identity_verified=false`；CLI `--approve-policy-change` 或 `--rebuild-reason` 均不能绕过策略自扩权或清除未授权变更。
5. 失败原因显式分类：`baseline_failure`（既有失败）、`env_failure`（环境缺件）、`current_regression`（本次回归）。

## 三、标准 JSON 数据契约与脚本分工

- `tools/governance/preflight.py` -> `preflight.json`（工作区、Git 历史可用性、基线、源码与受保护哈希、工具环境）
- `tools/governance/select_tests.py` -> `selection.json`（diff 方式、变更文件、AST 逆向依赖、风险定级、`selected_tests`、执行统计与 `junit.xml`）
- `tools/governance/verify_changes.py` -> `verify.json`（未授权写入、受保护文件变化、策略自扩展企图、意外产物检查）
- `tools/governance/generate_report.py` -> `governance_report.json` & `governance_report.md`（聚合四态统计、阻塞项、审批项与可追溯验收结论）
