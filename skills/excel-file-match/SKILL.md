---
name: excel-file-match
description: >-
  Excel 图纸目录智能匹配与保真写回专业 Skill。用于识别不同图库的 Excel 模板结构与表头字段、
  执行图号匹配、新增缺失记录、插入图纸截面图片，同时在 .xls 与 .xlsx 中完整保留原始格式、
  工作表结构、既有图片和公式。
---

# excel-file-match（Excel 与图纸文件匹配）

本 Skill 专门解决工程图库 Excel 目录表结构多样、格式复杂以及旧版 `.xls` 与新版 `.xlsx` 并存时的保真更新难题。

## 引擎选型铁律（已实测验证）

- **正式写回与图片插入（`.xls` 与 `.xlsx` 通用）**：**必须使用 Microsoft Excel COM (`win32com.client.DispatchEx('Excel.Application')`)**。原因：`openpyxl` 回存含现有图片/矢量图形/复杂格式的 `.xlsx` 时存在丢失图形风险，且不支持 `.xls`；而 Excel 16.0 COM 实测可 100% 保留原有工作表结构、公式、样式和既有嵌图，并精准插入截面图。
- **纯只读扫描表头与目录**：可使用 `openpyxl` (`.xlsx`) 与 `xlrd` (`.xls`) 高速读取元数据。

## 核心能力流程

1. **模板与表头识别**：扫描前 15 行定位表头，自动映射图号列、图名列、版本列、截面图列及备注列（支持合并表头与别名词典）。
2. **图号精准匹配与新增记录**：优先使用标准化图号匹配已有行；仅在核对计划获批后按模板末端样式克隆行并填入新增记录。
3. **截面图片插入**：根据目标单元格 `Left / Top / Width / Height` 按比例缩放后通过 COM `Shapes.AddPicture` 精准锚定嵌入单元格内，不遮挡相邻列。
4. **修改前备份与保护**：任何写入动作必须先由 `BackupManager` 备份原工作簿并校验 SHA-256，绝对禁止直接覆盖 `original_dataset/` 内文件。

## 规范文档与工具脚本

- Excel 模板映射与 COM 保真规范：[excel_preservation_rules.md](./references/excel_preservation_rules.md)
- 表头探测与字段映射辅助脚本：[detect_excel_headers.py](./scripts/detect_excel_headers.py)
