---
name: drawing-split
description: >-
  工程图纸智能拆分专业 Skill。用于处理 DWG 布局（Layout）拆分、CAD 模型空间多图框识别、
  DXF 拆分、PDF 页面拆分、PDF 多图框识别、跨页图纸判断、无图框处理、重复图号检测与作废图纸识别。
---

# drawing-split（图纸智能拆分）

本 Skill 负责将多来源、多图混合的 DWG / DXF / PDF 工程文件精确拆分为标准单张图纸单元，并保持原始输入文件绝对只读。

## 适用场景与拆分优先级

1. **DWG / DXF 图纸**：
   - 先通过 `autocad-automation` 检测布局（Layout）与模型空间（ModelSpace）图框分布。
   - 若每个独立图号对应一个 Layout，按 Layout 拆分；若 ModelSpace 内平铺多张图框，先进行图框边界聚类与坐标校验后按 WBLOCK 区域拆分。
2. **PDF 图纸**：
   - 先按物理页面统计，识别单页多图框、旋转页面与跨页延续表/附图。
   - 提取矢量文本块；扫描件或无文本层 PDF 才截取局部标题栏交由识别或人工确认。
3. **边界与异常场景**：
   - **跨页图纸**：识别“续表”“共 X 页 第 Y 页”等连续页标识，避免误拆为独立图号。
   - **无图框图纸**：无闭合标准图框时禁止硬切，标记为 `frameless_pending` 并保留整页/整文件上下文。
   - **重复图号与作废图纸**：发现“作废”“取消”“VOID”“作废章”或同图号多版本时全部登记，标注 `duplicate` / `void` 交由核对环节。

## 专业判断规则与执行脚本分离

- 图框判定、跨页与作废识别规则见：[split_decision_rules.md](./references/split_decision_rules.md)
- 图号标准化与查重工具：[inspect_split_candidates.py](./scripts/inspect_split_candidates.py)
- 统一拆分调度引擎：`modules/drawing_split_engine.py`（`DrawingSplitPipeline`，协调 `DwgSplitter`、`DxfSplitter`、`PdfSplitter` 与 `resolve_drawing_identity`）

## 执行与校验要求

1. 执行前核查源文件路径不在直接覆盖目标中。
2. 拆分输出文件必须记录来源文件 SHA-256、来源页码/布局名及边界坐标证据。
3. 严禁因未识别图号而丢弃页面或猜测编号。
