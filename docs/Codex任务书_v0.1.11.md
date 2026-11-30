# Codex 任务书：v0.1.11 出包（含版本号与两处小修）

> 交给 Codex 直接执行。目标：把当前工作区的加固改动落成一次**干净、可追溯**的 v0.1.11 构建，
> 产出安装包 + 校验证据，**不发布**。真机验收由人工完成，验收通过后才允许建 Release。

---

## 0. 起点状态（执行前先确认）

```bash
cd /c/Users/Administrator/Desktop/GuoxuanDrawingLibrary
git log --oneline -1        # 应为 0e4cc6a
git status --short
```

应看到 **10 个已修改 + 3 个未跟踪**：

```
 M apps/desktop/views/main_window.py
 M docs/打包发布工作流.md
 M modules/env_probe.py
 M tests/unit/test_brand_assets.py
 M tests/unit/test_installer_three_fixes.py
 M tools/dev/api_push.py
 M tools/dev/make_release.py
 M tools/packaging/GuoxuanDrawingLibrary.spec
 M tools/packaging/entry_point.py
 M tools/packaging/setup.iss
?? docs/真机验收清单_安装升级卸载.md
?? docs/Codex任务书_v0.1.11.md      <- 本文件自身，允许出现在清单里
?? reports/packaging_audit_20261130.md
```

**唯一允许的例外**：`??` 里出现本任务书或验收清单，属正常，不要因此阻断。
除此以外对不上就**停下**，先报告差异，不要开始改。

另：`reports/build_v0111.md`（执行报告）**不属于 S0 范围**，见第 10 节——它在 S7 才随结果一起入库。

---

## 1. 执行边界

**可以改**（且仅限这些）：

- `core/__init__.py`（版本号）
- `tools/packaging/setup.iss`（版本号、产物目录、删除 1 处无效判断）
- `tools/packaging/GuoxuanDrawingLibrary.spec`（COLLECT 目录名）
- `tools/packaging/env_probe_tool.spec`（COLLECT 目录名）
- `docs/打包发布工作流.md`（Inno 版本号）
- `tests/unit/test_autocad_compatibility_check.py`（1 处过期断言）
- `reports/` 下新建报告

**禁止**：

- 改 `modules/ledger_admission.py`、`core/*`、`apps/*` 的任何业务逻辑
- 改 `setup.iss` 的 `AppId` / `Excludes` / `UninstallLogMode` / `PrepareToInstall` 逻辑
- 运行 `tools/dev/make_release.py`（**不许建 Release**）
- 运行任何安装包、卸载程序、`msiexec`
- 删除 `dist/` 下任何旧目录、删除 `installer/` 下旧安装包
- `git commit --amend`、`git push --force`
- 触碰 `database/guoxuan_library.db`（正式库只读）

---

## 2. S0 提交现有加固改动（原样，不改内容）

```bash
# 报告文件存在时排除掉，它留到 S7 再入库
git add -A -- . ':!reports/build_v0111.md'
git commit -m "Harden installer data safety, packaging checks, and release flow"
```

一条 commit 装下现状即可。提交信息要列到：库排除与卸载日志模式、缺库拦截、OCR 三模型哈希、
探测器"尚未核验"、主窗版本统一、发布草稿化、API 推送树校验。

**范围说明**：

- 三份文档（`reports/packaging_audit_20261130.md` 审计报告、
  `docs/真机验收清单_安装升级卸载.md`、`docs/Codex任务书_v0.1.11.md`）**一起进 S0**。
  它们是本轮加固的输入与判据，必须和代码同版本入库，否则以后没人知道当时依据什么改的。
- `reports/build_v0111.md` **不进 S0**：它描述的是本次构建结果，S7 才齐。

**验收**：`git status --short` 为空（`reports/build_v0111.md` 若已存在则仍为 `??`，属正常）。

---

## 3. S1 版本号 0.1.10 → 0.1.11（5 处，必须全部同步）

