# Excel 模板识别与保真写回规范

## 1. 常见工程图纸目录表头别名词典

- **图号 (`drawing_no`)**：`图号`, `图纸编号`, `图样代号`, `代号`, `Drawing No`, `DWG NO`, `No.`
- **图名 (`drawing_title`)**：`图名`, `图纸名称`, `名称`, `Title`, `Drawing Name`
- **版本 (`revision`)**：`版本`, `版次`, `Rev`, `Revision`
- **截面图 (`section_image`)**：`截面图`, `缩略图`, `示意图`, `截面`, `Preview`, `Thumbnail`

## 2. COM 无界面安全执行要点

1. 必须在独立 STA 线程中调用 `pythoncom.CoInitialize()` / `CoUninitialize()`，避免与 PySide6 主事件循环冲突。
2. 必须设置 `Visible = False`, `DisplayAlerts = False`, `ScreenUpdating = False`。
3. 操作完毕务必放在 `try...finally` 中关闭 `Workbook` 并调用 `excel.Quit()` 释放 `EXCEL.EXE` 进程。
4. 插入截面图片时通过 `ShapeRange.LockAspectRatio = True` 按单元格内边距居中等比缩放，并设置 `Placement = 1`（`xlMoveAndSize`，随单元格移动与调整大小）。
