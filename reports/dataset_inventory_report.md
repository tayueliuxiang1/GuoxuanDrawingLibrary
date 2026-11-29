# 真实生产资料盘点与 Golden Dataset 基准核查报告

## 一、总体统计

- **扫描总文件数**：`53` 个（`original_dataset`: `6` 个，`golden_dataset`: `47` 个）
- **原始源图纸文件数**：`4` 个
- **Golden 最终拆分图纸文件数**：`37` 个（{'DWG': 34, 'PDF': 3}）
- **Excel 工作簿数**：`2` 个
- **二进制 SHA-256 完全重复文件组**：`0` 组
- **不可读取/损坏文件数**：`0` 个

## 二、各格式文件数量分布

| 格式 | 合计 | `original_dataset` | `golden_dataset` |
| :--- | ---: | ---: | ---: |
| `CSV` | 6 | 0 | 6 |
| `DWG` | 37 | 3 | 34 |
| `JSON` | 2 | 0 | 2 |
| `MD` | 2 | 1 | 1 |
| `PDF` | 4 | 1 | 3 |
| `XLSX` | 2 | 1 | 1 |

## 三、文件夹层级统计

### `original_dataset/`（最大嵌套深度: 0）
- `original_dataset/`（深度 `0`，直接文件 `6` 个）
### `golden_dataset/`（最大嵌套深度: 1）
- `golden_dataset/`（深度 `0`，直接文件 `7` 个）
- `golden_dataset/DJ2319拆分/`（深度 `1`，直接文件 `4` 个）
- `golden_dataset/DK2406会签拆分/`（深度 `1`，直接文件 `4` 个）
- `golden_dataset/拆分结果/`（深度 `1`，直接文件 `32` 个）

## 四、四个来源与资产归属统计

### 来源1: CN2337型材图.dwg（含 CN2337/CN2333/DJ2332） (`source_1_CN2337`)
- **原始输入 (1)**：`original_dataset/CN2337型材图.dwg`
- **Golden 最终拆分图纸 (17)**：共 `17` 份（示例：`golden_dataset/拆分结果/CN2333-01.dwg, golden_dataset/拆分结果/CN2337-01.dwg, golden_dataset/拆分结果/CN2337-02.dwg, golden_dataset/拆分结果/CN2337-03.dwg, golden_dataset/拆分结果/CN2337-04.dwg`...）
### 来源2: DJ2015型材（奇瑞）.dwg（含 XL-DJ2015/JA-DJ1902A） (`source_2_DJ2015`)
- **原始输入 (1)**：`original_dataset/DJ2015型材（奇瑞）.dwg`
- **Golden 最终拆分图纸 (14)**：共 `14` 份（示例：`golden_dataset/拆分结果/JA-DJ1902A-12.dwg, golden_dataset/拆分结果/JA-DJ1902A-13.dwg, golden_dataset/拆分结果/XL-DJ2015-01.dwg, golden_dataset/拆分结果/XL-DJ2015-02.dwg, golden_dataset/拆分结果/XL-DJ2015-03.dwg`...）
### 来源3: DK2406其他型材会签图纸.pdf（扫描会签件 3 页） (`source_3_DK2406`)
- **原始输入 (1)**：`original_dataset/DK2406其他型材会签图纸.pdf`
- **Golden 最终拆分图纸 (3)**：共 `3` 份（示例：`golden_dataset/DK2406会签拆分/DK2406-01会签.pdf, golden_dataset/DK2406会签拆分/DK2406-02会签.pdf, golden_dataset/DK2406会签拆分/DK2406-03会签.pdf`...）
- **Golden 辅助清单/报告 (1)**：`golden_dataset/DK2406会签拆分/拆分清单.csv`
### 来源4: Drawing1.dwg（无框图，含 DJ2319-01/XL-DJ2319-02/03） (`source_4_Drawing1_DJ2319`)
- **原始输入 (1)**：`original_dataset/Drawing1.dwg`
- **Golden 最终拆分图纸 (3)**：共 `3` 份（示例：`golden_dataset/DJ2319拆分/DJ2319-01.dwg, golden_dataset/DJ2319拆分/XL-DJ2319-02.dwg, golden_dataset/DJ2319拆分/XL-DJ2319-03.dwg`...）
- **Golden 辅助清单/报告 (1)**：`golden_dataset/DJ2319拆分/拆分清单.csv`
### 配套 Excel 台账工作簿 (`catalog_excel`)
- **原始输入 (1)**：`original_dataset/象铝挤压型材库.xlsx`
- **其他说明/契约文件 (1)**：`golden_dataset/象铝挤压型材库_已填充.xlsx`
### 跨来源汇总对照/对账报告 (`cross_source_report`)
- **Golden 辅助清单/报告 (5)**：`golden_dataset/库目录对账报告.csv, golden_dataset/拆分文件对照报告.csv, golden_dataset/拆分清单.json, golden_dataset/拆分结果/拆分清单.csv, golden_dataset/象铝挤压型材库_待补清单.csv`
### 目录说明与基准契约文件 (`workspace_meta`)
- **其他说明/契约文件 (3)**：`original_dataset/README.md, golden_dataset/benchmark_contract.json, golden_dataset/README.md`

## 五、Excel 工作簿与工作表清单

| 相对路径 | 所属分区 | 工作表 | 最大行×列 | SHA-256 前16位 |
| :--- | :--- | :--- | :--- | :--- |
| `original_dataset/象铝挤压型材库.xlsx` | `original_dataset` | `Sheet1(12x15)` | `12x15` | `0c3f4922e1ec9b4b` |
| `golden_dataset/象铝挤压型材库_已填充.xlsx` | `golden_dataset` | `Sheet1(36x15)` | `36x15` | `3ff34e7d789dac1f` |

## 六、与预期基线（38 图纸 / 4 来源 / 630 记录）客观对照差异

- **来源数量**：预期 `4` 个，实盘 `4` 个原始输入源文件（**完全一致**）。
- **图纸数量**：预期 `38` 张，实盘 4 个源文件中原始图幅为 `38` 个（18+14+3+3），但因 `CN2337型材图.dwg` 中存在 `2` 个 `CN2337-09`（主排布区+新增区），经人工去重保留新增区版后，Golden 最终图纸文件夹内实存 **`37` 张独立图纸**（`拆分结果/` 31 DWG + `DJ2319拆分/` 3 DWG + `DK2406会签拆分/` 3 PDF = 37）。
- **图库记录数**：预期 `630` 条，实盘 `original_dataset/象铝挤压型材库.xlsx` 仅为空白模板（**0 条数据行**），`golden_dataset/象铝挤压型材库_已填充.xlsx` 含 **34 条新填记录**（不含已在外部总库中的 3 条 `DJ2319`）；而 `golden_dataset/拆分文件对照报告.csv` 记录了对应外部工厂主台账行号（`51`~`628`），说明 630 条完整历史总台账仍位于外部生产环境，尚未随本次工作区文件一并导入。
- **损坏文件检测**：全部文件均可正常打开读取（0 损坏）
