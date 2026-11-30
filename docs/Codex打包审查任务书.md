# Codex 打包审查任务书

> 把本文件路径和最后一节的「提示词」一起交给本机 Codex。
> 目标是**找问题出报告**，不是改代码。审查期间禁止修改任何文件（除了最后写报告）。

---

## 一、背景

这是一个 PyInstaller + Inno Setup 打包的 Windows 桌面程序（国轩图库管理系统），
已经连续出了 6 个版本（v0.1.4 → v0.1.9），每版都因为包装问题返工：

- v0.1.4：`rapidocr_onnxruntime` 的数据文件（config.yaml + 3 个 onnx）没进包，PDF 识别 100% 失败
- v0.1.5：`apps/desktop/assets` 从没进包，导航图标全空
- v0.1.6：收集了 onnxruntime 的 DLL 但 `Analysis(binaries=[])` 写死，等于没收集
- v0.1.7：`[Icons]` 没写 `IconFilename`，桌面图标退回 Inno 内置通用图标
- v0.1.8：`[Run]` 用了 `{sys}\ie4uinit.exe`，32 位安装器重定向到 SysWOW64 后文件不存在，安装中断
- v0.1.9：`[Code]` 的 Pascal 注释里出现 `{sys}`，花括号把注释提前闭合，编译失败

共同特征：**都是"看起来打包成功了，装上去才发现缺东西"**。所以这次要系统性地查，不只看日志。

---

## 二、审查范围

仓库根目录：`C:\Users\Administrator\Desktop\GuoxuanDrawingLibrary`

必读文件：

| 文件 | 关注点 |
|---|---|
| `tools/packaging/GuoxuanDrawingLibrary.spec` | 数据/Binary 收集是否完整、是否真的传给了 `Analysis`、`COLLECT` 命名 |
| `tools/packaging/setup.iss` | `[Files]` 覆盖策略、`[Icons]`、`[Run]`、`[Code]`、卸载清理 |
| `tools/packaging/entry_point.py` | 冻结态入口 |
| `tools/packaging/make_brand_assets.py` | 图标/启动图生成 |
| `tools/packaging/make_template_db.py` | 空库模板生成，及其与安装器覆盖策略的关系 |
| `core/config.py`、`core/runtime.py` | 正式库路径在冻结态指向哪里 |
| `apps/desktop/main.py`、`apps/desktop/splash.py` | 启动画面与窗口图标、`_MEIPASS` 路径假设 |
| `tools/dev/make_release.py`、`tools/dev/api_push.py` | 发布链路 |
| `docs/打包发布工作流.md` | 现行流程，用来对照"文档说的"和"代码做的"是否一致 |

可以做的操作（只读）：

- 读文件、`grep`、列目录
- `ls dist/GuoxuanDrawingLibrary_v121/_internal/...` 检查最近一次产物
- 用 `python -c` 解析 exe/ico 字节（只读）
- 跑单元测试：`./.venv/Scripts/python.exe -m pytest tests/unit -q`

**禁止**：

- 修改任何源码、配置、安装脚本
- 运行安装包、卸载程序
- 碰 `production/`、`backups/`、`original_dataset/`、`golden_dataset/`、`database/guoxuan_library.db`
- 启动 Excel 去写总账

---

## 三、检查清单

按 P0（会导致数据丢失/装不上）→ P1（功能缺失/体验破损）→ P2（隐患/可维护性）分级输出。
每一条都要给**证据**（文件:行号 或 命令输出），不接受"建议检查一下"这种空话。

### P0 级

1. **升级会不会覆盖正式库**
   正式库路径（`core/config.py` 的 `sqlite_path`）在冻结态落在哪里？安装器 `[Files]` 用的是什么 Flags？
   两者组合起来，覆盖安装时用户的图纸数据会不会被空库模板冲掉？
   对照 `make_template_db.py` 文档里写的"绝不覆盖使用者数据"是否成立。

2. **全新安装会不会缺库**
   如果目标库不存在，程序会怎样？安装器有没有保证库一定就位？

3. **卸载会不会删数据**
   `[UninstallDelete]` 清理了哪些目录？正式库、日志、导出文件在不在清理范围内？

4. **安装包完整性**
   `[Files]` 是否漏了 `_internal` 之外的东西（比如 `EnvProbe` 目录、快捷方式目标）；
   `{#SourceDir}` 与 spec 的 `COLLECT(name=...)` 是否可能不一致。

