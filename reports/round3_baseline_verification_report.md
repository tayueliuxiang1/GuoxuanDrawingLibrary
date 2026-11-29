# 第三轮真实生产资料接入与基线验证报告

## 一、只读执行安全声明与文件零篡改证明

- **原始资料区 (`original_dataset/`) 与基准库 (`golden_dataset/`) 哈希一致性校验**：**`PASS - 全部文件运行前后字节级 SHA-256 100% 未修改`**（共锁定 `53` 个只读基准文件）。
- **正式图库与正式 Excel 状态**：未对 `production/`、原始 Excel 或基准台账执行任何修改、删除、移动或自动修复写回。
- **沙箱与报告输出隔离**：所有 AutoCAD 2027 DXF 缓存与沙箱拆分结果仅落盘于 `sandbox/r3_baseline/`，验证报告仅输出至 `reports/`。累计耗时 `133.74s`。
- **DeepSeek API 费用统计**：`$0.0000` USD（本轮全部采用本地确定性规则 + RapidOCR + AutoCAD 2027 完成，0 次外部 API 调用）。

## 二、8 项必交产物索引

1. 真实资料盘点报告：`reports/dataset_inventory.csv`、`reports/dataset_inventory_report.md`
2. 不可变 SHA-256 基准清单：`reports/golden_sha256_manifest.json`
3. 真实图纸拆分与图号识别结果：`reports/real_drawings_recognition.json`
4. Excel 台账与基准差异解析结果：`reports/real_excel_analysis.json`
5. 四个来源映射关系：`reports/four_sources_mapping.json`
6. 三方一致性交叉核对报告：`reports/three_way_audit_report.json`、`reports/three_way_audit_report.md`
7. 真实异常清单：`reports/real_anomalies_report.json`
8. 真实数据基线验证总结报告：`reports/round3_baseline_verification_report.md`（本文件）

## 三、与验收基准（38 图纸 / 4 来源 / 630 记录）客观对比（绝不凑数）

- **总文件数**：扫描共 `53` 个文件（`original_dataset/` `6` 个，`golden_dataset/` `47` 个），不可读取/损坏 `0` 个。
- **图纸来源**：预期 `4` 个，实盘 `4` 个（`CN2337型材图.dwg`、`DJ2015型材（奇瑞）.dwg`、`DK2406其他型材会签图纸.pdf`、`Drawing1.dwg`）—— **完全一致**。
- **图纸数量**：4 个源文件内部共包含 **`38` 张原始工程图幅**（18+14+3+3=38）；经对 `CN2337型材图.dwg` 中重复出现的 2 个 `CN2337-09` 人工去重删除主排布区副本后，`golden_dataset/` 最终独立图纸文件数为 **`37` 份**（34 DWG + 3 PDF）。
- **Excel 记录数**：预期 `630` 条；实盘 `original_dataset/象铝挤压型材库.xlsx` 仅为空白模板（**0 条数据行**），`golden_dataset/象铝挤压型材库_已填充.xlsx` 含 **34 条记录**（对应 31 份新拆 DWG + 3 份会签 PDF）；外部总库其余约 ~600+ 条历史记录未导入工作区，仅在 `拆分文件对照报告.csv` 中体现为外部库行号 `51`~`628`。
- **契约文件说明**：为严格遵守只读保护政策，`golden_dataset/benchmark_contract.json` 维持原样未做篡改（其 `status` 字段仍保留 `AWAITING_REAL_DATASET_IMPORT` 供契约单测校验，实际生产资料物理导入状况以本轮盘点清单为准）。

## 四、真实图纸拆分与图号识别实测（AutoCAD 2027 + RapidOCR）

### A. 对 4 个原始来源直接在沙箱执行 `DrawingSplitPipeline` 拆分识别

- **自动识别拆分图幅总数**：**`38` / 38**（100% 拆出全部 38 张原始图幅，无一漏切或错切；含对无框 `Drawing1.dwg` 空间聚类拆出的 3 个零件单元）。
- **候选第一顺位精确命中人工标准图号数**：**`35` / 35**（38 张中扣除 3 份标题栏“图号”单元格确为空的 `DJ2332` 系列；`missed_unique_expected_codes = 0`，**漏识别 = 0，误识别 = 0**）。
- **全自动直接定稿 (`auto_confirmed`) 数量**：**`27`**（其余均按“宁缺毋滥”风控准则保持 `pending_review`：无框 `Drawing1` 3 份、旋转扫描件 `DK2406` 3 份、同批重复图号 `CN2337-09` 2 份、空白图号 `DJ2332` 3 份）。
- **图号冲突数**：`0`（成功过滤铝合金牌号 `AL6005-T6`/`6061-T6`、标准斜杠后缀 `GB/T1804-2000m`/`Q/SQRT1-172` 与项目前缀 `DK2406` 引起的伪冲突）。
- **无法识别（缺失图号）数**：`3`（均为确无内部图号的 `DJ2332前横梁型材`、`DJ2332后侧吊耳左型材`、`DJ2332后侧吊耳右型材`）。
- **源图重复图号单元数**：`2`（准确捕获 `CN2337-09` 一式两份）。

### B. 对 Golden 37 份独立标准图纸内部真实内容独立核查

- **AutoCAD 2027 实测打开验证**：Golden 34 份 DWG + Original 3 份 DWG 共 **37 份 DWG** 100% 通过 `accoreconsole.exe` 打开与 `DXFOUT` 导出验证（0 损坏），3 份 PDF 100% 通过 PyMuPDF + RapidOCR 验证。
- **独立图号第一顺位命中**：**`34` / 34**（扣除 3 份无内部图号 `DJ2332`；其中全自动确认 `28` 份，无框/扫描件待复核 6 份，**冲突 `0`，误识别 `0`，漏识别 `0`**）。

## 五、三方一致性与核心异常摘要

- **已填充表 (34条) vs 实际图纸 (37份) vs 内部内容**：图号命中 `34` 项，完全一致 `31` 项；有文件无新表记录 `3` 项（`DJ2319-01`、`XL-DJ2319-02`、`XL-DJ2319-03`，均已在外部库 `263~265` 行）；内容缺失图号 `3` 项（`DJ2332` x 3）。
- **前缀与材质历史库差异**：`XL-DJ2319-03`（图面）vs `DJ2319-03`（外部库 Row 265）；`JA-DJ1902A-12/13`（图面 `6063-T6`）vs 外部库 Row 65/66（`6063-T5`）。
- **合法特性未误报**：`AL6005-T6` 与 `6005-T6` 自动等价归一（外部 630 行总库对照共 14 项合法前缀别名）；`DK2406-01~03会签.pdf` 合法“会签”后缀自动识别归档；外部库 `cad+pdf` 双格式合法共存无误报。

## 六、暂停门禁（等待用户明确批准）

**本轮（第三轮）只读接入与基线验证已全部完成并已暂停。** 请审阅以上报告与异常清单；在收到您明确批准进入下一轮修复/写回指令前，系统**不会**对正式图库、正式 Excel 台账或 `original_dataset/` / `golden_dataset/` 执行任何写入操作。
