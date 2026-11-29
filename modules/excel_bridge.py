"""Excel 自动化基础适配器。

核心选型结论：
1. .xls 旧格式及需要 100% 保留原有图片、图形、公式、打印设置的 .xlsx 文件写入，使用 Microsoft Excel COM (DispatchEx)。
2. 纯只读高速扫描元数据与表头探测可使用 openpyxl (.xlsx) 与 xlrd (.xls)。
3. 任何正式写入动作必须先通过 SafetyGuard 检查并由 BackupManager 创建备份。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from core.config import ExcelConfig
from core.security import BackupManager, SafetyGuard


@dataclass
class WorkbookSummary:
    file_path: str
    file_format: str
    sheet_names: List[str]
    engine_recommended: str


class ExcelBridge:
    """Excel 文件读取与 COM 安全写入基座。"""

    def __init__(
        self,
        config: ExcelConfig,
        safety_guard: Optional[SafetyGuard] = None,
        backup_manager: Optional[BackupManager] = None,
    ) -> None:
        self.config = config
        self.safety_guard = safety_guard
        self.backup_manager = backup_manager

    def inspect_workbook_readonly(self, file_path: str | Path) -> WorkbookSummary:
        """只读探测工作簿格式与工作表列表（不触发任何文件修改）。"""
        p = Path(file_path)
        if not p.is_file():
            raise FileNotFoundError(f"Excel 文件不存在: {p}")

        ext = p.suffix.lower()
        if ext in {".xlsx", ".xlsm"}:
            import openpyxl

            wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
            try:
                sheets = list(wb.sheetnames)
            finally:
                wb.close()
            return WorkbookSummary(
                file_path=str(p),
                file_format=ext,
                sheet_names=sheets,
                engine_recommended="Excel COM (写回保真) / openpyxl (只读扫描)",
            )
        if ext == ".xls":
            import xlrd

            wb = xlrd.open_workbook(str(p), on_demand=True)
            try:
                sheets = list(wb.sheet_names())
            finally:
                wb.release_resources()
            return WorkbookSummary(
                file_path=str(p),
                file_format=ext,
                sheet_names=sheets,
                engine_recommended="Excel COM (写回与读图) / xlrd (只读表扫描)",
            )
        raise ValueError(f"不支持的 Excel 文件后缀: {ext}")

    def prepare_safe_write(
        self, target_path: str | Path, *, task_id: Optional[str] = None
    ) -> Optional[Path]:
        """写入前强制执行只读区拦截与先备份策略。"""
        if self.safety_guard is not None:
            self.safety_guard.assert_writable(target_path, operation="excel_write")
        if self.backup_manager is not None and Path(target_path).is_file():
            return self.backup_manager.create_backup(target_path, task_id=task_id)
        return None
