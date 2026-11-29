---
name: library-audit
description: >-
  工程图库完整性交叉核对专业 Skill。负责执行 Excel 目录与实际图纸文件夹的三方核对、
  图号与图纸内容核对、缺失图纸识别、孤立文件识别、重复图号识别、错配检测、
  自动修复计划编制及修复后二次核对。
---

# library-audit（图库完整性核对）

本 Skill 保证“Excel 台账记录 — 图纸实际文件 — 图纸图面内容”三者之间 100% 一致，是达成“零错配”验收目标的核心质量关卡。

## 核对维度

1. **目录 vs 文件夹双向核对**：
   - `missing_file`（有账无图）：Excel 目录已登记但目标文件夹中找不到对应图号文件。
   - `orphan_file`（有图无账）：图纸目录存在实体文件，但 Excel 台账无登记。
2. **图号 vs 图纸内容核对**：
   - 文件名标注的图号必须与图纸标题栏抽取图号一致；不一致立即标记 `mismatch`。
3. **重复与版本冲突**：
   - 同图号关联多份实体文件或多条台账记录时标记 `duplicate_no`，核查版本号及 SHA-256 差异。
4. **修复计划与二次复核**：
   - 严禁未经备份和用户确认直接改写图库；生成结构化 `repair_plan` 并需用户授权。
   - 所有修复动作执行完毕后，**必须重新执行一遍完整核对**，确保残余异常数为 0。

## 规范文档与执行脚本

- 错配判定矩阵与修复动作分类：[audit_rules.md](./references/audit_rules.md)
- 确定性集合交叉比对脚本：[cross_check_catalog.py](./scripts/cross_check_catalog.py)

## 校验标准

- 核对报告必须给出 `matched`、`missing_files`、`orphan_files`、`duplicates`、`mismatches` 五项精确计数与明细清单。
- 二次核对若仍存在非零异常，禁止标记任务为完成。
