# 打包审查报告 2026-11-30

审查基线：Git HEAD **87f987f**（命令：`git rev-parse --short HEAD`）。审查对象为工作区脚本、`dist/GuoxuanDrawingLibrary_v121`、`dist/env_probe_tool_rel4` 及现有 v0.1.9 安装 EXE。以下行号相对仓库根目录；`spec` 指 `tools/packaging/GuoxuanDrawingLibrary.spec`，`iss` 指 `tools/packaging/setup.iss`。

## 结论

**HOLD，暂停向已有数据的工位发布 v0.1.9。** 默认正式库与安装器递归覆盖的模板同路径；卸载会将安装登记的主库作为程序文件删除（P0-1、P0-3）。
首次安装的构建清单列有空库，缺库时桌面端会停止；独立模板兜底没有按当前 spec 打入（P0-2）。本报告没有证据表明任何用户已经丢失数据。

## P0（阻断发布）

### P0-1　升级安装会把默认正式库纳入空库模板的替换范围

- **证据。** 默认安装目录是 `{userdocs}\GuoxuanDrawingLibrary`，使用固定 AppId（iss:23、28、38）。正常启动经 `apps/desktop/main.py:234` → `apps/desktop/context.py:39` → `core/startup.py:73`。生产分支显式传 `ConfigManager(project_root=eff_proj_root)`（`core/runtime.py:253、318、331、340`），因此不会进入要求 `project_root is None` 的 ProgramData 回退（`core/config.py:131–136`）。项目根取 `core/config.py:18–20` 的包内父目录；默认独立数据目录关闭，路径解析见 `core/config.py:29–35、168–183`。实际 onedir 产物的 `_internal/config/default_settings.yaml:7、11` 为 `data_root: ""` 和 `database/guoxuan_library.db`。故默认业务库为 **`{app}\_internal\database\guoxuan_library.db`**。明确配置外置数据根或绝对库路径的工位需按其实际值判断。
- **证据。** spec:32、43 将新建的空模板放进 `database`；`build/GuoxuanDrawingLibrary/COLLECT-00.toc:796–798` 记录源为 `tools\packaging\template\guoxuan_library.db`。iss:53 对整个 `_internal\*` 使用 `ignoreversion recursesubdirs createallsubdirs`，没有排除主库，也没有只在目标缺失时才复制。`tools/packaging/make_template_db.py:5–6` 关于“绝不覆盖”的承诺没有落实到安装规则。[Inno 文件复制标志](https://jrsoftware.org/inno-setup/documentation/topic_filessection.htm)
- **影响。** 同目录覆盖安装、安装器可替换目标文件时，已有业务记录的主库可被空模板替换。残存 WAL/SHM 不能作为恢复保证。启动时的存在性判断发生在安装之后（`tools/packaging/entry_point.py:70、99–107`）。尚未验证具体工位、文件占用和历史卸载登记状况。
- **建议改法。** 下列是兼容当前路径的止损差异。把库拆成必需的独立安装条目，排除 SQLite 伴随文件，保留 Schema 资源更新。**已有旧版卸载记录的工位仍需执行 P0-3 的升级验证。**

~~~diff
-Source: "{#SourceDir}\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs
+Source: "{#SourceDir}\_internal\*"; DestDir: "{app}\_internal"; Excludes: "\database\guoxuan_library.db,\database\guoxuan_library.db-*"; Flags: ignoreversion recursesubdirs createallsubdirs
+Source: "{#SourceDir}\_internal\database\guoxuan_library.db"; DestDir: "{app}\_internal\database"; Flags: onlyifdoesntexist uninsneveruninstall
~~~

### P0-2　干净安装设计上有种子库；库缺失时没有独立可用的兜底

- **证据。** `tools/packaging/make_template_db.py:40–56` 构建隔离空库并调用正式结构检查；spec:32、38–43 及主程序 COLLECT 清单:796–804 登记库、Schema 和 manifest。iss:53 只要求通配目录有文件，单独遗漏 DB 时，其他文件仍能匹配。`tools/packaging/entry_point.py:99–107` 找不到 `template_db` 时把模板路径设成主库自身；此时“主库不存在且模板存在且不同路径”不可能成立。命令 `Get-ChildItem dist/GuoxuanDrawingLibrary_v121/_internal -Filter template_db` 输出为空。入口还会尝试把所选源库复制至 ProgramData（同文件:109–122），源可指向已经使用的主库，且失败被忽略。该副本没有在线备份或一致性校验，不能当成用户备份。
- **影响。** 对完整载荷，预期首次安装可得到默认空库。若编译输入缺库、安装后库实际缺失，`core/startup.py:125` → `core/gateway.py:66–70` → `core/database.py:322–329` 会停止启动，发生在首次向导 `apps/desktop/main.py:88、135` 之前。**待确认**：现有安装 EXE 解包后的模板字节及干净工位的首次启动。本轮仅查构建清单，没有读取受限目录下的实物。
- **建议改法。** 采用 P0-1 的必需文件条目，让缺库在编译时失败。首次建库与既有工位丢库应分流；对后者提示诊断并停止，避免自动生成空库掩盖事故。删除把业务库当模板的兼容分支。若后续改用独立种子，发布时固定种子哈希，首次部署经校验、独占创建后再开放桌面端。

~~~diff
# tools/packaging/entry_point.py:101–114，方向示意
-        if not template_db.is_file():
-            template_db = main_db
+        # 只有独立、经校验的种子可以参与首次初始化。
+        # 删除从 main_db 到 ProgramData 的复制；缺失既有业务库走诊断。
~~~

### P0-3　卸载默认库和业务日志有丢失风险，导出物取决于保存目录

| 对象 | 当前规则及影响 |
|---|---|
| 正式主库 | iss:53 将库登记为安装文件；没有 `uninsneveruninstall`。卸载默认移除已安装文件，即使库后来写入了业务记录。无需在 `[UninstallDelete]` 中点名。 |
| WAL/SHM、截面缓存 | 构建清单中的三个 `database` 条目见主 COLLECT:796–804。iss:74–78 没有递归删除整个数据库目录；应用新生成、未在安装清单登记的伴随文件和 `core/runtime.py:381–385` 的截面缓存无对应显式删除条目。主库丢失后仍不能据此保证资料可用。 |
| 日志 | `config/default_settings.yaml:21`、`core/runtime.py:367–374` 将默认运行日志解析到 `_internal\logs`；iss:77 对其执行 `filesandordirs`，用户运行后生成的日志也在范围内。ProgramData 启动错误日志走 `tools/packaging/entry_point.py:129–135`，无对应清理条目。 |
| EnvProbe、导出文件 | iss:78 递归删除 `{app}\EnvProbe`。默认 CAD 临时导出在 `sandbox\Temp\autocad_exports`（`core/runtime.py:342–350、396–401`）；审核导出使用用户选定路径（`apps/desktop/views/cross_fill_page.py:1317–1323`）。两者均无通用导出删除规则。用户若选择上述递归清理目录保存导出，文件也会被删除。 |

- **依据。** [Inno 卸载删除与安装登记的关系](https://jrsoftware.org/inno-setup/documentation/topic_uninstalldeletesection.htm)。iss:22–39 未设置 `UninstallLogMode`；同 AppId 的默认模式在可行时追加记录。新版本单独加“不卸载”标志不足以证明旧记录已失效。[Inno 卸载记录的默认模式](https://jrsoftware.org/inno-setup/documentation/topic_setup_uninstalllogmode.htm)
- **建议改法。** 配合 P0-1 保护业务库，停止递归删除用户日志。存量工位最终将可写数据与程序载荷分目录，升级时先识别旧库、取得一致备份并验证可恢复，再受控交接路径。不要要求用户先卸载旧版来完成交接。

~~~diff
-Type: filesandordirs; Name: "{app}\_internal\logs"
+Type: dirifempty; Name: "{app}\_internal\logs"
~~~

- **P0-1～3 的验收方法（本次未执行）。** 在一次性 Windows 虚拟机内用合成数据分别走干净安装，以及旧版建库→记录哨兵图纸、审核历史、截面和导出→退出全部写入者→同目录覆盖升级→卸载。安装前后、卸载后分别核对记录、文件哈希、日志及导出；备份恢复到第二个临时路径复读。另测缺少种子时拒绝构建、既有库丢失时停止启动、外置数据根和中文用户名。禁止使用真实业务库做该验收。

### P0-4　两个 onedir 输入目录对得上，安装器缺少 x64 兼容门禁

- **证据。** spec:138、152–160 与 iss:15、17、51–53 对应主程序；`tools/packaging/env_probe_tool.spec:48、61–69` 与 iss:16、18、55–56、142–144 对应独立探测工具。两套运行库按脚本分目录安装。两个 dist 顶层各只有对应 EXE 和 `_internal`；快捷方式目标见 iss:61–66，卸载器由 Inno 生成。将两个 `build/*/COLLECT-00.toc` 的目标名逐项映射到 dist（仅检查允许路径），结果为 **主程序 640 项，缺失 0；探测工具 76 项，缺失 0**。主包另有 3 项只能核对清单（P0-2）。目前没有发现遗漏的顶层程序文件。
- **影响。** 读取 PE Machine 得到 `Setup=0x014c`、主程序和独立探测器均为 `0x8664`；安装包头标识 `Inno Setup Setup Data (6.7.0)`。iss:22–39 缺少 `ArchitecturesAllowed`。32 位安装器的默认范围比 64 位应用可运行的系统更宽；纯 32 位 Windows 可能走完文件复制却无法运行应用。中文语言包位于 `tools/packaging/ChineseSimplified.isl:18–26`；安装器最终压缩内容是否等于该次构建仍**待确认**，应在隔离机只列包清单并与 dist 按路径和哈希核对。[Inno 架构门禁](https://jrsoftware.org/inno-setup/documentation/topic_setup_architecturesallowed.htm)

~~~diff
 [Setup]
+ArchitecturesAllowed=x64compatible
~~~

## P1（功能缺失）

### P1-5　OCR 模型齐全，构建条件却能放行缺模型的输入

- **证据。** spec:78–82 只要求存在一个满足后缀和目标目录的条目；根目录 `config.yaml` 一项即足够，实际模型在 `models` 子目录。spec:86、112、156 将收集结果传到产物。venv 的 `rapidocr_onnxruntime/main.py:29` 按文件读取配置，`config.yaml:23、44、58` 分别引用模型。逐个哈希核对 dist，检测、识别、方向模型分别为 4,745,517、10,857,958、585,532 字节，**3/3 与 `requirements.lock.txt:69–71` 一致**。品牌目录实物有 `app.ico`、`splash.png`、7 个 SVG（spec:52）。
- **影响与建议。** 当前三个模型通过文件校验；未来缺掉任一模型仍可能生成安装包。建议在 spec:78–82 验证配置与三个模型的**完整相对路径和锁定哈希**，COLLECT 完成后再对输出做同样验证。下面为条件替换示意。验证时分别故意从隔离构建输入中去掉一个方向、检测或识别模型，三种构建都应失败。

~~~diff
-    if not any(... for src, dst in assets):
+    if required_relative_paths - collected_relative_paths:
+        raise RuntimeError("缺少 OCR 配置或模型")
+    # 对 3 个模型逐个与发布锁定清单核验 SHA-256。
~~~

| 其他文件依赖 | 源码读取依据与现有产物核查 |
|---|---|
| PDFium、pdfminer | venv 的 `pypdfium2/version.py:12`、`pypdfium2_raw/version.py:44` 读 `version.json`；两个 JSON 与 `pypdfium2_raw/pdfium.dll` 都存在。`modules/pdf_splitter.py:22–24` 使用 pdfplumber/PyMuPDF；venv 的 `pdfminer/cmapdb.py:253–269` 打开压缩 CMap，`hook-pdfminer.py:15` 收集，venv 中 148 个匹配扩展名的 pdfminer 文件均在 dist 的相同位置。 |
| PyMuPDF、OpenCV | venv hooks 目录 `_pyinstaller_hooks_contrib/stdhooks/hook-pymupdf.py:17` 收集数据；dist 检得 layout 的 YAML/ONNX、`mupdfcpp64.dll`、`cv2.pyd`。图纸预览入口见 `modules/section_preview.py:324、337`。仅凭文件存在无法证明渲染正确。 |
| Qt、字体 | `apps/desktop/main.py:59–65` 读取翻译，产物有 `qtbase_zh_CN.qm`、`qwindows.dll`、`qsvgicon.dll`、`qsvg.dll`。`modules/cad_parser.py:1574–1576、1600–1605` 尝试系统中文字体并回退到默认字体。无中文字体的工位字形效果**待确认**，用带中文图名的合成 DXF 对照。 |
| HTTPS、Excel | venv 的 `certifi/core.py:40` 读取 `cacert.pem`，产物同路径存在。`core/excel_cross_fill.py:781、883–889` 使用 xlwings 打开工作簿；venv 的 3 份 `*.xlam` 在 dist 未找到，当前调用链未显示主动载入这些插件。具体 Office 版本的读写能力**待确认**，在安装 Office 的隔离机对合成 XLS 写入并回读。 |
| 其他依赖 | 将 venv 与 dist 中 `.yaml/.json/.ttf/.dat/.onnx` 等外部资源按包和相对路径比对；`openpyxl/pypdf/pdfplumber/xlrd/xlwt` 在本机包目录这些扩展名均为 0；onnxruntime 未打入的 3 个 ONNX 位于 `datasets`，与 OCR 配置引用的三条路径不同。ezdxf 和 fontTools 的若干可选二进制差异见 P1-6。不能用包内任意 JSON、测试数据或示例文件的缺席推断业务失败。 |

### P1-6　原生 DLL 已传给 Analysis，环境自检却会给出虚假的“全部内置”

- **证据。** spec:90 显式 `collect_dynamic_libs("onnxruntime")`，spec:108–113、152–156 接入 Analysis 和 COLLECT。实物有 `onnxruntime.dll`、`onnxruntime_providers_shared.dll`、`onnxruntime_pybind11_state.pyd`、Pillow `_imaging` 和 `_imagingft`、`pywin32_system32/pythoncom314.dll`、`pywintypes314.dll`、`win32/win32api.pyd`。venv 的 `hook-pythoncom.py:31`、`hook-pywintypes.py:31`、`hook-pypdfium2_raw.py:16–19` 分别负责相应收集。主 EXE 的 PYZ 含 `win32com.client`、`win32com.server`、`pythoncom` 和 `pywintypes`。
- **边界。** 比对 venv，PIL 的 `_imagingmath`、`_imagingmorph` 和 fontTools 的部分扩展未进包；ezdxf 的 `acc/linetypes` 未进包，但其 `render/linetypes.py:6–12` 已实现 Python 回退。未证实这些差异导致图纸功能失败。无开发环境的目标机上跑 OCR 推理、PDF 渲染、中文绘图和 Excel COM 才能验证加载行为。
- **已证实的误报。** `modules/env_probe.py:221–245、295–305` 在 frozen 分支把包括 `pytest`、`xlwt`、`pypdf` 的列表全部标为“已内置”并计数。spec:117–124 明确排除 pytest；真实主 EXE 的 PYZ 中这三个包均不存在。安装向导调用的还是独立探测器（iss:142；`tools/packaging/env_probe_cli.py:23–28`）。所以自检不能当作主程序依赖齐备的证据。
- **建议改法。** 将开发依赖移出用户报告；从**主程序成品**生成资源清单，并明确区分文件存在与实际调用成功。

~~~diff
# modules/env_probe.py:242–245，示意
-            pkgs[mod_name] = "已内置"
+            pkgs[mod_name] = packaged_inventory.get(mod_name, "未核验")
~~~

### P1-7　品牌图标已嵌入，桌面入口无任务勾选条件

- **证据。** `tools/packaging/make_brand_assets.py:27、119–120` 与 spec:139 指向同套图标。静态解析 v121 主 EXE 的 PE 资源组 `RT_GROUP_ICON #1`，逐项按资源 ID 读取 `RT_ICON` 并与源 ICO 字节比对，**16/24/32/48/64/128/256 px 全部匹配（7/7）**。iss:61、62、65、66 的四条快捷方式均有 `IconFilename`；桌面项:65 无 `Tasks`，仅快速启动项:66 有条件。相同名称、同一目标桌面的升级会再次执行该条。
- **影响。** 图标本体和桌面任务条件静态核查通过。旧名称快捷方式及 Explorer 缓存刷新效果**待确认**。iss:104–117 在 32 位进程中先取 System32 字面路径，再试 `{sys}`；未定位工具时直接返回，且两个刷新进程均不等待。该分支不会因工具文件不存在而调用它。
- **建议。** 保留现有图标嵌入和无条件桌面项。若隔离机复现旧缓存，先读取实际 .lnk 的目标和 IconLocation；需要原生系统目录时明确判断 Windows 位数，例如：

~~~diff
-  Result := ExpandConstant('{win}\System32\ie4uinit.exe');
+  if IsWin64 then Result := ExpandConstant('{sysnative}\ie4uinit.exe')
+  else Result := ExpandConstant('{sys}\ie4uinit.exe');
~~~

### P1-8　启动画面会先让位于首次向导，缺图时可继续

- **证据。** `apps/desktop/splash.py:18–20、32–43、104–118、129–133` 在包内相对路径查找图标和 PNG，文件缺失、空图或异常返回空结果；创建 QSplashScreen 仅传 `Qt.FramelessWindowHint`。`apps/desktop/main.py:129–135、228–247` 先显示 splash，将 `splash.hide` 作为 `before_modal` 传入，隐藏后再 `dlg.exec()`，主窗 `show()` 后调用 `finish(win)`。`tests/unit/test_brand_assets.py:49–61、71–92` 含退化和接口检查，本轮未运行。
- **影响与建议。** 当前源码无需功能差异补丁。实际窗口前后顺序**待确认**，在空白用户配置下观察向导可以获得焦点，关闭向导后主窗可操作；另用缺失 PNG 的隔离副本验证正常入窗。

### P1-9　四处发布标识两两匹配，默认主窗口仍显示旧版本

- **证据。** `core/__init__.py:3` 与 iss:13 为 `0.1.9`；主 EXE 的 `core` 代码常量同为 `0.1.9`。iss:17 与 spec:160 同为 `GuoxuanDrawingLibrary_v121`。`tests/unit/test_brand_assets.py:112–119` 只比较前两者。对 `tests` 检索 `SourceDir|MyAppVersion|COLLECT` 只命中该版本测试。工作流:18–25 是人工替换及 grep。
- **影响。** 实际打包默认配置 `_internal/config/default_settings.yaml:4` 和 `core/config.py:26` 均为 `0.1.0-alpha`；`apps/desktop/views/main_window.py:56` 用配置版本，启动画面 `apps/desktop/main.py:221、232` 用代码版本。默认安装可显示两个版本。`pyproject.toml:3` 的项目元数据也仍为旧值。
- **建议改法。** 主窗与启动画面取同一发布版本；另在编译前解析两个 spec 的 COLLECT 名和 iss 的两个源目录，校验发布资产对应提交。

~~~diff
# apps/desktop/views/main_window.py:56，另从 core 导入 __version__
-            f"{ctx.settings.app.name} - v{ctx.settings.app.version}"
+            f"{ctx.settings.app.name} - v{__version__}"
~~~

### P1-10　关键文本可按 UTF-8 解码，当前 Pascal 注释未见花括号嵌套

- **证据。** 文件头与严格解码实测：iss 为 `EF BB BF 3B`（UTF-8 BOM）；两份 spec 为 `23 20 2D 2A`，均声明 UTF-8（各:1）；`tools/diag/check_section_anchor.ps1`、`collect_diag.ps1` 无 BOM、全 ASCII；`ChineseSimplified.isl` 为无 BOM 的 UTF-8，语言定义见:14、21–26。iss:80–166 的 Pascal 块注释在:88、122、134–135、141，内部没有嵌套花括号；:102–103 已是行注释，:104–106、140、142 的常量位于字符串中。实际探测器 `tools/packaging/env_probe_cli.py:49–52` 以 UTF-8 BOM 写文件，安装器 iss:148 读取。
- **影响与建议。** 没有静态证据需要改编码。实际编译与中文界面显示**待确认**；在锁定版本的 Inno 环境下，以含中文、空格的路径编译并观察向导、探测文本、快捷方式，不用成功日志替代显示核对。

## P2（隐患）

### P2-11　可见包体含少量测试扩展，布局模型占用值得单列

- 跳过所有禁查目录后，主 onedir **640 文件、505,034,232 字节**（下限）；按目录名查 `tests/test/__pycache__/docs/examples/sample/samples` 均为 0；主 PYZ 2,320 项、探测器 PYZ 561 项，模块名中 `test/tests` 路径段均为 0。文件级仍有 `numpy/_core/_multiarray_tests…pyd` **66,048 字节**，以及 `_imagingtk…pyd` 14,336 字节。spec:92–104 与:117–124 没有显式同名“隐藏导入且排除”项，主 PYZ 中列出的六个排除包均不存在。`pymupdf/layout/resources/onnx` 19 项共 **51,307,028 字节**，由 `hook-pymupdf.py:17` 收集。能否裁减**待确认**，先做代表性 PDF/OCR 对照；不可把模型体积算作已证明可删除的冗余。

### P2-12　运行依赖有锁，构建工具、素材和环境未形成可重建配方

- `pyproject.toml:6` 要求 Python 3.14；`requirements.txt:1–3`、`requirements.lock.txt:68–79` 记录 OCR wheel 限制、来源及模型哈希。实测 venv 的 dist-info 为 `pyinstaller-6.22.3`、`pyinstaller_hooks_contrib-2026.10`；在 `requirements.lock.txt` 检索两项构建工具均未命中。现有安装包头为 Inno 6.7.0。工作流:51、109–114 依赖相对 venv 与特定 Administrator 下的 ISCC，发布脚本依赖 bash 和凭据助手（`tools/dev/make_release.py:38–47`）。重生成图标需要两份明确素材，预览字体另依赖工位的 Windows 字体（P1-5）。**待确认**：在另一台干净 Windows 构建机锁定工具与 wheel、使用同一源码与品牌输入，分别验证两个 onedir 的清单、模型、PE 资源及功能；字节级重现尚无证据。

### P2-13　Release 可能公开半成品；重复发布未核实 tag 对应的提交

- `tools/dev/make_release.py:103–107、119–136` 读取本地 HEAD，创建时传 target_commitish 并立即公开；复用已有 Release 时没有解析 tag 的最终提交，且非 404 的查询错误也被当作不存在。:139–150 **发布后**才逐个检查资产文件，同名先 DELETE 再上传，未分页、未比对下载哈希、未做匿名下载。中断时可能只剩部分资产，或同一 tag 下的安装包与源码不符。工作流:143–149 的匿名 range 请求是人工步骤。当前线上 tag、匿名可下载性及线上资产哈希均**待确认**；本轮未使用凭据或访问发布 API。
- `tools/dev/api_push.py:108–119、133–155` 按两字段处理 NUL 分隔输出；rename/copy 记录带旧、新两个路径，固定步长会错位。远端新树构造后未与本地目标 tree 比对便更新分支，:158、169–171、197–202 还可能移动本地引用。建议发布前核对远端 tag 解引用和目标 tree；先预检全部资产、发布新版本草稿并回下载验哈希，再公开。对已公开版本保留旧资产，优先发新 tag。用临时仓库覆盖重命名、第二个资产缺失、断网上传以及复用错误 tag 四种情形。

**复核命令说明。** 上述 PYZ 计数从两个 EXE 以 `CArchiveReader(...).open_embedded_archive('PYZ.pyz').toc` 读取；图标比较使用 PE 资源类型 14 的组记录解析资源 ID，再取类型 3 的字节。清单对账使用 `ast.literal_eval(COLLECT-00.toc 文本)[0]`，EXE 对应 onedir 根，其余项对应 `_internal`；含禁查目录的目标在文件访问前跳过。体积统计也在递归进入前剪枝，未把下限作为整包大小。

## 与《打包发布工作流.md》的偏差

| 文档位置 | 实际行为与应补的验收 |
|---|---|
| :37–44 | 示例不带参数，品牌生成器 `tools/packaging/make_brand_assets.py:150–165` 要求 `--logo` 和 `--splash`，照抄会在 argparse 停止。空库在 spec:32 自动生成的描述成立。 |
| :48–57、107–114 | 只构建主 spec；iss:18、55–56 另要求独立的 `env_probe_tool_rel4`。干净构建机缺失时不能编译，有旧目录时可能混入过期探测器。应加建 `env_probe_tool.spec` 并分别校验两个输入。 |
| :59–64、68–101 | 模型、资源、图标检查有价值；单看日志或体积不能确认 DB 生命周期、模型完整性或快捷方式目标。将 P0-1～3 数据保留验收纳入发布门禁。 |
| :7–25 | 四处同步靠人工和部分测试；主窗口实际读取的配置版本未列入（P1-9）。 |
| :135–149 | 发布与匿名验证分离；资产同名先删后传有可用性窗口。应把 tag、整组资产及匿名下载字节校验作为发布验收（P2-13）。 |
| :155–161 | “先备份、卸载旧版、确认目录清空”未验证原位升级，也没有验证备份恢复。iss:6–10、75–76 的 Program Files/ProgramData 注释与默认实际路径不符（P0-1、P0-3）。数据保留应以库内哨兵和文件可恢复为准。 |

**产物标识与检查边界。** `Get-FileHash -Algorithm SHA256`：安装包 `installer/GuoxuanDrawingLibrary_Setup_v0.1.9.exe`（197,412,491 字节）为 `DAF1ED7B1CEE6797D503949FF3F460FB9E1258C4A4118E20F8E7D6BCDC74DBDE`；主程序（20,896,758 字节）为 `8EB5CC2A8B01DCC1D616310B59DDE72A11434C3AB5689CBBED1D5482E7A023E3`。PE、PYZ、ICO 和模型仅按字节读取；清单与文件名匹配不证明最终安装包逐字节来源。本轮没有运行程序、安装器、卸载器、构建或单测，没有打开任何数据库。
