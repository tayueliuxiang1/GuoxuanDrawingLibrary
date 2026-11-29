# 国轩图库管理系统（Guoxuan Drawing Library Management System）

专业的工程图纸智能拆分、识别、核对、归档与图库维护 Windows 桌面工作台。

## 当前阶段

- **第一轮（已完成）：项目初始化与基础架构建设**
  - 环境检查与技术选型验证、工程化目录结构与隔离保护机制
  - 五个核心专业 Skills（位于 `skills/`，通过 `.agents/skills.json` 注册）
  - Core Engine 基础核心层与 PySide6 浅色主题桌面工作台基座

- **第二轮（已完成）：DWG / DXF / PDF 智能拆分、图号识别与审核工作台**
  - DWG 拆分引擎（`modules/dwg_splitter.py` + `modules/autocad_bridge.py`：真实 AutoCAD 2027 `accoreconsole.exe` Layout 无损拆分与 `_.-WBLOCK` 实体级多图框拆分）
  - DXF 拆分引擎（`modules/dxf_splitter.py` + `modules/cad_parser.py`：基于 `ezdxf` 的多图框、属性块与图层完整保留拆分）
  - PDF 拆分引擎（`modules/pdf_splitter.py` + `modules/pdf_parser.py` + `modules/ocr_engine.py`：PyMuPDF 矢量裁剪、多页合并、非图纸过滤与 RapidOCR 扫描件识别）
  - 多来源图号识别与证据追踪（`modules/drawing_identity.py` + `modules/split_exporter.py` + `modules/drawing_split_engine.py`：DeepSeek 冲突辅助反编造拦截、防覆盖查重与 5 类标准产物导出）
  - PySide6 图纸审核工作台（`apps/desktop/views/review_page.py`：缩略图、缩放平移、图框/ROI 叠加、候选证据采纳、异常筛选、人工改号/批量确认与 `review_history`）

## 快速启动

```powershell
# 1. 运行测试
.venv\Scripts\python.exe -m pytest

# 2. 启动桌面端 GUI
.venv\Scripts\python.exe -m apps.desktop.main
```

## 目录规范

请参见 [docs/architecture.md](docs/architecture.md) 与 [docs/safety_rules.md](docs/safety_rules.md)。
