# 第一轮自动化测试与验证报告（Round 1 Test Report）

- **测试日期**：2026-11-10
- **执行环境**：Windows 11 专业版 / Python `3.14.6` (`.venv`) / `pytest 9.2.0`
- **真实性声明**：本轮测试覆盖基础设施单元测试、模块适配集成测试、Skills 加载校验测试、PySide6 GUI 启动与导航测试以及本机 AutoCAD 2027 / Excel COM 环境实测。由于用户尚未导入真实生产案例（38 张图纸 / 4 个来源 / 630 条记录），**本报告不包含真实生产数据集回归通过结论，亦未声称已连通真实 DeepSeek 在线 API（当前环境未设置 `DEEPSEEK_API_KEY`）**。

---

## 一、Pytest 自动化测试汇总

执行命令：`.venv\Scripts\python.exe -m pytest -v`

| 测试套件 | 测试用例 | 结果 | 验证内容 |
| :--- | :--- | :--- | :--- |
| `tests/unit/test_config_and_hashing.py` | 2 项 | **PASSED** | YAML 默认/本地配置合并读取与保存；文件及目录 SHA-256 确定性哈希 |
| `tests/unit/test_database_and_tasks.py` | 3 项 | **PASSED** | SQLite 10 张表初始化；多图库 CRUD 与状态持久化；任务创建/暂停/恢复/步骤证据追踪 |
| `tests/unit/test_security_and_sandbox.py` | 3 项 | **PASSED** | `original_dataset` & `golden_dataset` 只读写入拦截；修改前备份与 SHA-256 回滚；Sandbox 五项发布门禁在 Golden 未导入时阻断 |
| `tests/unit/test_ai_provider.py` | 2 项 | **PASSED** | `DeepSeekProvider` 结构校验；无 API Key 安全降级 (`not_configured`)；月度 $10 预算硬拦截 (`budget_blocked`) |
| `tests/integration/test_skills_loader.py` | 3 项 | **PASSED** | 5 个专业 Skills 目录、`SKILL.md` frontmatter、`references/`、`scripts/` 完整度；`.agents/skills.json` 映射；5 个脚本真实 CLI 执行 |
| `tests/integration/test_cad_excel_pdf_adapters.py` | 3 项 | **PASSED** | 本机环境探针；`ezdxf` 读写 DXF；`ExcelBridge` 只读探测；`pypdf` 页数与文本层探测 |
| `tests/gui/test_desktop_gui.py` | 1 项 | **PASSED** | PySide6 桌面端启动、6 个左侧导航页面切换、AI Assistant 确定性规划任务入库、图库新建与切换、设置页探测展示 |
| `tests/golden/test_golden_contract.py` | 1 项 | **PASSED** | 校验 `benchmark_contract.json` 38/4/630/0 契约完整未被篡改且状态为 `AWAITING_REAL_DATASET_IMPORT` |
| **合计** | **18 项** | **18 passed (100%)** | 耗时 `14.63s` |

---

## 二、外部生产引擎专项实测记录

1. **桌面 GUI 真窗口冒烟启动**：`.venv\Scripts\python.exe -m apps.desktop.main --skip-wizard --smoke-ms 1200` 返回码 `0`，成功初始化真实 `database/guoxuan_library.db`（10 张表就绪，默认图库 `GX-MAIN` 已建档）。
2. **AutoCAD 2027 `accoreconsole.exe` 实测**：通过 `modules/autocad_bridge.py` (`AcCoreConsoleRunner`) 调用 `accoreconsole.exe` 执行 `.scr`/AutoLISP 成功（`rc=0`, `timed_out=False`）；前置独立脚本验证了 `ACADVER=26.0`、`_.SAVEAS` 生成 DWG 与 `_.DXFOUT` 导出 DXF 正常。
3. **Microsoft Excel 16.0 COM 实测**：通过 `win32com.client.DispatchEx('Excel.Application')` 无界面创建/打开 `.xlsx` 与 `.xls`、写入单元格、通过 `Shapes.AddPicture` 嵌入图片并验证已有公式 `=A2&"-R1"`、既有 Shape 与背景填充颜色完整保留（`rc=0`）。

---

## 三、已知问题清单（Known Issues）

1. **真实生产数据集尚未导入**：`original_dataset/` 与 `golden_dataset/` 目前仅有保护框架和 38/4/630 契约文件，尚不能运行真实图库全量拆分、识别与零错配回归。
2. **`DEEPSEEK_API_KEY` 未配置**：本机未注入真实 API Key，因此仅验证了配置、Payload 构造、预算拦截和降级处理，尚未测试在线 API 真实往返。
3. **AutoCAD `accoreconsole.exe` 编码与启动开销特性**：中文版 AutoCAD 2027 默认 `ANSI_936`，直接传 `/?` 会挂起超时且 stdout 混杂 UTF-16LE/GBK；框架已通过文件交换、下划线命令前缀和 `stdin=DEVNULL` 规避，但单次冷启动约 5~8 秒，下一阶段批量处理多张 DWG 时须实现单会话批处理脚本合并优化。
4. **图形审核工作台完整交互待下一阶段落地**：当前已搭建 `QGraphicsView` 缩放平移画布基座，尚未接入真实 DWG/PDF 矢量或高清位图渲染、图框叠加高亮、多图对比与批量改号提交闭环。
5. **PySide6 Windows 启动首次渲染依赖**：首次启动时部分旧目录如未触发引导，将在下次正式交互运行 `python -m apps.desktop.main` 时弹出“首次启动选择数据根目录”引导窗口。
