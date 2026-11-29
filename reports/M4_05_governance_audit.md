# M4-05 数据安全与治理最终核查

核查时间：2026-11-24T23:39+08:00（M4 起点），2026-11-25T00:33+08:00（测试期间复核）
核查方式：只读 SHA-256 / 治理锚点专用哈希（`governance.policy_loader.protected_anchor`）

## 1. 封版基线与当前状态

| 项目 | 值 | 结论 |
|---|---|---|
| 正式封版基线 `workspace_snapshot_sha256` | `d5bc97b4ca01f6a23ee023495a6b0afc6ba6dc26f0f0cb2c2b3107e361f99528` | 未被修改 |
| M4 起点工作区快照（preflight） | `98753d6624f7183b2b61f67802534c26bf9a611573e3cd87a97b770d9d704834` | 与 M3 交付后的真实工作区一致，含 M1/M2/M3 未 rebaseline 变更 |
| M4 独立起点清单 | `reports/assets/M4_start_manifest.json`，710 个文件，聚合 SHA-256 `0e87bab4702fdf650ce657fdf88a12dcaec9667ce80fc86ee33ed4017b840136` | 已建立 |
| `governance/policy.yaml` SHA-256 | `6c5fa1b0e97410187f7d89f2aec2b45e32b2a5b8814ca92fb390cf902be10073` | 与基线一致 |
| `governance/baseline_state.json` SHA-256 | `d64d63eacef539242eb17ba068aa80fc6b862774dec585aaab72266d86bf6b87` | 与 M3 end.json 一致 |
| Git 历史 | 0 次提交，`UNVERIFIABLE_NO_GIT_HISTORY` | 未虚构提交历史，采用 SHA-256 基线对比 |

## 2. 75 项治理锚点

`preflight_m4.json` 报告 `protected_files_count: 75`、`protected_mismatches: []`。
用 `protected_anchor()` 对基线中 75 项逐项复核：**75/75 匹配，0 处漂移**。

## 3. 生产数据库、WAL、SHM

| 文件 | SHA-256 | 与 M3 end.json 一致 |
|---|---|---|
| `database/guoxuan_library.db` | `5ef4a133af0a8a93536e2fbe8211a906cda7b99e462c408b60a296fa2de145ce` | 是 |
| `database/guoxuan_library.db-wal` | `e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855`（空文件） | 是 |
| `database/guoxuan_library.db-shm` | `fd4c9fda9cd3f9ae7c962b0ddf37232294d55580e1aa165aa06129b8549389eb` | 是 |

> 注：对 DB 直接用原始字节哈希会与基线的 `schema-v1:…` 锚点表示不同；必须用治理锚点函数比较，preflight 已通过。

## 4. 原始图纸、历史图片与事务资产

- `original_dataset/` 中 3 份 DWG、1 份 PDF、630 条总账 XLSX 的哈希已纳入 M4 起点清单，测试期间未变化。
- 历史 22 张暂存 PNG 与 12 个事务文件：M2 `governance.json` 记录 `staged_checked: 34`（22+12）、`protected_mismatches: []`；M3 `end.json` 记录 `unexpected_changes: []`。M4 起点清单与测试后清单对比显示这些受保护目录无任何文件变化。
- `golden_dataset/`、`production/`、`backups/` 全部纳入锚点，0 漂移。
- 全部入库测试使用 `tmp_path` 隔离 SQLite 与 Excel 副本，未触碰生产库、WAL、SHM。

## 5. 测试期间的真实变更（仅 3 处，均为授权范围）

| 文件 | 修改前 SHA-256 | 修改后 SHA-256 | 原因 |
|---|---|---|---|
| `tests/integration/test_group_admission_recovery.py` | `e8934f165fed5ede9f8661a80ea2b74f89bed6f2bf48f8032d618c19d547e8f2` | `e01e2b71cdad6d22c4178c1fc92a9edbc4c6f502958bebd674eff9f24f41d77a` | 测试夹具修复：为 `confirm_and_save()` 的"规则冲突确认"模态框增加异步 Yes 按钮驱动；不改动任何业务断言与安全门本身 |
| `tests/integration/test_ledger_editor_boundaries.py` | `0218173c4c31f065b4ad940d31544307ad910c22aa86ea908088f86789acdeb4` | `64c10672aea20592914d0e390ff46883b5447fd514c9748d1a3ac93a44bce189` | 同上，针对 M3 已知的改号入库模态框阻塞 |
| `reports/assets/M4_start_manifest.json` | 不存在 | 新建 | M4 验收起点 SHA-256 清单 |

无源码（`apps/`、`core/`、`modules/`）变更；无受保护资产变更；无策略/基线变更；无 rebaseline；未正式封版。

## 6. 回滚能力

- 两处测试文件修复均有修改前后 SHA-256 与本报告记录，可按同路径恢复备份字节。
- 备份位置：`sandbox/section_upgrade_m3/before/` 提供 M3 源码前态；M4 仅改测试夹具，不涉及源码回滚。
- 缓存清理：DWG 派生缓存位于隔离 `sandbox/m4_acceptance/work/`，可直接删除；OCR 缓存为进程内 LRU，进程退出即释放。
- 数据恢复边界：生产数据库与历史资产未被触碰，无需数据恢复。

## 7. 结论

**数据安全核查：PASS**。受保护资产与正式封版基线无任何未经授权变化。两处测试夹具修改属授权范围内的最小修复，已完整记录。

## 8. 重要风险提示（环境治理）

治理文件未变，但**运行环境相对 M3 发生实质漂移**：

| 组件 | M3 记录 / 声明要求 | 当前实测 |
|---|---|---|
| `rapidocr-onnxruntime` | M3 记录 1.4.4；`pyproject.toml` 与 `requirements.txt` 要求 `>=1.4.4` | **1.2.3**（默认 pip 源最新仅 1.2.3，1.4.4 不可获取） |
| `onnxruntime` | M3 记录 1.31.1 | **1.32.0** |
| OCR 模型 | PP-OCRv4（`ch_PP-OCRv4_det_infer.onnx` `d2a7720d…`，`_rec_` `48fc40f2…`） | PP-OCRv3（`3439588c…`，`897a3ede…`） |
| `ezdxf` | M3 记录 1.4.5 | **1.4.4** |

该漂移导致依赖声明不可满足，并已实测造成 2 项 OCR 置信度相关单元测试失败（见 `M4_01_full_regression.md`）。此项属于环境/部署问题，不通过修改源码或降低识别阈值解决。正式封版前必须解决依赖可获取性与运行环境固定化。
