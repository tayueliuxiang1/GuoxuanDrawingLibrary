# 第一轮技术选型与架构验证报告（Technology Selection Report）

- **项目**：国轩图库管理系统（Guoxuan Drawing Library Management System）
- **编制日期**：2026-11-10
- **选型总原则**：以 Windows 11 + AutoCAD 2027 + Microsoft Excel 真实环境兼容性为最高优先级，拒绝过度设计与脆性依赖。

---

## 一、桌面 GUI 框架选型对比

| 评估维度 | **PySide6 (Qt 6.12.0) [选定]** | PyWebView + Web 前端 | Electron / Tauri + Python | Tkinter / CustomTkinter |
| :--- | :--- | :--- | :--- | :--- |
| **环境兼容性** | 原生提供 Python 3.14 (`cp314`) 官方 wheel | 依赖系统 WebView2 + `pythonnet` CLR 桥 | 本机无 Rust 环境，Tauri 无法构建；Electron 包体 >150MB | 内置但现代控件贫乏 |
| **图纸预览与 ROI 标注能力** | **极强**：原生 `QGraphicsView` 轻松支持大图平滑缩放/平移、矢量图框高亮与多图同步对比 | 需用 HTML5 Canvas/SVG 自行实现大图瓦片与坐标同步 | 同 Web，还须跨进程传输图像 | `Canvas` 在高 DPI 与大图缩放下卡顿明显 |
| **复杂表格与数据密度** | 原生 `QTableWidget`/`QTableView` 高效承载 630+ 条图纸与审核流 | 依赖前端表格组件库 | 依赖前端表格组件库 | 表格渲染与多列冻结支持差 |
| **开发与维护成本** | **最低**：全 Python 单栈，零跨语言状态同步成本 | 需双栈维护 (Python + JS/TS) | 需三层维护 (UI + Node/Rust + Python Sidecar) | 复杂布局样式维护成本高 |

**选型结论**：选定 **PySide6 (Qt 6.12.0)**，配合浅色现代工作台 QSS 主题。

---

## 二、Python 与桌面界面通信方案

| 方案 | 适用场景 | 稳定性与复杂度 | 选型结论 |
| :--- | :--- | :--- | :--- |
| **同进程 Qt Signal/Slot + `QThread` / `ThreadPoolExecutor` [选定]** | PySide6 原生架构 | 无序列化/端口冲突/僵尸子进程风险；通过 `pythoncom.CoInitialize()` 在工作线程安全跑 COM | **选定** |
| 本地 HTTP/WebSocket (FastAPI/Uvicorn) | WebView/Electron 跨进程架构 | 须管理端口占用、鉴权、子进程保活与崩溃恢复 | 不采用（过度设计） |
| 独立长耗时外部引擎 (`accoreconsole.exe`) | CAD 批处理隔离 | 使用 `subprocess.run(..., stdin=DEVNULL, timeout=...)` 隔离执行并读取临时文件成果 | **配合使用** |

---

## 三、AutoCAD 2027 自动化方式实测对比

在当前主机对 **AutoCAD 2027 中文版 (R26.0.118.0.0)** 进行了实际运行验证：

| 机制 | 实测发现与性能特征 | 适用范围 |
| :--- | :--- | :--- |
| **`accoreconsole.exe` + AutoLISP [主力批处理]** | 实测冷启动并执行脚本导出 DWG + DXF 仅需 **5.18s ~ 7.91s**，零界面弹窗。<br>**关键避坑实证**：<br>1. 无脚本执行 `/?` 会等待输入直至超时挂起，必须传入 `stdin=DEVNULL`、明确 `timeout` 并在脚本末尾强制 `_.QUIT _Y`。<br>2. 中文版 AutoCAD 2027 默认 `DWGCODEPAGE=ANSI_936`，即便 `/l en-US` 仍输出中文提示且 stdout 混杂编码；所有命令必须带下划线全球前缀（如 `_.DXFOUT`, `_.SAVEAS`, `_.WBLOCK`），结构化结果**必须由 AutoLISP 写入临时文件**而非解析 stdout。 | DWG→DXF 转换、Layout 枚举、WBLOCK 区域拆图、批量打印 PDF/PNG 截面图、缺失字体与 XREF 检查 |
| **AutoLISP** | 直接运行于 `accoreconsole` 或 `acad.exe` 内部图数据库上下文，无跨进程 COM 封送开销 | 块属性提取、图框搜索、图元过滤、`_.WBLOCK` 精确拆图 |
| **COM (`AutoCAD.Application.26`) [辅助/交互]** | 注册表 CLSID `{E76F49EB-7DAE-4682-ADE6-6C12ECA76DD7}` 就绪；适合已打开 GUI 文档、或特定必须依赖主界面的插件/打印场景，但受模态弹窗和启动重量限制 | 需要连接当前用户已打开 AutoCAD 会话或极少数仅 GUI 支持的命令 |

