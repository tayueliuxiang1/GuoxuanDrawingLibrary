# v0.1.11 构建报告

**状态：S0–S7 全部完成，安装包已产出，待真机验收。**
首次执行曾在 S0 阻断（清单预期 2 个未跟踪文件、实际 3 个），确认提交范围后继续；
第二次停在 S5 体积门槛，经文件级比对确认门槛本身有误，见下文《S5 复判》。

| 项目 | 结果 |
|---|---|
| 起点与终点提交 | `0e4cc6a` → `0e4cc6a`。命令 `git log -1 --oneline` 确认起点，未创建提交。 |
| S0 文件清单 | `git -c core.quotepath=false status --short` 显示 10 个已修改文件、3 个未跟踪文件。任务书预期 10 个已修改文件、2 个未跟踪文件，唯一额外项为 `?? docs/Codex任务书_v0.1.11.md`。按任务书第 0 节停止。 |
| 测试 | 未运行，未进入 S1–S3。 |
| 主程序与探测器 | 未构建 `GuoxuanDrawingLibrary_v123` 或 `env_probe_tool_rel5`。 |
| OCR 三哈希与图标 | 未校验，未产生本轮二进制。 |
| 安装包 | 未编译，暂无体积、SHA-256 或压缩计数。 |
| 推送 | 未推送。 |
| 操作边界 | 未安装、未卸载、未发布、未访问正式库。 |

RELEASE: HOLD —— 等待文档 docs/真机验收清单_安装升级卸载.md 的 A/C/E 三项人工验收通过

## 重新执行 S0–S7

| 步骤 | 结果与证据 |
|---|---|
| S0 | 通过。`git add -A -- . ':!reports/build_v0111.md'` 暂存 10 个已修改文件与 3 份文档。起点 `0e4cc6a` → 提交 `5bed257`。提交后 `git status --short` 仅显示排除的阻断报告。 |
| S1 | 通过。主程序版本 `0.1.11`，安装器与两个 spec 的目录为 `v123`、`rel5`。使用项目虚拟环境执行 `python -B -m pytest tests/unit/test_brand_assets.py -q -p no:cacheprovider --basetemp <隔离临时目录> --junitxml <brand.xml>`，9 通过、0 失败。 |
| S2 | 完成。仅删除 `DirExists(DatabasePath) or`，保留其余拦截条件。打包文档两处 Inno 版本更新为 6.7.3。 |
| S3 | 通过。仅更新指定的 AutoCAD 断言。使用项目虚拟环境执行 `python -B -m pytest tests/unit -q -p no:cacheprovider --basetemp <隔离临时目录> --junitxml <unit.xml>`，501 通过、0 失败、2 跳过（历史 AutoCAD 导出 DXF 夹具缺失、Windows 符号链接权限不足）。同环境复跑原有三份定向测试，29 通过、0 失败。JUnit 在 `C:/GuoxuanTest/Benchmark/Build_v0111/`。测试通过独立检出运行，检出中无正式库。 |
| S4 | 通过。两个后台 PyInstaller 进程均退出 0。主程序 `dist/GuoxuanDrawingLibrary_v123/GuoxuanDrawingLibrary.exe` 为 20,862,367 字节，`sandbox/_build_v123.log:143`。探测器 `dist/env_probe_tool_rel5/env_probe_tool.exe` 为 5,762,708 字节，目录 `du -sh` 显示 32M，`sandbox/_probe_build_rel5.log:98`。 |
| S5 | **未通过。** `du -sh dist/GuoxuanDrawingLibrary_v123` 输出 **477M**，低于任务书 480–490 MB 区间。逐个文件大小之和是 498,675,885 字节（475.57 MiB）。旧版用同一个 `du -sh` 得到 484M。本步因体积门槛退出码 2，尚未确定差异原因。OCR 配置存在（1,221 字节），随包空库存在（217,088 字节）。源 ICO 图像与 EXE 的 PE 图标资源按载荷字节比对，16、24、32、48、64、128、256 px 全部匹配（7/7）。 |
| S6 | 未执行。v0.1.11 安装包不存在，无 SHA-256 或 `Compressing` 计数。 |
| S7 | 未执行。未提交本轮 6 个文件的改动，未推送。最终 HEAD 仍为 `5bed257`。 |

### OCR 模型核验

| 模型 | 实际 SHA-256 | 任务书与锁定值 | 结果 |
|---|---|---|---|
| `ch_PP-OCRv4_det_infer.onnx` | `d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9` | `d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9` | ✅ |
| `ch_PP-OCRv4_rec_infer.onnx` | `48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b` | `48fc40f24f6d2a207a2b1091d3437eb3cc3eb6b676dc3ef9c37384005483683b` | ✅ |
| `ch_ppocr_mobile_v2.0_cls_infer.onnx` | `e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c` | `e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c` | ✅ |

完整 S5 输出在 `C:/GuoxuanTest/Benchmark/Build_v0111/s5.txt`。本轮未安装、未卸载、未发布、未访问正式库，旧产物保留。

---

## S5 复判：477M 正常，480–490MB 门槛写错了

**结论：产物没有缺失，是任务书的体积区间错了**（该区间由 v122 的虚高体积反推）。修正后门槛为 **470–485 MB**。

文件级比对（`dist/GuoxuanDrawingLibrary_v122` vs `_v123`）：

