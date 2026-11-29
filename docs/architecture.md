# 系统架构设计说明

## 分层架构

1. **应用展现层 (`apps/desktop/`)**：基于 PySide6 (Qt 6) 浅色现代桌面工作台，通过 `AppContext` 调用核心引擎，异步线程执行耗时 CAD/Excel COM 任务。
2. **核心引擎层 (`core/`)**：无 UI 强耦合的 Python 基础内核，包含配置管理、SQLite 数据层、任务状态机、结构化日志、SHA-256 校验、只读与备份回滚守卫、独立 AI Provider 接口、Skills 加载器与 Sandbox 治理管理器。
3. **领域适配层 (`modules/`)**：封装 AutoCAD 2027 (`accoreconsole.exe` + AutoLISP + COM)、Microsoft Excel COM (`.xls`/`.xlsx` 保真写回) 与 `openpyxl`/`xlrd` 只读解析、`ezdxf` 矢量解析、`PyMuPDF`/`pdfplumber`/`RapidOCR`/`OpenCV` PDF 拆图与 OCR 解析、多来源图号识别与标准化导出引擎以及 Golden 验收基准校验器。
4. **专业知识层 (`skills/`)**：通过 `.agents/skills.json` 向 Antigravity 暴露，并由核心引擎 `SkillsLoader` 统一索引的 5 大专业 Skills。
5. **数据与隔离区**：`original_dataset/`（只读）、`golden_dataset/`（受保护验收标准）、`sandbox/`（自主实验区）、`production/`（受控发布区）、`backups/`（写前备份与回滚）。