---

## 四、Excel `.xls` 与 `.xlsx` 处理方式实测对比

在当前主机针对 `.xls` 与包含公式+背景填充+嵌入式图片的 `.xlsx` 进行了实测对比：

| 处理方式 | `.xls` 支持 | `.xlsx` 既有图片与复杂图形保留 | 公式与样式保留 | 选型定位 |
| :--- | :--- | :--- | :--- | :--- |
| **Microsoft Excel COM (`win32com.client.DispatchEx('Excel.Application')`) [正式写回主力]** | **100% 原生支持**（实测读写及 `Shapes.AddPicture` 成功，耗时含冷启动约 10s） | **100% 原生保留**：实测保留原有 Shape (count 1→2)、公式 `=A2&"-R1"`、背景填充颜色 | 完整保留打印设置、合并单元格、批注与公式 | **所有正式写入、新增行、截面图片插入（`.xls` & `.xlsx` 通用）** |
| `openpyxl (read_only=True)` | 不支持 `.xls` | 修改回存复杂表格时存在丢失 DrawingML 图形/图表/控件的风险 | 仅读取值与结构快 | **仅用于 `.xlsx` 高速只读扫描表头与目录快照** |
| `xlrd` | 仅只读 `.xls` | 不支持写回与图片操作 | 仅读取单元格值 | **仅用于 `.xls` 高速只读扫描** |

---

## 五、DWG / DXF / PDF 解析方案

1. **DWG**：通过 `accoreconsole.exe` 统一安全转换为临时 DXF（或抽取 LISP JSON），避免依赖无官方授权的逆向 DWG 二进制解析库，100% 兼容 AutoCAD 2027 最新格式。
2. **DXF**：使用 **`ezdxf 1.4.5`** 纯 Python 内存高速解析 `ModelSpace` / `Layout` / `INSERT` 属性块 (`ATTRIB`) / `TEXT` / `MTEXT` / `LWPOLYLINE` 图框。
3. **PDF**：采用 **`pypdf 7.0` + `pdfplumber 0.11.10` + `pypdfium2 5.15.2`** 组合：`pypdf`/`pdfplumber` 精确抽取矢量文字与坐标定位图框标题栏，`pypdfium2` 无须外装 Poppler 即可高速渲染高 DPI 局部图片供审核预览与按需视觉理解。

---

## 六、SQLite 数据库架构

- 启用 **`PRAGMA journal_mode = WAL`** 与 **`PRAGMA foreign_keys = ON`**，支持 GUI 前台阅读与后台工作线程写入并发。
- 已设计 10 张核心表（`libraries`, `tasks`, `task_steps`, `drawings`, `excel_records`, `audit_issues`, `file_audit_logs`, `ai_usage_logs`, `sandbox_experiments`, `system_state`），完整覆盖多图库隔离、任务断点恢复、SHA-256 备份回滚审计和月度 AI 预算统计。

---

## 七、DeepSeek API 接入与独立 AI Provider 接口

- 建立抽象基类 `AIProvider`（`core/ai/base.py`），核心引擎不耦合特定大模型厂商。
- 实现 `DeepSeekProvider`（基于 `httpx` 调用 OpenAI 兼容 `/chat/completions` 接口）：
  - **确定性优先**：简单规则可识别图号绝不请求 AI。
  - **文本结构化优先**：仅传图框局部文本和块属性上下文；需视觉理解时才传裁剪后的局部图块。
  - **月度 10 美元预算硬控制**：`CostTracker` 实时累计本月 `ai_usage_logs`，超限即拦截为 `budget_blocked`。
  - **无无限重试 & 故障降级**：`max_retries <= 2`，密钥缺失或网络/服务故障时返回 `requires_human_review=True` 并保证本地流水线继续运行。

---

## 八、Skills 加载与管理机制

- 采用 **双端兼容标准**：
  1. 在工作区根目录 `.agents/skills.json` 注册 `{"entries": [{"path": "skills"}]}`，使 Antigravity Agent 原生自动发现并按需渐进式加载 `skills/` 下全部 5 个专业 Skills。
  2. 在应用核心引擎建立 `SkillsLoader`（`core/skills_loader.py`），对每个 Skill 校验 `SKILL.md` YAML Frontmatter (`name`, `description`)、`references/` 规范文档以及 `scripts/` 确定性执行脚本的完整性，确保“专业判断规则与机械执行程序分离”。