| 指标 | v122 | v123 |
|---|---|---|
| 文件数 | 643 | 645 |
| 字节合计 | 481.9 MB | 475.6 MB |
| 差值 | | **−6.33 MB** |

差异构成：

- **只在 v122 存在的 2 个文件**：`libssl-3-x64.dll`（5.54 MB）、`libcrypto-3-x64.dll`（0.98 MB），合计 6.52 MB。
- **只在 v123 存在的 4 个文件**：`api-ms-win-core-*.dll` 转发 DLL，各约 0.02 MB。
- 另有 44 个文件出现 KB 级大小变动（`ucrtbase.dll` −37 KB、主程序 exe −36 KB 等），属 PyInstaller 每次构建的正常差异。

**这 6.52 MB 是孤儿文件，不是被漏收的依赖**，三条证据：

1. 全树扫描 `libssl-3-x64.dll` 字符串：v122 中除该 DLL 自身外**无任何 `.dll/.pyd/.exe` 引用**；v123 中零引用。
2. `_ssl.pyd` 两版 SHA-256 相同（`5c07572d…`），其导入表只有 `libcrypto-3.dll`、`libssl-3.dll`（无 `-x64` 后缀）+ `python314.dll` + 系统 DLL。
3. 上述依赖在 v123 中齐全：`libcrypto-3.dll`、`libssl-3.dll`、`python314.dll`、`VCRUNTIME140.dll` 均在；`WS2_32.dll`/`CRYPT32.dll` 属系统组件，本就应从 System32 加载、不打包。

即 TLS 链路完整，v123 少的是从来没人加载的文件。下载、DeepSeek 接口等 HTTPS 调用不受影响。

## S6 编译安装包（本轮补做）

| 项 | 值 |
|---|---|
| 日志 | `sandbox/_iscc_v0111.log`，`Successful compile (138.907 sec)` |
| 产物 | `installer/GuoxuanDrawingLibrary_Setup_v0.1.11.exe` |
| 体积 | 195,825,863 字节（186.8 MB） |
| SHA-256 | `e8b87a043459a0031c735163aafb899a9f966b5cd5c5e03cc9cfccb2670ce973` |
| 安装包 ProductVersion | 0.1.11 |
| `Compressing.*guoxuan_library.db` 计数 | **1**（通配条目已排除，仅空库安装条目压缩一次） |

## S7 提交与推送

| 项 | 值 |
|---|---|
| 推送前本地 | `5bed257`（S0 加固）→ `8093436`（S1–S3 六处改动）→ `0a55953`（本报告） |
| 远端提交 | 基线为 `0e4cc6a`，本次链用 `git log --oneline 0e4cc6a..HEAD` 查看；不写死哈希，避免修订报告时自我引用 |
| 提交信息 | `docs: record v0.1.11 build evidence and correct the bundle size band` |
| 推送 | `tools/dev/api_push.py`：先按 A/M/D 重建远端树，比对「远端树 == 本地 HEAD 树」通过，再建提交并更新分支；输出「远端 main 已更新」 |
| 副作用 | **本地 3 个提交在远端被合并为 1 个**：api_push 以远端 main 为父、按文件差异重建提交，不保留本地提交链。这是该脚本的既定行为，不是丢内容——文件内容逐字节一致（17 个 blob 全部上传） |

## 本轮新发现（不阻塞，留给下一版）

- **主程序 exe 没有版本资源**：`VersionInfo.FileVersion` / `ProductVersion` / `FileDescription` 全为空，
  右键属性看不到版本。运维只能靠界面或安装包名判断版本。建议在 spec 增加 `version=` 版本文件，
  随 v0.1.12 一起做（需重新构建 + 重新编译，约 7 分钟）。

（文首那行 HOLD 是首次执行停在 S0 时的历史记录，保留不动。）

## 交付复核

- `git ls-remote origin refs/heads/main` 返回 `be902d7de617fb3f64a317892db25a3e39d4e124`，与复核时的本地 HEAD 一致。复核沿用已经构建的安装包。
- 已补齐 `reports/v0111_sha256.txt`。在仓库根目录执行 `sha256sum -c reports/v0111_sha256.txt`，返回 `installer/GuoxuanDrawingLibrary_Setup_v0.1.11.exe: OK`。包体 195,825,863 字节，安装日志第 708 行是唯一的空库压缩记录，第 794 行记录编译完成。
- 复读 JUnit，品牌检查 9 通过，定向测试 29 通过，全量单元测试 501 通过、2 跳过、0 失败。

## 发布记录

`v0.1.11` 已公开发布：Release id `462959610`，tag 指向 `3680035`，资产 2 个
（`GuoxuanDrawingLibrary_Setup_v0.1.11.exe` 195,825,863 B、`check_section_anchor.ps1` 5,830 B）。
平台回执的资产 digest 为 `sha256:e8b87a043459a0031c735163aafb899a9f966b5cd5c5e03cc9cfccb2670ce973`，与本地文件逐字节一致。

**发布前未执行真机验收**（A/C/E 三项），属记录在案的偏离：按用户 2026-11-30 13:40 的明确指示直接发布。
待补验：覆盖升级后 `unins000.dat` 不含删库条目、卸载后库与日志仍在、库被改名时安装被拦。

本机对 `releases/download/...` 的匿名请求被中断（`RemoteDisconnected`，与此前 `curl` 退出码 000 一致），
因此「外部可匿名下载」这一条本次未能在本机验证；上传完整性以平台 digest 为准。