### P1 级

5. **数据文件收集的完备性**
   除了 `rapidocr_onnxruntime`、`pypdfium2`、`apps/desktop/assets`，还有哪些运行时需要读**文件**的第三方包？
   逐个核对 spec 是否收集（判断依据：包内是否有 `config.yaml` / `*.onnx` / `*.json` / `*.ttf` / `*.dat`）。
   反例特征：import 能过（在 PYZ 里），构造对象读文件时才炸。

6. **Binary 收集**
   `Analysis(binaries=...)` 是否真的接到了变量；`collect_dynamic_libs` 覆盖了哪些包；
   有没有该收而未收的原生 DLL（如 onnxruntime、Pillow、pywin32、COM 相关）。

7. **图标链路**
   `EXE(icon=...)` 指向的文件是否存在且尺寸齐全；`[Icons]` 是否每条都有 `IconFilename`；
   桌面快捷方式在**升级**场景下是否会被重写（任务勾选状态会不会导致跳过）。

8. **启动画面**
   `QSplashScreen` 的 flags 是否有置顶导致遮挡模态向导；资源缺失时是否安全退化；
   `splash.finish()` 与 `before_modal` 时序是否正确。

9. **版本号一致性**
   `core/__init__.py`、`setup.iss` 的 `MyAppVersion`、`SourceDir`、spec 的 `COLLECT` 名，
   四处是否一致；有没有自动化校验，还是纯靠人记。

10. **编码问题**
    `.iss` / `.spec` / `.ps1` 的编码（BOM、GBK/UTF-8）在中文路径或中文文本下是否会乱码；
    `[Code]` 段里是否有会破坏语法的字符（例如 Pascal 花括号注释里嵌套花括号）。

### P2 级

11. **体积与冗余**
    包内有没有明显不该进的东西（测试包、`__pycache__`、文档、示例数据）；
    `excludes` 列表是否与 `hiddenimports` 冲突。

12. **可复现性**
    打包是否依赖本机环境（venv 路径、ISCC 路径硬编码、字体）；换一台机器能不能重现。

13. **发布链路**
    `make_release.py` 的资产重传、tag 指向、公开性校验是否有漏洞；失败时是否会留下半成品 Release。

---

## 四、输出要求

在 `reports/packaging_audit_<YYYYMMDD>.md` 写一份报告，结构：

```markdown
# 打包审查报告 <日期>

审查基线：<git HEAD 短 sha>，产物 dist/GuoxuanDrawingLibrary_v121

## 结论
（3 行内说清：能不能安全发布、最大风险是什么）

## P0（阻断发布）
### P0-1 <一句话标题>
- 证据：`文件:行号` + 关键片段/命令输出
- 影响：具体到"谁会丢什么数据 / 谁会装不上"
- 建议修法：改哪一行、改成什么（给 diff 片段，不要直接改）

## P1（功能缺失）
（同上结构）

## P2（隐患）
（可以只给一行结论 + 证据）

## 与《打包发布工作流.md》的偏差
（文档写了但代码没做 / 代码做了但文档没写的地方）
```

要求：

- 每条结论必须有可验证证据，**不要根据日志"Copying icon to EXE"这类字样下结论**（v0.1.7 就是这么误判的）
- 不确定的标 `待确认` 并写清怎么确认，不要猜
- 不要修改任何文件，只写这一份报告

---

## 五、给 Codex 的提示词（直接复制）

```
请审查这个项目的 Windows 打包流程，仓库在 C:\Users\Administrator\Desktop\GuoxuanDrawingLibrary。

先读 docs/Codex打包审查任务书.md，按里面「检查清单」的 P0/P1/P2 逐项核查，
然后按「输出要求」写报告到 reports/packaging_audit_<今天日期>.md。

补充约束：
1. 只读。除了最后那份报告，不要修改、创建、删除任何文件。
2. 不要运行安装包或卸载程序；不要碰 database/、production/、backups/ 下的东西。
3. 每条结论必须给出文件:行号或命令输出作为证据。不许根据日志字样推断，不许猜。
4. 重点先看 P0 的三条：升级覆盖正式库、全新安装缺库、卸载删数据。
5. 结论不确定时标「待确认」，并写清验证方法，不要为了凑数编结论。
```

审查完把 `reports/packaging_audit_<日期>.md` 发回来，我按 P0/P1 逐条改。
