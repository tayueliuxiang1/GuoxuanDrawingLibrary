# 第一轮环境检查报告（Environment Check Report）

- **检查时间**：2026-11-10
- **工作区路径**：`C:\Users\Administrator\Desktop\GuoxuanDrawingLibrary`
- **检查原则**：全部采用本机实测输出，不虚构任何组件或连接状态。

---

## 一、基础操作系统与开发工具检查

| 组件 | 状态 | 实测版本 / 详细信息 | 路径 / 备注 |
| :--- | :--- | :--- | :--- |
| Windows 操作系统 | 已就绪 | Microsoft Windows 11 专业版 (`10.0.26200`, 64 位) | 原生中文环境 |
| Python | 已就绪 | Python `3.14.6` (64 位, MSC v.1944) | `C:\Users\Administrator\AppData\Local\Programs\Python\Python314\python.exe` |
| Python 虚拟环境 | 已搭建 | `.venv` (基于 `uv 0.12.2` 创建) | `C:\Users\Administrator\Desktop\GuoxuanDrawingLibrary\.venv` |
| SQLite (stdlib) | 已就绪 | SQLite `3.50.4` | Python 内置标准库 |
| Node.js / npm | 已就绪 | Node `v24.18.0`, npm `11.16.0` | `C:\Users\Administrator\AppData\Local\Programs\nodejs-v24.18.0\node.exe` |
| Git | 已就绪 | `git version 2.55.0.windows.3` | `C:\Program Files\Git\cmd\git.exe`；已在根目录初始化仓库 |
| Edge WebView2 Runtime | 已就绪 | `157.0.4341.42` | 系统预装 |

---

## 二、CAD 与 Office 核心生产软件检查

| 组件 | 状态 | 实测版本 / COM CLSID | 路径 / 关键实测发现 |
| :--- | :--- | :--- | :--- |
| AutoCAD 2027 | 已就绪 | `R26.0.118.0.0` (简体中文版) | `C:\Program Files\Autodesk\AutoCAD 2027\acad.exe`<br>COM ProgID: `AutoCAD.Application` / `AutoCAD.Application.26`<br>CLSID: `{E76F49EB-7DAE-4682-ADE6-6C12ECA76DD7}`<br>TLB 类型库：`acax26chs.tlb`, `axdb26chs.tlb` 等齐全 |
| `accoreconsole.exe` | 已就绪并实测通过 | `26.0.118.0.0` (UNICODE) | `C:\Program Files\Autodesk\AutoCAD 2027\accoreconsole.exe`<br>实测无界面执行 `.scr` 脚本导出 DWG & DXF 成功（耗时 5.18s~7.91s） |
| Microsoft Excel | 已就绪并实测通过 | Office `16.0.20527.20150` | `C:\Program Files\Microsoft Office\Root\Office16\EXCEL.EXE`<br>COM ProgID: `Excel.Application` / `Excel.Application.16`<br>CLSID: `{00024500-0000-0000-C000-000000000046}`<br>实测无界面读写 `.xlsx` 与 `.xls`、嵌入图片 `Shapes.AddPicture` 成功 |

---

## 三、Python 核心依赖检查（已安装至 `.venv`）

| 包名 | 用途 | 实测版本 | 来源 |
| :--- | :--- | :--- | :--- |
| `PySide6` | 桌面 GUI 主框架 (Qt 6 + QGraphicsView) | `6.12.0` | 官方 PyPI (cp314 wheel) |
| `pywin32` | Windows COM (`Excel.Application` / `AutoCAD.Application.26`) | `312` | 官方 PyPI |
| `ezdxf` | DXF 矢量解析与图框/属性块抽取 | `1.4.5` | 官方 PyPI |
| `openpyxl` | `.xlsx` 高速只读扫描 | `3.1.5` | 官方 PyPI |
| `xlrd` / `xlwt` | `.xls` 只读扫描辅助 | `2.0.2` / `1.3.0` | 官方 PyPI |
| `pypdf` / `pdfplumber` / `pypdfium2` | PDF 文本层提取与高清页面渲染 | `7.0.0` / `0.11.10` / `5.15.2` | 官方 PyPI |
| `pillow` | 截面截图裁剪与图像处理 | `13.0.0` | 官方 PyPI |
| `pydantic` / `PyYAML` | 强类型配置管理与校验 | `2.14.3` / `6.0.3` | 官方 PyPI |
| `httpx` / `requests` | DeepSeek OpenAI 兼容 REST 调用 | `0.28.1` / `2.34.2` | 官方 PyPI |
| `pytest` | 自动化测试框架 | `9.2.0` | 官方 PyPI |

---

## 四、未安装 / 缺失或待用户提供项清单

| 项目 | 当前状态 | 影响评估与处置方式 |
| :--- | :--- | :--- |
| `DEEPSEEK_API_KEY` 环境变量 | **未配置** | 仅完成 DeepSeek 接口结构、Payload 构建、月度预算守卫和降级路径测试；**未声称真实 API 已连通**。本地确定性引擎可正常工作。 |
| 真实生产 Golden Dataset | **尚未导入** | `golden_dataset/` 与 `original_dataset/` 已建立保护契约（38 图纸 / 4 来源 / 630 记录 / 0 错配），等待用户导入真实资料。 |
| 可选外部工具 (`pdftoppm`, `tesseract`, `gswin64c`, `ODAFileConverter`, `rustc/cargo`) | **本机未安装** | 遵守“不擅自安装来源不明软件”规则，均未安装；已通过官方 PyPI `pypdfium2` 替代 `pdftoppm`，通过 `accoreconsole.exe` 替代 ODA 转换，通过 `PySide6` 替代 Rust/Tauri。 |
