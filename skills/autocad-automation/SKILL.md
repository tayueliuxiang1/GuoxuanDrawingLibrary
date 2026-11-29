---
name: autocad-automation
description: >-
  AutoCAD 2027 底层自动化专业 Skill。负责 AutoCAD 环境检测、accoreconsole 批处理调度、
  AutoLISP 脚本生成与执行、DWG/DXF 解析、Layout 识别、图框与属性块读取、字体与外部参照
  (XREF) 检测以及 CAD 执行错误诊断。
---

# autocad-automation（AutoCAD 自动化底层能力）

本 Skill 封装针对本机 **AutoCAD 2027 简体中文版 (R26.0)** 的可靠自动化操作范式与错误排查策略。

## 关键环境实证规范

1. **首选引擎**：`C:\Program Files\Autodesk\AutoCAD 2027\accoreconsole.exe`（无界面核心控制台，单次启动实测约 5~8 秒，稳健导出 DXF / WBLOCK / 打印 PDF / 提取属性）。
2. **备用引擎**：`AutoCAD.Application.26` COM 接口（仅在需要完整 GUI 上下文或特殊插件命令时使用）。
3. **跨语言命令前缀**：本机为 AutoCAD 2027 中文版，所有 `.scr` 与 LISP `(command ...)` **必须使用下划线全球命令名**（例如 `_.SAVEAS`, `_.DXFOUT`, `_.LAYOUT`, `_.WBLOCK`, `_.QUIT _Y`）。
4. **结构化数据交换**：切勿依赖解析混杂 UTF-16LE/ANSI_936 的控制台 stdout；必须由 AutoLISP 直接将结果写入临时 UTF-8/文本交换文件，并传递 `stdin=DEVNULL` 及 `/isolate` 隔离配置。
5. **只读保护**：操作前必须将原 DWG 复制到临时沙箱工作目录执行，绝不直接以可写模式开启原始图纸。

## 参考规范与脚本工具

- AutoCAD 2027 自动化与避坑指南：[autocad_2027_notes.md](./references/autocad_2027_notes.md)
- AutoLISP 脚本模板生成器：[generate_lisp_inspect.py](./scripts/generate_lisp_inspect.py)