| 文件 | 行 | 现值 | 改为 |
|---|---|---|---|
| `core/__init__.py` | 3 | `__version__ = "0.1.10"` | `"0.1.11"` |
| `tools/packaging/setup.iss` | 13 | `#define MyAppVersion "0.1.10"` | `"0.1.11"` |
| `tools/packaging/setup.iss` | 18 | `dist\GuoxuanDrawingLibrary_v122` | `..._v123` |
| `tools/packaging/setup.iss` | 21 | `dist\env_probe_tool_rel4` | `..._rel5` |
| `tools/packaging/GuoxuanDrawingLibrary.spec` | 181 | `name="GuoxuanDrawingLibrary_v122"` | `_v123` |
| `tools/packaging/env_probe_tool.spec` | 69 | `name="env_probe_tool_rel4"` | `_rel5` |

> 探测器必须重建：`modules/env_probe.py` 本轮改过，`rel4` 里装的是旧文案。
> 注意 `setup.iss` 的 `#define` 被 `#ifndef` 包着，`tests/unit/test_brand_assets.py` 的正则仍能匹配，不要动这个结构。

**验收**：

```bash
./.venv/Scripts/python.exe -m pytest tests/unit/test_brand_assets.py -q
```

必须全绿（含 `test_version_consistent_between_code_and_installer`、
`test_installer_sources_match_both_collect_directories`）。

---

## 4. S2 两处小修

1. `tools/packaging/setup.iss:110` —— 删掉 `DirExists(DatabasePath) or`。
   理由：`DatabasePath` 是文件路径，对它判目录恒为假，纯噪声。
   **保留**后三个判断（`.section-cache`、`.admission-journal`、`-wal/-shm/-journal`），
   这些在真实运行目录里确实存在（已在隔离启动产物中确认）。
2. `docs/打包发布工作流.md:22` 与 `:103` —— `Inno Setup 6.7.0` 改为 `6.7.3`（实测编译器版本）。

---

## 5. S3 修正过期断言（让测试回到全绿基线）

`tests/unit/test_autocad_compatibility_check.py:139`：

```python
assert "检测到 AutoCAD 2024" in text
```

改为断言界面实际文案：

```python
assert "已就绪；版本 AutoCAD 2024" in text
```

依据：`modules/env_probe.py` 的版本告警文案在 v0.1.7（b52a4fe）已改为「本机是 AutoCAD X，
验证基准是 AutoCAD Y」，测试没跟着改，所以这条从 v0.1.7 起一直是红的。**不要**为了让它过而改实现。

**验收**：

```bash
./.venv/Scripts/python.exe -m pytest tests/unit -q
```

期望 **29 passed, 0 failed**。若仍有失败，停下报告，不许删测试、不许 `-k` 跳过。

---

## 6. S4 重建两个产物（必须后台跑）

```bash
# 主程序，约 4 分钟
./.venv/Scripts/python.exe -m PyInstaller --noconfirm tools/packaging/GuoxuanDrawingLibrary.spec \
  > sandbox/_build_v123.log 2>&1

# 探测器，约 1~2 分钟
./.venv/Scripts/python.exe -m PyInstaller --noconfirm tools/packaging/env_probe_tool.spec \
  > sandbox/_probe_build_rel5.log 2>&1
```

不要用 120s 前台超时（本机曾两次被 kill）。**验收**：两份日志都含 `Build complete!`，
且 `dist/GuoxuanDrawingLibrary_v123/GuoxuanDrawingLibrary.exe`、
`dist/env_probe_tool_rel5/env_probe_tool.exe` 存在。

---

## 7. S5 产物校验（缺一不可，证据贴进报告）

```bash
D=dist/GuoxuanDrawingLibrary_v123

# ① OCR 三个模型：与锁定清单逐字节比对
sha256sum $D/_internal/rapidocr_onnxruntime/models/*.onnx
grep "sha256:" requirements.lock.txt

# ② 引擎数据在
ls $D/_internal/rapidocr_onnxruntime/config.yaml

# ③ 空库随包存在
ls $D/_internal/database/guoxuan_library.db

# ④ 体积
du -sh $D      # 正常 470~485 MB
```

**期望哈希**（三个都必须一一对上）：

