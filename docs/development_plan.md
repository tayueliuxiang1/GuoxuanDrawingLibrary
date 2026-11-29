# 研发路线规划

## 第一轮（已完成）：项目初始化、技术研究与基础架构建设
- 环境实测与技术选型验证报告
- 全套目录结构与隔离保护体系
- 5 个专业 Skills 骨架、规范与可执行脚手架脚本
- Core Engine 核心基础模块与 PySide6 桌面框架
- 自动化测试基线验证（18 项通过）

## 第二轮（已完成）：DWG / DXF / PDF 智能拆分、图号识别与审核工作台
1. 打通 `autocad-automation`：`AcCoreConsoleRunner` 安全沙箱执行、`(dictsearch (namedobjdict) "ACAD_LAYOUT")` 枚举布局、`_.LAYOUT _D` 多布局无损拆分、Python 计算句柄 + `(handent)` + `_.-WBLOCK` ModelSpace 多图框实体级拆分、XREF/字体诊断及特殊中文路径隔离中转。
2. 落地 DXF 与 PDF 拆分引擎：`DxfSplitter`（`ezdxf` 多图框无损过滤保存）与 `PdfSplitter`（`PyMuPDF` 矢量裁切 + 跨页归并 + 非图纸过滤 + `RapidOCR`/`OpenCV` 扫描件 OCR）。
3. 建成多来源图号识别与证据追踪：`drawing_identity.py`、`split_exporter.py` 与 `DrawingSplitPipeline`，实现多源加权裁决、DeepSeek 冲突辅助反编造拦截、重复图号防覆盖、失败样本自动归档 `sandbox/failure_cases/` 及 5 类标准化导出。
4. 升级图纸审核工作台（`ReviewPage`）：缩略图清单、异常分类筛选、`QGraphicsView` 缩放平移及图框/标题栏 ROI 叠加框、多候选证据双击采纳、人工改号与批量安全确认、SQLite `review_history` 审核历史追溯。

## 第三轮（待开展）：图库核对、Excel COM 保真写回与真实生产案例验收
1. 导入真实生产案例（38 张图纸、4 个来源、630 条记录）至只读受保护区并生成初始 SHA-256 基准锁（若仍未导入则在导入后执行独立实测对照）。
2. 实现 `library-audit`：Excel 目录、图纸内容、实际文件夹三方交叉核对、修复计划与修复后二次复核闭环。
3. 实现 `excel-file-match`：基于 Excel COM 处理 `.xls` 与 `.xlsx`，实现多模板表头自动映射、保留既有图片/公式/样式新增行与截面图片精准锚定插入。
4. 在真实 38/4/630 数据集上跑通全链路回归，与人工确认结果独立比对实现 **0 错配**。
