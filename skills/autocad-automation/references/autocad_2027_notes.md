# AutoCAD 2027 自动化避坑与能力边界手册

## 1. 实测结论（Windows 11 + AutoCAD 2027 R26.0 中文版）

- `accoreconsole.exe` 版本 `26.0.118.0.0`，支持 `/i <dwg>`、`/s <script.scr>`、`/isolate <name> <dir>`。
- **挂起风险**：直接执行 `accoreconsole.exe /?` 或未在脚本末尾写入 `_.QUIT _Y` 时，进程会等待交互导致超时挂起。所有调用方必须设置 `stdin=subprocess.DEVNULL` 与显式 `timeout`。
- **代码页注意**：实测默认 `DWGCODEPAGE=ANSI_936`。路径必须使用正斜杠 `/` 或转义双反斜杠 `\\`，尽量将临时工作路径设在纯 ASCII 路径下降低 LISP 文件读写乱码风险。

## 2. 第二轮实证关键发现（AutoCAD 2027 AcCoreConsole 拆图铁律）

- **`(layoutlist)` 在 `accoreconsole` 中不可用**：`accoreconsole.exe` 不加载 GUI `acad2027doc.lsp`，调用 `(layoutlist)` 或 `(vla-get-ActiveDocument (vlax-get-acad-object))` 会报无定义或返回空。必须使用核心内置 AutoLISP：`(dictsearch (namedobjdict) "ACAD_LAYOUT")` 枚举布局！
- **`ssget "_C"` 受无头视口 ZOOM 裁剪影响**：ModelSpace 多图框拆分时，切忌直接在无头环境下使用 `ssget "_C"`（易漏选或返回 0 实体）；应先由 `_.DXFOUT` 导出 DXF，再用 `ezdxf` 算出图框内所有实体的不可变 **Handle（组码 5）**，最后在 LISP 中通过 `(handent "<handle>")` + `(ssadd)` 精确构建选择集并执行 `_.-WBLOCK`。
- **多 Layout 无损拆分**：通过 `(setvar "CTAB" target_layout)` 切换目标布局后用 `_.LAYOUT _D` 删除多余布局，再 `_.SAVEAS 2018` 输出独立 DWG，可 100% 保留 ModelSpace 底图、图层与标注。
- **特殊中文路径隔离**：先用 Python 将含中文/空格/特殊符号的源 DWG 拷贝至纯 ASCII 临时沙箱目录 `staged_in.dwg` 运行 `accoreconsole.exe`，再将产出文件拷贝回目标沙箱路径，避免 `ANSI_936` 脚本编码冲突并确保原文件绝对只读。

## 3. 核心职责拆分

- **accoreconsole + AutoLISP**：
  - DWG -> DXF 转换（供 Python `ezdxf` 高速解析图元、块与文字）
  - 枚举 Layout、检测缺失 SHX 字体 (`FONTALT`)、检测未解析 XREF 外部参照
  - 按图框区域 `_.WBLOCK` 拆出独立单张 DWG
  - 调用 `_.PLOT` 输出 PDF/PNG 截面图
- **ezdxf (Python 纯内存)**：
  - 针对已转换的 DXF 高速解析 `INSERT` 属性块 (`ATTRIB`)、`TEXT`/`MTEXT` 与闭合图框坐标，无需每次启动 AutoCAD 进程。