```
ch_PP-OCRv4_det_infer.onnx          d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9
ch_PP-OCRv4_rec_infer.onnx          48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b
ch_ppocr_mobile_v2.0_cls_infer.onnx e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c
```

**图标逐字节 7/7**：用 `docs/打包发布工作流.md` 第 3 节里那段 `struct` 脚本，对比
`apps/desktop/assets/app.ico` 与 `$D/GuoxuanDrawingLibrary.exe`，必须 7/7 命中（不是"看起来像"）。

---

## 8. S6 编译安装包

```bash
"$LOCALAPPDATA/Programs/Inno Setup 6/ISCC.exe" tools/packaging/setup.iss \
  > sandbox/_iscc_v0111.log 2>&1
```

约 2 分 15 秒。**三条验收**：

1. 日志含 `Successful compile`，产物为 `installer/GuoxuanDrawingLibrary_Setup_v0.1.11.exe`。
2. **`guoxuan_library.db` 在日志里只出现 1 次 `Compressing`**（说明通配条目已排除、只剩空库安装条目）。
   命令：`grep -c "Compressing.*guoxuan_library.db" sandbox/_iscc_v0111.log` → 必须输出 `1`。
3. 产物 186~190 MB；`sha256sum` 写入 `reports/v0111_sha256.txt`。

---

## 9. S7 提交 + 推送（不发布）

```bash
git add -A
git commit -m "Bump to v0.1.11 and fix stale probes in packaging checks"
./.venv/Scripts/python.exe tools/dev/api_push.py
```

**验收**：输出含「远端 main 已更新」，且**没有** `不一致` / `无法安全处理` 字样。
若 api_push 报树不一致，停下报告——不要重试、不要 force push。

**到此为止。不要运行 `make_release.py`。**

---

## 10. 交付报告 `reports/build_v0111.md`

该文件可能已存在（S0 阻断时写的那份）。**追加，不要覆盖**：保留开头的执行过程记录
（尤其"S0 起点检查未通过 → 已停止"这段），在其后补上完整结果，让读者能看到
"先挡了一次、确认范围后才继续"的完整链路。

只改两处：把首行状态 `**状态：S0 起点检查未通过。**` 改为最终状态
（例如 `**状态：构建完成，待真机验收。**`，并注明"首次执行曾在 S0 阻断，确认提交范围后继续"）；
其余过程描述原样保留。

必须包含：

| 项 | 内容 |
|---|---|
| 起点/终点 commit | `0e4cc6a` → 新 HEAD |
| 测试 | 命令 + 计数（期望 29 passed） |
| 主程序产物 | 路径 / 体积 / `Build complete!` 所在日志行 |
| 探测器产物 | 同上 |
| OCR 三哈希 | 实际值 vs 锁定值，逐行标注 ✅/❌ |
| 图标 | 7/7 命中证据 |
| 安装包 | 路径 / 体积 / SHA-256 / `Compressing` 计数 |
| 推送 | api_push 关键输出行 |
| **未做** | 未安装、未卸载、未发布、未动正式库 |

报告末尾固定写一行：

```
RELEASE: HOLD —— 等待文档 docs/真机验收清单_安装升级卸载.md 的 A/C/E 三项人工验收通过
```

---

## 11. 失败处理

| 情况 | 处理 |
|---|---|
| 测试出现新失败 | 停，报告失败项与堆栈；不许改实现去凑测试 |
| 三个模型哈希任一不符 | 停，报告实际值与 `requirements.lock.txt` 差异；不要换模型 |
| `Compressing` 计数 = 2 | 停，说明 `Excludes` 失效，把该行日志贴出来 |
| ISCC 报语法错误 | 检查是否在 Pascal 注释里写了花括号常量；改 `//` 注释 |
| api_push 树不一致 | 停，报告 diff 的 A/M/D 清单，不要 force |

---

## 附：给 Codex 的一句话提示词

```
按 docs/Codex任务书_v0.1.11.md 执行 S0~S7。只改文档里列出的 6 个文件位置，
不碰业务逻辑、不安装、不发布、不动正式库。每步按文档写的验收命令自检，
失败就停并报告，最后按第 10 节格式产出 reports/build_v0111.md。
```
