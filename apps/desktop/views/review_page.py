"""图纸审核工作台（ReviewPage — 三栏精简聚焦与连续审核版）。

布局与交互：
1. 顶部精简操作栏 + 批次聚焦条 + 左/右侧栏折叠开关。
2. 左侧 (~20%)：简洁图纸列表（勾选、图号、审核状态、主要异常），支持按状态与关键字即时检索。
3. 中间 (~55%)：高清预览画布 DrawingCanvasView（缩放/平移/1:1/ROI 叠加）及本地打开/定位原件。
4. 右侧 (~25%)：默认精简核心审核表单（当前状态/异常引导、图号、图名、材质冲突来源与采用材质、
   会签/作废处置、备注、「确认并保存」「上一张」「下一张」连续审核流）；
   所有深度技术证据（元数据汇总、双轨候选、原生文字、OCR/格网/审校日志、审核历史）均收纳入
   默认折叠的「详细识别依据 ▼」区块，按需展开不打扰日常审核。
"""

from __future__ import annotations

from time import perf_counter
from core.issue_labels import issue_type_cn, origin_zone_cn, split_location_brief
from core.user_facing_error import UserFacingError
from apps.desktop.views.read_jobs import LatestRead
from apps.desktop.views.business_panel import BusinessFieldsPanel
from apps.desktop.views.review_reads import ReviewReadCache

from hashlib import sha256
from io import BytesIO
import json
import math
import os
import re
import traceback
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Dict, List, NamedTuple, Optional

import numpy as np
from PySide6.QtCore import QEvent, QEventLoop, QPoint, QRect, QSettings, QSize, Qt, Signal, QTimer
from PySide6.QtGui import (
    QBrush, QColor, QFont, QIcon, QImage, QKeySequence, QPainter, QPen, QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QGraphicsPixmapItem,
    QGraphicsRectItem,
    QGraphicsScene,
    QGraphicsSimpleTextItem,
    QGraphicsView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QInputDialog,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRubberBand,
    QScrollArea,
    QSplitter,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from apps.desktop.context import AppContext
from apps.desktop.error_display import (
    explain_failure, friendly_error, friendly_exception, friendly_reasons, friendly_task_stage,
)
from apps.desktop.theme import COLOR_DANGER, COLOR_SUCCESS, COLOR_WARNING
from apps.desktop.views.file_actions import open_or_locate_local_file
from apps.desktop.views.preview_image import read_preview_pixmap, show_section_comparison
from apps.desktop.widgets.inline_status_banner import InlineStatusBanner
from apps.desktop.widgets.toast_banner import show_toast
from apps.desktop.views.workers import VoidWorker, DrawingProcessWorker, ReviewBlockedPurgeWorker
from core.agent import AgentExecutionReport, AgentTaskMode, AgentTaskRequest
from core.database import (
    ADMISSION_STATUS_APPROVED,
    ADMISSION_STATUS_FAILED,
    ADMISSION_STATUS_VOID,
    LOCKED_REVIEW_STATUSES,
    utc_now_iso,
)
from modules.drawing_organizer import (
    format_organize_status_label,
    format_single_type_display,
    organize_library_drawings,
)
from modules.void_detector import (
    VOID_STATUS_CONFIRMED,
    VOID_STATUS_SUSPECTED,
    VOID_STATUS_VALID,
    format_void_evidence_summary,
    format_void_status_label,
    normalize_void_status,
    parse_void_evidence,
)

_THUMB_CACHE_MAX = 256

STATUS_DISPLAY_MAP: Dict[str, str] = {
    "reviewing": "审校中",
    "auto_confirmed": "预确认",
    "pending_review": "待审核",
    "confirmed": "已确认",
    "void": "作废图纸",
    "rejected": "已驳回",
    "review_blocked": "审校阻断",
    "needs_reconcile": "待人工核对",
    "superseded": "旧版归档",
}

MIN_MANUAL_CROP_PX = 16


def clamp_crop_bbox(x1, y1, x2, y2, img_w: int, img_h: int) -> Optional[List[int]]:
    """把任意两角点收敛到原图像素范围；小于 16px 的误触直接过滤。"""
    try:
        img_w, img_h = int(img_w), int(img_h)
        left, right = sorted((float(x1), float(x2)))
        top, bottom = sorted((float(y1), float(y2)))
    except (TypeError, ValueError, OverflowError):
        return None
    if img_w <= 0 or img_h <= 0:
        return None
    ix1 = max(0, min(img_w, int(math.floor(left))))
    iy1 = max(0, min(img_h, int(math.floor(top))))
    ix2 = max(0, min(img_w, int(math.ceil(right))))
    iy2 = max(0, min(img_h, int(math.ceil(bottom))))
    if ix2 - ix1 < MIN_MANUAL_CROP_PX or iy2 - iy1 < MIN_MANUAL_CROP_PX:
        return None
    return [ix1, iy1, ix2, iy2]


def _rect_bbox(rect) -> List[float]:
    if hasattr(rect, "x") and hasattr(rect, "width"):
        x, y, w, h = rect.x(), rect.y(), rect.width(), rect.height()
        return [float(x), float(y), float(x) + float(w), float(y) + float(h)]
    if isinstance(rect, (list, tuple)) and len(rect) == 4:
        return [float(v) for v in rect]
    raise ValueError("无效的框选区域")


def _drawing_meta(row: Dict[str, Any]) -> Dict[str, Any]:
    try:
        data = json.loads((row or {}).get("metadata_json") or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


class DrawingCanvasView(QGraphicsView):
    """基于 QGraphicsView 的高帧率图纸缩放、平移与边界/ROI 叠加画布。"""

    crop_rect_selected = Signal(QRect)
    crop_mode_changed = Signal(bool)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self.setRenderHint(QPainter.Antialiasing, True)
        self.setRenderHint(QPainter.SmoothPixmapTransform, True)
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setTransformationAnchor(QGraphicsView.AnchorUnderMouse)
        self.setBackgroundBrush(QBrush(QColor("#FFFFFF")))
        self._scene = QGraphicsScene(self)
        self.setScene(self._scene)
        self._overlay_items: List[Any] = []
        self._pixmap_item: Optional[QGraphicsPixmapItem] = None
        self._show_overlays = True
        self._has_valid_preview = False
        self._user_adjusted_view = False
        self._last_fit_m11: Optional[float] = None
        self._crop_mode = False
        self._crop_origin: Optional[QPoint] = None
        self._crop_band: Optional[QRubberBand] = None
        self._source_image_path = ""
        self.show_placeholder()

    @staticmethod
    def _is_pixmap_effectively_blank(pix: QPixmap) -> bool:
        """检测加载出的位图是否为全白或无有效几何线条的空白图像。"""
        if pix.isNull() or pix.width() <= 0 or pix.height() <= 0:
            return True
        img = pix.toImage()
        if img.hasAlphaChannel():
            # 先合成白底；直接丢弃 alpha 会把透明底黑线误识别为整张纯黑。
            background = QImage(img.size(), QImage.Format_RGB888)
            background.fill(Qt.white)
            painter = QPainter(background)
            painter.drawImage(0, 0, img)
            painter.end()
            img = background
        else:
            img = img.convertToFormat(QImage.Format_RGB888)
        w, h = int(img.width()), int(img.height())
        bpl = int(img.bytesPerLine())
        if w <= 0 or h <= 0 or bpl < w * 3:
            return True
        ptr = img.constBits()
        arr = np.frombuffer(ptr, dtype=np.uint8, count=bpl * h)
        rgb = arr.reshape((h, bpl))[:, : w * 3].reshape((h, w, 3))
        bg = rgb[0, 0].astype(np.int16)
        diff = np.max(np.abs(rgb.astype(np.int16) - bg), axis=2)
        non_bg = int(np.count_nonzero(diff >= 12))
        return non_bg < 8

    def has_valid_preview(self) -> bool:
        return bool(self._has_valid_preview and self._pixmap_item is not None)

    def show_placeholder(self, text: str = "请在左侧选择图纸查看预览") -> None:
        if self._crop_mode:
            self.set_crop_mode(False)
        self._scene.clear()
        self._overlay_items.clear()
        self._pixmap_item = None
        self._source_image_path = ""
        self._has_valid_preview = False
        self._user_adjusted_view = False
        self._last_fit_m11 = None
        self.resetTransform()
        self._scene.setSceneRect(0, 0, 840, 594)
        border = QGraphicsRectItem(20, 20, 800, 554)
        border.setPen(QPen(QColor("#CBD5E1"), 2))
        border.setBrush(QBrush(QColor("#F8FAFC")))
        self._scene.addItem(border)
        hint = QGraphicsSimpleTextItem(text)
        hint.setFont(QFont("Microsoft YaHei UI", 11))
        hint.setBrush(QBrush(QColor("#64748B")))
        hw = float(hint.boundingRect().width())
        hh = float(hint.boundingRect().height())
        hint.setPos(max(36.0, (840.0 - hw) / 2.0), max(40.0, (594.0 - hh) / 2.0))
        self._scene.addItem(hint)
        self.fitInView(self._scene.sceneRect(), Qt.KeepAspectRatio)

    def load_preview(
        self,
        image_path: str,
        *,
        frame_norm_bbox: Optional[List[float]] = None,
        title_norm_bbox: Optional[List[float]] = None,
        prepared_image: Optional[QImage] = None,
        title_is_hint: bool = False,
    ) -> bool:
        p = Path(image_path) if image_path else None
        if not p or not p.is_file():
            self.show_placeholder("当前图纸暂无图纸预览（可点击上方「打开拆分图纸」或「定位源文件」）")
            return False

        pix = QPixmap.fromImage(prepared_image) if prepared_image is not None else read_preview_pixmap(p)
        if pix.isNull():
            self.show_placeholder("预览图加载失败（可点击上方「打开拆分图纸」或「定位源文件」）")
            return False

        if self._is_pixmap_effectively_blank(pix):
            self.show_placeholder("暂无可用图纸预览（预览图为空白，可点击「打开拆分图纸」查看原图）")
            return False

        self.set_preview_pixmap(pix, frame_norm_bbox=frame_norm_bbox,
                                title_norm_bbox=title_norm_bbox, title_is_hint=title_is_hint)
        self._source_image_path = str(p.resolve())
        return True

    def set_preview_pixmap(
        self,
        pix: QPixmap,
        *,
        frame_norm_bbox: Optional[List[float]] = None,
        title_norm_bbox: Optional[List[float]] = None,
        title_is_hint: bool = False,
    ) -> None:
        """Display an already loaded full-resolution image."""
        if self._crop_mode:
            self.set_crop_mode(False)
        self._scene.clear()
        self._overlay_items.clear()
        self._pixmap_item = None
        self._has_valid_preview = False
        self._user_adjusted_view = False
        self._last_fit_m11 = None
        self.resetTransform()
        self._pixel_hash = None
        self._source_image_path = ""
        pix = QPixmap(pix)
        pix.setDevicePixelRatio(1.0)
        w, h = pix.width(), pix.height()
        self._scene.setSceneRect(0, 0, w, h)
        pix_item = QGraphicsPixmapItem(pix)
        pix_item.setTransformationMode(Qt.SmoothTransformation)
        pix_item.setZValue(0.0)
        self._scene.addItem(pix_item)
        self._pixmap_item = pix_item
        self._has_valid_preview = True

        frame_norm_bbox = self._valid_normalized_box(frame_norm_bbox)
        title_norm_bbox = self._valid_normalized_box(title_norm_bbox)
        if frame_norm_bbox:
            fx1, fy1, fx2, fy2 = (float(v) for v in frame_norm_bbox)
            if 0.0 <= fx1 < fx2 <= 1.0 and 0.0 <= fy1 < fy2 <= 1.0:
                rect_item = QGraphicsRectItem(fx1 * w, fy1 * h, (fx2 - fx1) * w, (fy2 - fy1) * h)
                rect_item.setPen(QPen(QColor("#16A34A"), 3, Qt.SolidLine))
                rect_item.setBrush(QBrush(QColor(22, 163, 74, 15)))
                rect_item.setZValue(10.0)
                rect_item.setVisible(self._show_overlays)
                self._scene.addItem(rect_item)
                self._overlay_items.append(rect_item)

                tag = QGraphicsSimpleTextItem(f"图框边界 [{fx1:.2f},{fy1:.2f}→{fx2:.2f},{fy2:.2f}]")
                tag.setFont(QFont("Microsoft YaHei UI", 10, QFont.Bold))
                tag.setBrush(QBrush(QColor(COLOR_SUCCESS)))
                tag.setPos(fx1 * w + 6, max(4.0, fy1 * h - 22))
                tag.setZValue(11.0)
                tag.setVisible(self._show_overlays)
                self._scene.addItem(tag)
                self._overlay_items.append(tag)

        if title_norm_bbox:
            tx1, ty1, tx2, ty2 = (float(v) for v in title_norm_bbox)
            if 0.0 <= tx1 < tx2 <= 1.0 and 0.0 <= ty1 < ty2 <= 1.0:
                roi_item = QGraphicsRectItem(tx1 * w, ty1 * h, (tx2 - tx1) * w, (ty2 - ty1) * h)
                roi_item.setPen(QPen(QColor("#64748B" if title_is_hint else "#2563EB"), 3, Qt.DashLine))
                roi_item.setBrush(QBrush(QColor(100,116,139,8) if title_is_hint else QColor(37,99,235,24)))
                roi_item.setZValue(10.0)
                roi_item.setVisible(self._show_overlays)
                self._scene.addItem(roi_item)
                self._overlay_items.append(roi_item)

                label="候选标题区（非硬排除）" if title_is_hint else "标题栏区域"
                rtag = QGraphicsSimpleTextItem(f"{label} [{tx1:.2f},{ty1:.2f}→{tx2:.2f},{ty2:.2f}]")
                rtag.setFont(QFont("Microsoft YaHei UI", 10, QFont.Bold))
                rtag.setBrush(QBrush(QColor("#1D4ED8")))
                rtag.setPos(tx1 * w + 6, max(4.0, ty1 * h - 22))
                rtag.setZValue(11.0)
                rtag.setVisible(self._show_overlays)
                self._scene.addItem(rtag)
                self._overlay_items.append(rtag)

        self.fit_to_view()
        self.viewport().update()

    def set_dimension_annotations(self,evidence,meta):
        if not self._has_valid_preview or not evidence.get('subject_verified'):return
        scene=self._scene.sceneRect();width,height=scene.width(),scene.height()
        frame=meta.get('frame_bbox') or {}
        normalized=meta.get('frame_norm_bbox')
        def point(value):
            x,y=value
            if evidence.get('coordinate_space')=='preview_pixels':
                scope=evidence.get('scope_bbox')
                return x/scope[2],y/scope[3]
            if not normalized or not frame:return None
            return (normalized[0]+(x-frame['x1'])/(frame['x2']-frame['x1'])*(normalized[2]-normalized[0]),
                    normalized[3]-(y-frame['y1'])/(frame['y2']-frame['y1'])*(normalized[3]-normalized[1]))
        subject=evidence.get('subject_bbox')
        if subject:
            try:
                first=point(subject[:2] if evidence.get('coordinate_space')=='preview_pixels' else [subject[0],subject[3]])
                second=point(subject[2:] if evidence.get('coordinate_space')=='preview_pixels' else [subject[2],subject[1]])
                if first and second and all(0<=v<=1 for v in (*first,*second)):
                    rectangle=self._scene.addRect(first[0]*width,first[1]*height,
                        (second[0]-first[0])*width,(second[1]-first[1])*height,
                        QPen(QColor('#16A34A'),2,Qt.DashLine))
                    tag=QGraphicsSimpleTextItem('尺寸归属主体')
                    tag.setPos(first[0]*width,max(0,first[1]*height-20))
                    tag.setBrush(QBrush(QColor('#15803D')))
                    self._scene.addItem(tag)
                    for item in (rectangle,tag):
                        item.setZValue(14);item.setVisible(self._show_overlays);self._overlay_items.append(item)
            except (KeyError,TypeError,ValueError,ZeroDivisionError):pass
        for axis,label in (('width_mm','总宽'),('height_mm','总高')):
            selected=(evidence.get('selected_annotations') or {}).get(axis)
            if not selected:continue
            try:
                first,second=point(selected['p1']),point(selected['p2'])
                if first is None or second is None or any(not 0<=v<=1 for v in (*first,*second)):continue
                line=self._scene.addLine(first[0]*width,first[1]*height,second[0]*width,second[1]*height,
                    QPen(QColor('#D97706'),4,Qt.DashLine))
                tag=QGraphicsSimpleTextItem(f"{label}取值：{selected['value_mm']} mm")
                tag.setPos(first[0]*width,first[1]*height);tag.setBrush(QBrush(QColor(COLOR_WARNING)))
                self._scene.addItem(tag)
                for item in (line,tag):
                    item.setZValue(15);item.setVisible(self._show_overlays);self._overlay_items.append(item)
            except (KeyError,TypeError,ValueError,ZeroDivisionError):continue

    @staticmethod
    def _valid_normalized_box(box):
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            return None
        try:
            x1, y1, x2, y2 = (float(v) for v in box)
        except (TypeError, ValueError, OverflowError):
            return None
        if 0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1:
            return [x1, y1, x2, y2]
        return None

    def set_overlays_visible(self, visible: bool) -> None:
        self._show_overlays = bool(visible)
        for item in self._overlay_items:
            item.setVisible(self._show_overlays)

    # ------------------------------------------------------------------
    # 手动框选截面图：十字光标 + 半透明选框 + 原图像素坐标映射
    # ------------------------------------------------------------------

    def source_image_path(self) -> str:
        """当前画布绑定的原始高清渲染图路径（不是屏幕截图）。"""
        return self._source_image_path

    def displayed_image(self) -> QImage:
        return self._pixmap_item.pixmap().toImage() if self.has_valid_preview() else QImage()

    def displayed_sha256(self):
        if not self.has_valid_preview():
            return None
        if self._pixel_hash is None:
            image = self.displayed_image().convertToFormat(QImage.Format_RGBA8888)
            digest = sha256(f"{image.width()}x{image.height()}:".encode("ascii"))
            digest.update(image.constBits())
            self._pixel_hash = digest.hexdigest()
        return self._pixel_hash

    def is_crop_mode(self) -> bool:
        return self._crop_mode

    def set_crop_mode(self, enabled: bool) -> None:
        enabled = bool(enabled) and self.has_valid_preview()
        if enabled == self._crop_mode:
            return
        self._crop_mode = enabled
        self._crop_origin = None
        if self._crop_band is not None:
            self._crop_band.hide()
            self._crop_band.deleteLater()
            self._crop_band = None
        if enabled:
            self.setCursor(Qt.CrossCursor)
            self.setDragMode(QGraphicsView.NoDrag)
        else:
            self.unsetCursor()
            self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.crop_mode_changed.emit(enabled)

    def crop_bbox_from_scene(self, x1: float, y1: float, x2: float, y2: float) -> Optional[List[int]]:
        scene = self._scene.sceneRect()
        return clamp_crop_bbox(x1, y1, x2, y2, int(scene.width()), int(scene.height()))

    def mousePressEvent(self, event) -> None:
        if self._crop_mode and event.button() == Qt.RightButton:
            self.set_crop_mode(False)
            event.accept()
            return
        if self._crop_mode and event.button() == Qt.LeftButton:
            self._crop_origin = event.position().toPoint()
            self._crop_band = QRubberBand(QRubberBand.Rectangle, self.viewport())
            self._crop_band.setGeometry(QRect(self._crop_origin, QSize(0, 0)))
            self._crop_band.show()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:
        if self._crop_mode and self._crop_origin is not None and self._crop_band is not None:
            self._crop_band.setGeometry(QRect(self._crop_origin, event.position().toPoint()).normalized())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        if self._crop_mode and event.button() == Qt.LeftButton and self._crop_origin is not None:
            top = self.mapToScene(self._crop_origin)
            bottom = self.mapToScene(event.position().toPoint())
            self._crop_origin = None
            if self._crop_band is not None:
                self._crop_band.hide()
                self._crop_band.deleteLater()
                self._crop_band = None
            bbox = self.crop_bbox_from_scene(top.x(), top.y(), bottom.x(), bottom.y())
            self.set_crop_mode(False)
            if bbox:
                self.crop_rect_selected.emit(
                    QRect(bbox[0], bbox[1], bbox[2] - bbox[0], bbox[3] - bbox[1])
                )
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event) -> None:
        if event.key() == Qt.Key_Escape and self._crop_mode:
            self.set_crop_mode(False)
            event.accept()
            return
        super().keyPressEvent(event)

    def fit_to_view(self) -> None:
        if not self._scene.sceneRect().isEmpty():
            self._user_adjusted_view = False
            self.fitInView(self._scene.sceneRect(), Qt.KeepAspectRatio)
            self._last_fit_m11 = float(self.transform().m11())

    def reset_zoom_1to1(self) -> None:
        self._user_adjusted_view = True
        self.resetTransform()
        self.centerOn(self._scene.sceneRect().center())

    def zoom_by(self, factor: float) -> None:
        cur_scale = abs(float(self.transform().m11()))
        next_scale = cur_scale * float(factor)
        if next_scale < 0.02 or next_scale > 30.0:
            return
        self._user_adjusted_view = True
        self.scale(factor, factor)

    def wheelEvent(self, event) -> None:
        factor = 1.15 if event.angleDelta().y() > 0 else 1 / 1.15
        self.zoom_by(factor)

    def mouseDoubleClickEvent(self, event) -> None:
        """双击画布一键复位自适应缩放"""
        if event.button() == Qt.LeftButton:
            self.fit_to_view()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        if self._has_valid_preview and not self._user_adjusted_view:
            cur_m11 = float(self.transform().m11())
            if self._last_fit_m11 is None or abs(cur_m11 - self._last_fit_m11) < 1e-4:
                self.fit_to_view()
        elif not self._has_valid_preview and not self._scene.sceneRect().isEmpty():
            self.fitInView(self._scene.sceneRect(), Qt.KeepAspectRatio)


def _format_track_label(cand: Dict[str, Any]) -> str:
    track = str(cand.get("track", "structured") or "structured")
    level = str(cand.get("code_level", "full_drawing_no") or "")
    level_map = {
        "full_drawing_no": "完整图号",
        "project_plus_part_name": "项目+零件",
        "project_prefix_only": "仅项目前缀",
        "chinese_prefix_code": "中字头编码",
    }
    prefix = "Track A" if track == "structured" else "Track B"
    return f"{prefix}({level_map.get(level, level or '其他')})"


def _persist_manual_section(db, row: dict, *, meta: Dict[str, Any], path: str) -> None:
    with db.connect() as conn:
        cursor = conn.execute(
            "UPDATE drawings SET section_image_path=?, metadata_json=?, updated_at=? "
            "WHERE id=? AND version=? AND section_image_path IS ? AND metadata_json IS ?",
            (str(path or ""), json.dumps(meta, ensure_ascii=False), utc_now_iso(),
             row["id"], row["version"], row.get("section_image_path"), row.get("metadata_json")),
        )
        if cursor.rowcount != 1:
            raise ValueError("截面或图纸版本已变化，请重新载入后框选")


def apply_manual_section_crop(
    db,
    drawing_id: int,
    rect,
    *,
    source_path: str | Path = "",
    displayed_image: Optional[QImage] = None,
    display_sha256: Optional[str] = None,
    displayed_path: Optional[str] = None,
    expected_drawing_version: Optional[int] = None,
    output_path: Optional[str | Path] = None,
) -> Dict[str, Any]:
    """从原始高清渲染图无损裁剪并落盘，更新 drawings 截面图路径与人工框选元数据。"""
    from core.hashing import sha256_file
    from modules.section_preview import RULE as SECTION_RULE, PDF_SECTION_RULE
    from modules.section_regions import KEY, append_crop, cad_display_transform, publish_section_image, read_regions

    row = db.get_drawing(int(drawing_id))
    if not row:
        raise ValueError("图纸记录不存在，无法框选截面图")
    if expected_drawing_version is not None and int(row["version"]) != expected_drawing_version:
        raise ValueError("图纸版本已变化，请重新载入后框选")
    meta = _drawing_meta(row)
    regions = read_regions(meta, row)
    x1, y1, x2, y2 = _rect_bbox(rect)
    from PIL import Image, ImageOps
    if displayed_image is None:
        src = Path(source_path or "")
        if not src.is_file():
            raise ValueError("原始高清预览图不存在，无法框选截面图")
        with Image.open(src) as raw:
            image = ImageOps.exif_transpose(raw).convert("RGBA")
        bbox = clamp_crop_bbox(x1, y1, x2, y2, *image.size)
        if bbox:
            region = image.crop(tuple(bbox))
    else:
        bbox = clamp_crop_bbox(x1, y1, x2, y2, displayed_image.width(), displayed_image.height())
        if bbox:
            left, top, right, bottom = bbox
            crop = displayed_image.copy(left, top, right - left, bottom - top)
            crop = crop.convertToFormat(QImage.Format_RGBA8888)
            region = Image.frombytes("RGBA", (crop.width(), crop.height()), bytes(crop.constBits()),
                                     "raw", "RGBA", crop.bytesPerLine())
    if not bbox:
        raise ValueError("框选区域过小（<16px）或完全越界，已忽略")
    section = Image.new("RGB", region.size, "white")
    section.paste(region, mask=region.getchannel("A"))

    if output_path is None:
        unit_id = str(row.get("unit_id") or f"drawing_{drawing_id}")
        safe_unit = re.sub(r"[^A-Za-z0-9_.-]", "_", unit_id) or f"drawing_{drawing_id}"
        db_file = Path(db.db_path).resolve()
        cache_dir = db_file.parent / (db_file.name + ".section-cache")
        output = cache_dir / f"{safe_unit}_{uuid.uuid4().hex}_manual_section.png"
    else:
        output = Path(output_path).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.stem + "." + uuid.uuid4().hex + ".png")
    try:
        section.save(temporary, "PNG")
        output = publish_section_image(temporary, output)
    finally:
        temporary.unlink(missing_ok=True)
    digest = sha256_file(output)
    displayed_path = displayed_path or str(source_path or "")
    file_digest = None
    if displayed_path:
        try:
            file_digest = sha256_file(Path(displayed_path))
        except OSError:
            pass
    evidence = meta.get("recognition_evidence") or {}
    full_preview_match = (not meta.get("manual_section_crop") and file_digest
                          and file_digest == evidence.get("preview_sha256")
                          and str(row.get("section_image_path") or "") == displayed_path
                          and row.get("file_format") in ("dwg","dxf"))
    size = (displayed_image.width(),displayed_image.height()) if displayed_image is not None else image.size
    matrix = cad_display_transform(meta, size) if full_preview_match else None
    region_record = append_crop(regions, row, bounds=bbox, path=output, crop_sha256=digest,
                                displayed_path=displayed_path, display_sha256=display_sha256,
                                displayed_file_sha256=file_digest, cad_to_display=matrix)
    meta[KEY] = regions

    evidence = meta.setdefault("recognition_evidence", {})
    if not isinstance(evidence, dict):
        evidence = {}
        meta["recognition_evidence"] = evidence
    if not meta.get("manual_section_crop") and not meta.get("manual_section_backup"):
        previous = evidence.get("section_preview") or {}
        backup = {
            "section_image_path": str(row.get("section_image_path") or ""),
            "preview_sha256": evidence.get("preview_sha256"),
            "section_preview": json.loads(json.dumps(previous)) if isinstance(previous, dict) else {},
            "profile_dimensions": json.loads(
                json.dumps(evidence.get("profile_dimensions") or {})
            ),
        }
        meta["manual_section_backup"] = backup
        if backup["section_image_path"]:
            meta["auto_section_image_path"] = backup["section_image_path"]

    cached = evidence.get("section_preview") or {}
    dimensions = dict(evidence.get("profile_dimensions") or {})
    derived = str(row.get("derived_sha256") or "")
    if not derived:
        current = (
            row.get("official_file_path")
            or row.get("staging_file_path")
            or row.get("derived_file_path")
            or ""
        )
        derived = sha256_file(current) if Path(current).is_file() else digest
    is_pdf_space = (
        dimensions.get("coordinate_space") == "preview_pixels"
        or cached.get("source_kind") in ("pdf_vector", "pdf_scan")
    )
    if is_pdf_space:
        dimensions["pdf_section_rule"] = PDF_SECTION_RULE
        dimensions["subject_verified"] = True
        dimensions["section_preview_bbox"] = list(bbox)
        if not dimensions.get("source_sha256"):
            dimensions["source_sha256"] = derived
        descriptor = {
            "rule": SECTION_RULE,
            "verified": True,
            "path": str(output),
            "sha256": digest,
            "source_sha256": derived,
            "source_kind": cached.get("source_kind") or "pdf_scan",
            "pdf_section_rule": PDF_SECTION_RULE,
            "crop_bbox": list(bbox),
            "crop_source": "manual_crop",
        }
    else:
        if dimensions.get("dimension_rule"):
            dimensions["subject_verified"] = True
            dimensions["section_preview_ready"] = True
            dimensions["section_preview_bbox"] = list(bbox)
        descriptor = {
            "rule": SECTION_RULE,
            "verified": True,
            "path": str(output),
            "sha256": digest,
            "source_sha256": derived,
            "source_kind": "manual_crop",
            "crop_bbox": list(bbox),
            "crop_source": "manual_crop",
        }
    evidence["preview_sha256"] = digest
    evidence["section_preview"] = descriptor
    evidence["profile_dimensions"] = dimensions
    meta["recognition_evidence"] = evidence
    meta["manual_section_crop"] = True
    meta["manual_section_bbox"] = list(bbox)
    meta["manual_section_display_sha256"] = display_sha256
    _persist_manual_section(db, row, meta=meta, path=str(output))
    return {"path": str(output), "bbox": list(bbox), "sha256": digest, "meta": meta,
            "region_id": region_record["region_id"]}


def restore_auto_section_crop(db, drawing_id: int) -> Optional[Dict[str, Any]]:
    """还原系统自动截面图；没有人工裁剪记录时返回 None。"""
    from core.hashing import sha256_file
    from modules.section_regions import KEY, read_regions, restore_automatic_region

    row = db.get_drawing(int(drawing_id))
    if not row:
        raise ValueError("图纸记录不存在，无法还原自动截面图")
    meta = _drawing_meta(row)
    if not meta.get("manual_section_crop"):
        return None
    backup = meta.get("manual_section_backup") or {}
    regions = read_regions(meta, row)
    restored = restore_automatic_region(regions)
    path = str(restored["legacy_view_path"] or restored["crop_path"] or "")
    if not path or not Path(path).is_file():
        raise ValueError("自动截面图缺失")
    digest = restored["legacy_view_digest"] if restored["legacy_view_path"] else restored["crop_sha256"]
    if digest and sha256_file(path) != digest:
        raise ValueError("自动截面图哈希已变化")
    meta[KEY] = regions
    evidence = meta.get("recognition_evidence") or {}
    if not isinstance(evidence, dict):
        evidence = {}
    for key in ("preview_sha256", "section_preview", "profile_dimensions"):
        if key not in backup:
            continue
        value = backup[key]
        if value in (None, "", {}):
            evidence.pop(key, None)
        else:
            evidence[key] = value
    meta["recognition_evidence"] = evidence
    for key in ("manual_section_crop", "manual_section_bbox", "manual_section_backup",
                "manual_section_display_sha256",
                "auto_section_image_path"):
        meta.pop(key, None)
    _persist_manual_section(db, row, meta=meta, path=path)
    return {"path": path, "meta": meta}


class _SectionOcrKey(NamedTuple):
    library_id: int
    drawing_id: int
    version: int
    display_sha256: str
    crop_path: str
    crop_sha256: str
    generation: int
    field_texts: tuple[str, ...]
    region_id: str
    source_sha256: str | None
    derived_sha256: str | None


class _ReviewStatusLabel(QLabel):
    def setText(self, text: str) -> None:
        super().setText(text)
        self.setVisible(bool(text))


class ReviewPage(QWidget):
    """三栏聚焦图纸审核工作台（支持批次聚焦、连续确认与上一张/下一张回看）。"""

    processing_finished = Signal(object)
    _agent_stage_signal = Signal(str)

    def __init__(
        self,
        ctx: AppContext,
        on_data_changed: Optional[Callable[[], None]] = None,
        parent=None,
        *,
        file_opener: Optional[Callable[[Path], None]] = None,
        on_view_official: Optional[Callable[[int], None]] = None,
        on_goto_ledger: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.on_data_changed = on_data_changed
        self.file_opener = file_opener
        self.on_view_official=on_view_official
        self.on_goto_ledger = on_goto_ledger
        self._last_approved_id=None

        self._current_drawing_id: Optional[int] = None
        self._current_drawing_version: Optional[int] = None
        self._current_group_versions: Dict[int, int] = {}
        self._current_review_status: str = ""
        self._current_void_status: str = VOID_STATUS_VALID
        self._current_loaded_title: str = ""
        self._current_loaded_material: str = ""
        self._current_loaded_number: str = ""
        self._current_loaded_countersigned: bool = False

        self._batch_run_id: str = ""
        self._focused_drawing_id: Optional[int] = None
        self._has_jump_scope: bool = False
        self._batch_complete_notice: bool = False
        self._nav_history: List[int] = []
        self._suppress_history_push: bool = False

        self._drawings_cache: List[Dict[str, Any]] = []
        self._native_rows_cache: List[tuple[str, str, str]] = []
        self._is_processing: bool = False
        self._worker: Optional[DrawingProcessWorker] = None
        self._cleanup_worker: Optional[VoidWorker] = None
        self._purge_worker: Optional[ReviewBlockedPurgeWorker] = None
        self._requeue_worker = None  # BlockedRequeueWorker，延迟导入避免循环依赖
        self._admission_worker = None  # BatchAdmissionWorker（勾选批量入库后台执行）
        self._admission_failures: List[str] = []
        self._cleanup_ids: List[int] = []
        self._thumb_cache: "OrderedDict[tuple, QIcon]" = OrderedDict()
        self.last_agent_report: Optional[AgentExecutionReport] = None

        self._agent_stage_signal.connect(self._on_background_stage)
        self.ctx.task_manager.add_listener(self._on_task_manager_event)
        self._selection_loading = False
        self._pending_selection_draft = None
        self._review_search_timer = QTimer(self)
        self._review_search_timer.setSingleShot(True)
        self._review_search_timer.setInterval(250)
        self._review_search_timer.timeout.connect(self.refresh)
        self._selection_reads = LatestRead(self)
        self._prefetch_reads = LatestRead(self)
        self._section_ocr = LatestRead(self)
        self._section_ocr.completed.connect(self._section_ocr_completed)
        self._section_ocr.failed.connect(self._section_ocr_failed)
        self._section_generation = 0
        self._navigation_preedit_widget = None
        self._review_read_cache = ReviewReadCache()
        self._selection_reads.completed.connect(self._accept_selection)
        self._selection_reads.failed.connect(self._selection_failed)
        self._build_ui()
        from apps.desktop.views.business_panel import LABELS
        from modules.ledger_admission import HEADERS
        self._section_fields = {}
        for axis, label in (("width_mm", "总宽（mm）"), ("height_mm", "总高（mm）")):
            index = next(i for i, header in enumerate(HEADERS) if header.casefold() == label.casefold())
            if LABELS[index].casefold() != label.casefold():
                raise ValueError(f"宽高字段映射不一致：{label}")
            field = self.business_panel.edits[index]
            field.textChanged.connect(self._invalidate_section_ocr)
            self._section_fields[axis] = field
        QApplication.instance().installEventFilter(self)
        self.refresh()

    # ------------------------------------------------------------------
    # 界面构建（20% 清单 : 55% 画布 : 25% 精简审核面板）
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(8)

        # 顶部精简标题栏
        head = QHBoxLayout()
        head.setSpacing(8)
        title = QLabel("图纸审核")
        title.setObjectName("PageTitle")
        head.addWidget(title, 1)

        self.toggle_left_btn = QPushButton("◀ 收起清单")
        self.toggle_left_btn.setCheckable(True)
        self.toggle_left_btn.clicked.connect(self._toggle_left_panel)

        self.toggle_right_btn = QPushButton("收起右侧 ▶")
        self.toggle_right_btn.setCheckable(True)
        self.toggle_right_btn.clicked.connect(self._toggle_right_panel)

        self.batch_confirm_btn = QPushButton("批量确认勾选")
        self.batch_confirm_btn.clicked.connect(self.batch_confirm_checked)
        self.batch_confirm_btn.setToolTip("把勾选的图纸一并提交正式入库；关联图组成员会整组处理（Ctrl+Enter）")

        self.link_group_btn = QPushButton("关联为图组")
        self.link_group_btn.setToolTip("人工核对后勾选同一图纸的 CAD、普通 PDF、会签 PDF；关联后入库和作废按整组处理；修改图号仍仅处理当前文件。")
        self.link_group_btn.clicked.connect(self.link_checked_group)

        refresh_btn = QPushButton("刷新")
        refresh_btn.clicked.connect(self.refresh)
        self.refresh_shortcut=QShortcut(QKeySequence("F5"),self)
        self.refresh_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self.refresh_shortcut.activated.connect(lambda:self.refresh())
        refresh_btn.setToolTip("刷新列表与状态（F5 / Ctrl+R）")

        # 快捷键：Ctrl+F 聚焦搜索框并全选
        self.find_shortcut = QShortcut(QKeySequence("Ctrl+F"), self)
        self.find_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self.find_shortcut.activated.connect(self._focus_search)

        # 快捷键：Ctrl+C 复制当前选中图号
        self.copy_shortcut = QShortcut(QKeySequence.Copy, self)
        self.copy_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self.copy_shortcut.activated.connect(self._copy_current_drawing_no)

        head.addWidget(self.toggle_left_btn)
        head.addWidget(self.toggle_right_btn)
        head.addWidget(self.batch_confirm_btn)
        head.addWidget(self.link_group_btn)
        head.addWidget(refresh_btn)
        # 入库前置引导：未导入当前总账时入库按钮会灰掉，这里给出明确原因与一键跳转，
        # 避免使用者只看到灰按钮却不知道下一步做什么。
        self.ledger_hint_lbl = QLabel("")
        self.ledger_hint_lbl.setObjectName("WarningText")
        self.ledger_hint_lbl.setOpenExternalLinks(False)
        self.ledger_hint_lbl.linkActivated.connect(self._on_ledger_hint_clicked)
        self.ledger_hint_lbl.setVisible(False)
        head.addWidget(self.ledger_hint_lbl)
        head.addStretch()

        # 低频动作收进「更多操作」菜单；对象属性名保留，状态机与测试引用不变。
        self.more_btn = QToolButton()
        self.more_btn.setText("更多操作 ▾")
        self.more_btn.setPopupMode(QToolButton.InstantPopup)
        self.more_btn.setToolTip("低频操作：全库预确认入库、前置检查、报告、查看正式库")
        more_menu = QMenu(self.more_btn)
        self.clear_scope_action = more_menu.addAction("返回默认待审列表")
        self.clear_scope_action.setVisible(False)
        self.clear_scope_action.triggered.connect(self.clear_batch_scope)

        self.save_confirmed_btn = more_menu.addAction("全库预确认入库")
        self.save_confirmed_btn.setObjectName("SecondaryButton")
        self.save_confirmed_btn.triggered.connect(lambda _c=False: self.confirm_all_auto_confirmed())
        self.save_confirmed_btn.setToolTip("范围：当前图库全部预确认图纸；执行前显示检查清单")

        self.preflight_btn = more_menu.addAction("前置检查")
        self.preflight_btn.triggered.connect(lambda _c=False: self.show_preflight())
        self.preflight_btn.setToolTip("只检查已保存的信息；不移动文件、不修改总账")

        self.report_btn = more_menu.addAction("查看本次报告")
        self.report_btn.triggered.connect(lambda _c=False: self.show_current_report())
        self.report_btn.setToolTip("查看本页最近操作报告；无操作报告时查看当前图纸的处理报告")

        self.restore_valid_action = more_menu.addAction("恢复有效…")
        self.restore_valid_action.setEnabled(False)
        self.restore_valid_action.triggered.connect(self.restore_valid)
        self.edit_comment_action = more_menu.addAction("编辑审核备注…")
        self.edit_comment_action.setEnabled(False)
        self.edit_comment_action.triggered.connect(self._edit_review_comment)
        self.reject_btn = more_menu.addAction("驳回")
        self.reject_btn.setEnabled(False)
        self.reject_btn.triggered.connect(lambda: self.submit_review("rejected", "reject", auto_advance=True))

        self.view_result_btn = more_menu.addAction("下一步：查看正式库记录")
        self.view_result_btn.setEnabled(False)
        self.view_result_btn.setToolTip("完成正式入库后可查看结果")
        self.view_result_btn.triggered.connect(lambda _c=False: self.view_official_result())

        self.more_btn.setMenu(more_menu)
        head.addWidget(self.more_btn)
        root.addLayout(head)

        status_row = QHBoxLayout()
        status_row.setSpacing(10)
        self.status_banner = _ReviewStatusLabel()
        self.status_banner.setObjectName("MutedText")
        self.status_banner.setWordWrap(True)
        self.status_banner.hide()
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setFixedWidth(160)
        self.progress_bar.setMaximumHeight(14)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setVisible(False)
        status_row.addWidget(self.status_banner, 1)
        status_row.addWidget(self.progress_bar)
        root.addLayout(status_row)

        # 三栏主分隔区 (~20% : ~55% : ~25%)
        self.splitter = QSplitter(Qt.Horizontal)

        # --- 左栏：简洁图纸清单 ---
        self.left_card = QFrame()
        self.left_card.setObjectName("Card")
        l_lay = QVBoxLayout(self.left_card)
        l_lay.setContentsMargins(10, 10, 10, 10)
        l_lay.setSpacing(6)

        self.exit_scope_btn = QPushButton("退出批次筛选 · 返回待审列表")
        self.exit_scope_btn.setObjectName("WarningOutlineButton")
        self.exit_scope_btn.setVisible(False)
        self.exit_scope_btn.clicked.connect(self.clear_batch_scope)
        l_lay.addWidget(self.exit_scope_btn)

        self.status_filter = QComboBox()
        self.status_filter.addItem("待审核列表（默认）", "pending_queue")
        self.status_filter.addItem("已正式入库", "approved")
        self.status_filter.addItem("待审核", "pending_review")
        self.status_filter.addItem("审校阻断", "review_blocked")
        self.status_filter.addItem("仅异常与作废", "anomalies")
        self.status_filter.addItem("已驳回", "rejected")
        self.status_filter.addItem("有效图纸", "void_valid")
        self.status_filter.addItem("疑似作废", "suspected_void")
        self.status_filter.addItem("已作废", "void_confirmed")
        self.status_filter.addItem("旧版归档", "superseded")
        self.status_filter.activated.connect(self._on_user_filter_activated)
        self.status_filter.currentIndexChanged.connect(self.refresh)
        l_lay.addWidget(self.status_filter)

        self.drawing_search_edit = QLineEdit()
        self.drawing_search_edit.setPlaceholderText("按图号 / 图名 / 文件名过滤...")
        self.drawing_search_edit.textChanged.connect(lambda _text: self._review_search_timer.start())
        l_lay.addWidget(self.drawing_search_edit)


        selection_bar = QHBoxLayout()
        self.select_all_btn = QPushButton("全选待审")
        self.delete_selected_btn = QPushButton("作废所选待审")
        self.delete_selected_btn.setObjectName("WarningOutlineButton")
        self.delete_selected_btn.setToolTip("业务状态标记为作废（不删除磁盘原图文件）")
        self.select_all_btn.clicked.connect(self.select_all_pending)
        self.delete_selected_btn.clicked.connect(self.delete_selected_pending)
        selection_bar.addWidget(self.select_all_btn)
        selection_bar.addWidget(self.delete_selected_btn)
        # 审校阻断清理：独立入口，范围锁死在 review_blocked+failed，与「作废待审」互不影响
        self.purge_blocked_btn = QPushButton("清理审校阻断")
        self.purge_blocked_btn.setObjectName("DangerOutlineButton")
        self.purge_blocked_btn.setToolTip("物理删除所有审校阻断记录；拆分产物先隔离、校验后清除，源图不动")
        self.purge_blocked_btn.clicked.connect(self.purge_review_blocked)
        selection_bar.addWidget(self.purge_blocked_btn)
        # 审校阻断退回待审：与"清理"相反——不删记录，只把状态退回人工待审队列。
        # 场景：自动审校因环境/依赖问题误阻断，修好环境后需要让这些图纸重新可审。
        self.requeue_blocked_btn = QPushButton("阻断退回待审")
        self.requeue_blocked_btn.setToolTip(
            "把审校阻断记录退回「待人工审核」队列；只改状态，不删除记录、不移动任何文件，\n"
            "原阻断原因会保留在记录的退回历史里")
        self.requeue_blocked_btn.clicked.connect(self.requeue_review_blocked)
        selection_bar.addWidget(self.requeue_blocked_btn)
        l_lay.addLayout(selection_bar)

        self.drawings_table = QTableWidget(0, 10)
        self.drawings_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.drawings_table.customContextMenuRequested.connect(self._show_drawings_table_context_menu)
        self.drawings_table.setHorizontalHeaderLabels(
            ["选", "图", "图号", "格式/位置", "状态", "异常", "类型", "整理状态", "作废状态", "作废依据"]
        )
        self.drawings_table.setIconSize(QSize(48, 34))
        self.drawings_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.drawings_table.setColumnWidth(0, 28)
        self.drawings_table.setColumnWidth(4, 68)
        self.drawings_table.setColumnWidth(5, 86)
        # 隐藏冗余细节列；缩略图、图号、状态三列保留，窄面板下也要能同时看到。
        for hidden_col in (3, 5, 6, 7, 8, 9):
            self.drawings_table.setColumnHidden(hidden_col, True)
        self.drawings_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.drawings_table.setEditTriggers(QTableWidget.NoEditTriggers)
        # 可读性：缩略图固定窄列、图号自适应、状态固定可见、浅斑马纹。
        self.drawings_table.verticalHeader().setDefaultSectionSize(52)
        self.drawings_table.setAlternatingRowColors(True)
        self.drawings_table.setIconSize(QSize(40, 28))
        self.drawings_table.horizontalHeader().setMinimumSectionSize(32)
        self.drawings_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.drawings_table.setColumnWidth(0, 30)
        self.drawings_table.setColumnWidth(1, 48)
        self.drawings_table.setColumnWidth(4, 56)
        self.drawings_table.verticalHeader().setVisible(False)
        self.drawings_table.setAlternatingRowColors(True)
        self.drawings_table.itemSelectionChanged.connect(self._on_drawing_selected)
        self.drawings_table.itemChanged.connect(lambda item:self._update_selection_actions() if item.column()==0 else None)
        l_lay.addWidget(self.drawings_table, 1)
        self.splitter.addWidget(self.left_card)

        # --- 中栏：核心图纸预览区 (~55%) ---
        mid_card = QFrame()
        mid_card.setObjectName("Card")
        m_lay = QVBoxLayout(mid_card)
        m_lay.setContentsMargins(10, 10, 10, 10)
        m_lay.setSpacing(6)

        self.canvas = DrawingCanvasView()
        self.canvas.set_overlays_visible(False)
        self.canvas.crop_rect_selected.connect(self._on_crop_rect_selected)
        self.canvas.crop_mode_changed.connect(self._sync_crop_button)

        tb = QHBoxLayout()
        tb.setSpacing(6)
        fit_btn = QPushButton("适应窗口")
        fit_btn.clicked.connect(self.canvas.fit_to_view)

        self.crop_section_btn = QPushButton("框选截面图")
        self.crop_section_btn.setCheckable(True)
        self.crop_section_btn.setEnabled(False)
        self.crop_section_btn.setToolTip("当前图纸尚无高清预览图，无法框选截面图")
        self.crop_section_btn.toggled.connect(self._toggle_crop_mode)
        self.section_ocr_btn = QPushButton("识别截面宽高")
        self.section_ocr_btn.setEnabled(False)
        self.section_ocr_btn.clicked.connect(self._start_section_ocr)
        self.restore_auto_section_btn = QPushButton("还原自动截面")
        self.restore_auto_section_btn.setEnabled(False)
        self.restore_auto_section_btn.setToolTip("没有可还原的自动截面图")
        self.restore_auto_section_btn.clicked.connect(self._restore_auto_section)
        self.crop_shortcut = QShortcut(QKeySequence("C"), self)
        self.crop_shortcut.setContext(Qt.WidgetWithChildrenShortcut)
        self.crop_shortcut.activated.connect(self._toggle_crop_shortcut)

        self.open_derived_btn = QPushButton("打开拆分图纸")
        self.open_derived_btn.clicked.connect(self.open_selected_derived_file)
        self.locate_source_btn = QPushButton("定位源文件")
        self.locate_source_btn.clicked.connect(self.locate_selected_source_file)

        tb.addWidget(fit_btn)
        tb.addWidget(self.crop_section_btn)
        tb.addWidget(self.section_ocr_btn)
        tb.addWidget(self.restore_auto_section_btn)
        tb.addStretch()
        tb.addWidget(self.open_derived_btn)
        tb.addWidget(self.locate_source_btn)
        m_lay.addLayout(tb)

        m_lay.addWidget(self.canvas, 1)
        self.splitter.addWidget(mid_card)

        # --- 右栏：默认精简审核表单 + 可折叠「详细识别依据」 (~25%) ---
        self.right_scroll = QScrollArea()
        self.right_scroll.setWidgetResizable(True)
        self.right_scroll.setFrameShape(QFrame.NoFrame)

        right_card = QFrame()
        right_card.setObjectName("Card")
        r_lay = QVBoxLayout(right_card)
        r_lay.setContentsMargins(12, 12, 12, 12)
        r_lay.setSpacing(8)

        self.header_meta_lbl = QLabel("未选择图纸", right_card)
        self.header_meta_lbl.setObjectName("MutedText")
        self.header_meta_lbl.setWordWrap(True)
        self.header_meta_lbl.hide()

        self.guidance_banner = InlineStatusBanner(right_card)
        self.guidance_banner.setLevel("warn")
        self.guidance_banner.setVisible(False)
        r_lay.addWidget(self.guidance_banner)

        # 核心输入项：图号 + 图纸名称
        lbl_no = QLabel("图号:")
        lbl_no.setStyleSheet("font-weight: 600;")
        self.drawing_no_edit = QLineEdit()
        self.drawing_no_edit.setPlaceholderText("输入或核对确认图号...")
        r_lay.addWidget(lbl_no)
        r_lay.addWidget(self.drawing_no_edit)

        lbl_title = QLabel("图纸名称:")
        lbl_title.setStyleSheet("font-weight: 600;")
        self.drawing_title_edit = QLineEdit()
        self.drawing_title_edit.setPlaceholderText("自动提取的零件或型材名称（可修订）...")
        r_lay.addWidget(lbl_title)
        r_lay.addWidget(self.drawing_title_edit)

        # 材质与冲突并排对比区（绝不覆盖原始提取材质）
        self.material_box = QFrame(right_card)
        self.material_box.setObjectName("SubCard")
        mb_lay = QVBoxLayout(self.material_box)
        mb_lay.setContentsMargins(10, 8, 10, 8)
        mb_lay.setSpacing(6)

        self.material_summary_lbl = QLabel("识别材质：-")
        self.material_summary_lbl.setWordWrap(True)
        self.material_sources_lbl = QLabel("")
        self.material_sources_lbl.setObjectName("InlineAlertWarn")
        self.material_sources_lbl.setWordWrap(True)
        self.material_sources_lbl.setVisible(False)

        mat_row = QHBoxLayout()
        mat_row.setSpacing(6)
        mat_row.addWidget(QLabel("采用材质:"))
        self.material_edit = QLineEdit()
        self.material_edit.setPlaceholderText("可修改或清空；原始识别证据保留")
        mat_row.addWidget(self.material_edit, 1)

        mb_lay.addWidget(self.material_summary_lbl)
        mb_lay.addWidget(self.material_sources_lbl)
        mb_lay.addLayout(mat_row)
        self.material_box.hide()
        self.profile_dimensions_lbl = QLabel("宽高待核对：尚未读取图纸证据", right_card)
        self.profile_dimensions_lbl.setWordWrap(True)
        self.profile_dimensions_lbl.hide()

        # 会签与作废控制
        self.countersign_chk = QCheckBox("会签 PDF")
        self.countersign_chk.hide()
        self.countersign_chk.setEnabled(False)
        self.countersign_chk.toggled.connect(self._on_countersign_toggled)
        r_lay.addWidget(self.countersign_chk)

        self.void_box = QFrame(right_card)
        self.void_box.hide()
        self.void_box.setObjectName("SubCard")
        vb_lay = QVBoxLayout(self.void_box)
        vb_lay.setContentsMargins(10, 8, 10, 8)
        vb_lay.setSpacing(6)
        self.void_info_lbl = QLabel("作废状态：有效", self.void_box)
        self.void_info_lbl.setWordWrap(True)
        self.void_info_lbl.hide()
        v_sel_row = QHBoxLayout()
        v_sel_row.setSpacing(6)
        v_sel_row.addWidget(QLabel("处置结论:"))
        self.void_status_combo = QComboBox()
        self.void_status_combo.addItem("有效（可通过入库）", VOID_STATUS_VALID)
        self.void_status_combo.addItem("疑似作废（待人工核定）", VOID_STATUS_SUSPECTED)
        self.void_status_combo.addItem("已作废（不入正式库）", VOID_STATUS_CONFIRMED)
        self.void_status_combo.currentIndexChanged.connect(self._on_void_combo_changed)
        v_sel_row.addWidget(self.void_status_combo, 1)
        v_btn_row = QHBoxLayout()
        self.void_btn = QPushButton("确认作废")
        self.void_btn.clicked.connect(self.confirm_void)
        self.restore_valid_btn = QPushButton("恢复有效")
        self.restore_valid_btn.clicked.connect(self.restore_valid)
        v_btn_row.addWidget(self.void_btn)
        v_btn_row.addWidget(self.restore_valid_btn)
        vb_lay.addLayout(v_sel_row)
        vb_lay.addLayout(v_btn_row)
        self.comment_edit = QLineEdit(right_card)
        self.comment_edit.hide()

        self.confirm_btn = QPushButton("确认并保存（正式入库）")
        self.confirm_btn.setObjectName("SuccessButton")
        self.confirm_btn.clicked.connect(self.confirm_and_save)
        self.save_information_btn=QPushButton("仅保存信息")
        self.save_information_btn.clicked.connect(lambda: self.save_information())
        r_lay.addWidget(self.save_information_btn)
        version_row = QHBoxLayout()
        self.replace_version_btn = QPushButton('替换已有版本…')
        self.replace_version_btn.setToolTip('先查看差异并确认；同步原 Excel 行，旧正式文件留档')
        self.replace_version_btn.clicked.connect(lambda: self.replace_official_version(False))
        self.restore_version_btn = QPushButton('恢复上一版本…')
        self.restore_version_btn.setToolTip('从当前正式记录恢复其上次替换的旧版；检查后续修改冲突')
        self.restore_version_btn.clicked.connect(lambda: self.replace_official_version(True))
        version_row.addWidget(self.replace_version_btn)
        version_row.addWidget(self.restore_version_btn)
        r_lay.addLayout(version_row)

        nav_row = QHBoxLayout()
        nav_row.setSpacing(6)
        self.prev_btn = QPushButton("← 上一张")
        self.prev_btn.clicked.connect(self.go_previous)
        self.prev_btn.setToolTip("上一张（Alt+Q）")
        self.next_btn = QPushButton("下一张 →")
        self.next_btn.clicked.connect(self.go_next)
        self.next_btn.setToolTip("下一张（Alt+W）")
        nav_row.addWidget(self.prev_btn, 1)
        nav_row.addWidget(self.next_btn, 1)
        r_lay.addLayout(nav_row)

        # Retain the diagnostics for existing consumers without putting them in the form.
        self.evidence_container = QWidget(right_card)
        self.evidence_container.setVisible(False)
        ec_lay = QVBoxLayout(self.evidence_container)
        ec_lay.setContentsMargins(0, 4, 0, 0)
        ec_lay.setSpacing(6)

        self.meta_info_view = QTextEdit()
        self.meta_info_view.setReadOnly(True)
        self.meta_info_view.setMinimumHeight(115)
        self.meta_info_view.setMaximumHeight(160)
        ec_lay.addWidget(self.meta_info_view)

        self.detail_tabs = QTabWidget()

        tab_cand = QWidget()
        tc_lay = QVBoxLayout(tab_cand)
        tc_lay.setContentsMargins(4, 6, 4, 4)
        cand_lbl = QLabel("双轨候选图号（双击行采纳到图号框）:")
        cand_lbl.setObjectName("MutedText")
        tc_lay.addWidget(cand_lbl)

        self.candidates_table = QTableWidget(0, 6)
        self.candidates_table.setHorizontalHeaderLabels(
            ["候选图号", "轨道/级别", "零件名", "来源", "置信度", "识别证据"]
        )
        self.candidates_table.horizontalHeader().setSectionResizeMode(5, QHeaderView.Stretch)
        self.candidates_table.setColumnWidth(0, 90)
        self.candidates_table.setColumnWidth(1, 96)
        self.candidates_table.setColumnWidth(2, 76)
        self.candidates_table.setColumnWidth(3, 76)
        self.candidates_table.setColumnWidth(4, 52)
        self.candidates_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.candidates_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.candidates_table.verticalHeader().setVisible(False)
        self.candidates_table.cellDoubleClicked.connect(self._adopt_candidate_row)
        tc_lay.addWidget(self.candidates_table, 1)
        self.detail_tabs.addTab(tab_cand, "候选图号")

        tab_texts = QWidget()
        tt_lay = QVBoxLayout(tab_texts)
        tt_lay.setContentsMargins(4, 6, 4, 4)
        search_row = QHBoxLayout()
        search_row.addWidget(QLabel("过滤:"))
        self.text_search_edit = QLineEdit()
        self.text_search_edit.setPlaceholderText("搜索图号、图名、材质或尺寸...")
        self.text_search_edit.textChanged.connect(self._apply_native_text_filter)
        search_row.addWidget(self.text_search_edit, 1)
        tt_lay.addLayout(search_row)

        self.native_texts_table = QTableWidget(0, 3)
        self.native_texts_table.setHorizontalHeaderLabels(["类别", "序号", "原生提取内容"])
        self.native_texts_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.native_texts_table.setColumnWidth(0, 68)
        self.native_texts_table.setColumnWidth(1, 44)
        self.native_texts_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.native_texts_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.native_texts_table.verticalHeader().setVisible(False)
        tt_lay.addWidget(self.native_texts_table, 1)
        self.detail_tabs.addTab(tab_texts, "原生文字")

        tab_ev = QWidget()
        te_lay = QVBoxLayout(tab_ev)
        te_lay.setContentsMargins(4, 6, 4, 4)
        self.structured_evidence_view = QTextEdit()
        self.structured_evidence_view.setReadOnly(True)
        te_lay.addWidget(self.structured_evidence_view, 1)
        self.detail_tabs.addTab(tab_ev, "审校·OCR·材质")

        tab_hist = QWidget()
        th_lay = QVBoxLayout(tab_hist)
        th_lay.setContentsMargins(4, 6, 4, 4)
        self.history_table = QTableWidget(0, 4)
        self.history_table.setHorizontalHeaderLabels(["时间", "操作", "图号变更", "状态/备注"])
        self.history_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.history_table.verticalHeader().setVisible(False)
        self.history_table.setEditTriggers(QTableWidget.NoEditTriggers)
        th_lay.addWidget(self.history_table, 1)
        self.detail_tabs.addTab(tab_hist, "审核历史")

        self.detail_tabs.setMinimumHeight(240)
        ec_lay.addWidget(self.detail_tabs, 1)
        r_lay.addStretch()

        # Reuse the existing core editors inside a shared complete business form.
        lbl_no.hide()
        lbl_title.hide()
        self.drawing_no_edit.setParent(None)
        self.drawing_title_edit.setParent(None)
        self.material_edit.setParent(None)
        mat_row.itemAt(0).widget().hide()
        self.business_panel=BusinessFieldsPanel(self.ctx,
            fields={2:self.drawing_no_edit,3:self.material_edit},title_edit=self.drawing_title_edit)
        self.rule_card = self.business_panel.rule_card
        r_lay.insertWidget(2,self.business_panel)
        self.business_panel.ready_changed.connect(self._business_ready)
        self.business_panel.busy_changed.connect(lambda _busy:self._business_ready(self.business_panel.ready))
        self.confirm_btn.setObjectName('PrimaryButton')
        self.save_information_btn.setText('保存草稿')
        self.save_information_btn.setToolTip('保存右侧全部业务字段；待审核保存草稿，正式库同步原 Excel')
        footer=QFrame()
        footer.setObjectName('SubCard')
        footer_layout=QVBoxLayout(footer)
        vb_lay.removeWidget(self.void_btn)
        v_btn_row.removeWidget(self.void_btn)
        r_lay.removeWidget(self.save_information_btn)
        self.manual_release_btn = QPushButton("人工复核放行")
        self.manual_release_btn.setObjectName("WarningOutlineButton")
        self.manual_release_btn.setToolTip("人工确认独立审校提示后放行本张图纸，保留操作审计")
        self.manual_release_btn.clicked.connect(self.manual_release_review_block)
        self.manual_release_btn.setVisible(False)
        actions=QHBoxLayout()
        actions.addWidget(self.confirm_btn,2)
        actions.addWidget(self.manual_release_btn,1)
        actions.addWidget(self.save_information_btn,1)
        actions.addWidget(self.void_btn,1)
        self.void_btn.setObjectName('DangerButton')
        footer_layout.addLayout(actions)
        r_lay.removeItem(version_row)
        footer_layout.addLayout(version_row)
        r_lay.removeItem(nav_row)
        footer_layout.addLayout(nav_row)
        self.right_scroll.setWidget(right_card)
        self.right_container=QWidget()
        right_layout=QVBoxLayout(self.right_container)
        right_layout.setContentsMargins(0,0,0,0)
        right_layout.addWidget(self.right_scroll,1)
        right_layout.addWidget(footer)
        self.right_container.setMinimumWidth(530)
        self.splitter.addWidget(self.right_container)
        # 设置合理三栏初始比例：约 20% / 55% / 25%
        self.splitter.setSizes([250, 950, 650])
        from core.startup import create_app_qsettings

        settings = create_app_qsettings()
        saved_state = settings.value("review_splitter_state")
        if saved_state:
            self.splitter.restoreState(saved_state)
        # 左栏只显示 3 列有效信息，收窄给中间画布；右栏保留审核表单宽度。
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 3)
        self.splitter.setStretchFactor(2, 2)
        root.addWidget(self.splitter, 1)

    # ------------------------------------------------------------------
    # 侧栏折叠与批次聚焦接口
    # ------------------------------------------------------------------

    def _toggle_left_panel(self, collapsed: bool) -> None:
        self.left_card.setVisible(not collapsed)
        self.toggle_left_btn.setText("展开清单 ▶" if collapsed else "◀ 收起清单")

    def _toggle_right_panel(self, collapsed: bool) -> None:
        self.right_container.setVisible(not collapsed)
        self.toggle_right_btn.setText("◀ 展开右侧" if collapsed else "收起右侧 ▶")

    def set_batch_scope(
        self,
        agent_run_id: str = "",
        *,
        target_drawing_id: Optional[int] = None,
        status_filter: Optional[str] = None,
        only_target: bool = False,
    ) -> None:
        """设置当前审核页的批次上下文与目标定位图纸。"""
        self._batch_run_id = agent_run_id.strip()
        self._focused_drawing_id = int(target_drawing_id) if only_target and target_drawing_id is not None else None
        self._has_jump_scope = True
        self._batch_complete_notice = False
        self.status_filter.setEnabled(self._focused_drawing_id is None)
        self.drawing_search_edit.setEnabled(self._focused_drawing_id is None)
        has_scope = bool(self._batch_run_id) or self._focused_drawing_id is not None
        self.clear_scope_action.setVisible(has_scope)
        if hasattr(self, "exit_scope_btn"):
            if self._focused_drawing_id is not None:
                self.exit_scope_btn.setText("退出单图定位 · 返回待审列表")
            elif self._batch_run_id:
                self.exit_scope_btn.setText("退出本批结果筛选 · 返回待审列表")
            else:
                self.exit_scope_btn.setText("返回待审核列表（默认）")
            self.exit_scope_btn.setVisible(has_scope or (status_filter not in (None, "pending_queue")))

        if target_drawing_id is not None:
            self._current_drawing_id = int(target_drawing_id)
        if status_filter is None:
            status_filter = "pending_queue"

        if status_filter is not None:
            idx = self.status_filter.findData(status_filter)
            if idx >= 0:
                self.status_filter.blockSignals(True)
                self.status_filter.setCurrentIndex(idx)
                self.status_filter.blockSignals(False)

        self.refresh(preferred_drawing_id=target_drawing_id)

    def has_temporary_scope(self) -> bool:
        """当前审核页是否处于由导入/查询跳转进入的临时筛选上下文中。"""
        return bool(self._batch_run_id or self._focused_drawing_id is not None or self._has_jump_scope)

    def _on_user_filter_activated(self, _index: int = -1) -> None:
        # 用户在审核页主动切换下拉筛选时，保留用户主动选择而不被切页自动重置。
        if not self._batch_run_id and self._focused_drawing_id is None:
            self._has_jump_scope = False
            if hasattr(self, "exit_scope_btn"):
                self.exit_scope_btn.setVisible(False)

    def clear_batch_scope(self, _checked: bool = False, *, refresh: bool = True) -> None:
        self._batch_run_id = ""
        self._focused_drawing_id = None
        self._has_jump_scope = False
        self.status_filter.setEnabled(True)
        self.drawing_search_edit.setEnabled(True)
        self._batch_complete_notice = False
        self.clear_scope_action.setVisible(False)
        if hasattr(self, "exit_scope_btn"):
            self.exit_scope_btn.setVisible(False)
        self.status_filter.blockSignals(True)
        self.status_filter.setCurrentIndex(0)
        self.status_filter.blockSignals(False)
        if refresh:
            self.refresh()

    # ------------------------------------------------------------------
    # 状态门禁与表刷新
    # ------------------------------------------------------------------

    def _set_review_actions_enabled(
        self,
        enabled: bool,
        *,
        void_status: str = VOID_STATUS_VALID,
        selected_void_choice: Optional[str] = None,
    ) -> None:
        # 后台任务（DrawingProcessWorker / VoidWorker）运行期间必须冻结「确认入库」「确认作废」，
        # 否则刷新/切行触发本方法会把按钮重新点亮，导致同一图纸被并发重入处理。
        enabled = (
            enabled
            and not self._selection_loading
            and not self._is_processing
            and self.business_panel.ready
        )
        choice=normalize_void_status(selected_void_choice or void_status)
        current=self._get_selected_record() or {}
        if current.get('admission_status')=='superseded':
            enabled=False
        if hasattr(self,'replace_version_btn'):
            self.replace_version_btn.setEnabled(enabled and current.get('admission_status') not in ('approved','superseded'))
            self.restore_version_btn.setEnabled(enabled and current.get('admission_status')=='approved'
                and bool(self._parse_meta(current.get('metadata_json','{}')).get('replacement_receipt')))
        approved = current.get('admission_status') == ADMISSION_STATUS_APPROVED
        action = "保存并同步 Excel" if approved else "确认入库"
        self.confirm_btn.setText(action)
        self.save_information_btn.setVisible(not approved)
        self.drawing_no_edit.setReadOnly(not enabled)
        information_editable=(
            not self._selection_loading
            and not self._is_processing
            and self.business_panel.ready
            and self._current_drawing_id is not None
            and current.get('admission_status')!='superseded'
        )
        self.drawing_title_edit.setReadOnly(not information_editable)
        self.material_edit.setReadOnly(not information_editable)
        self.save_information_btn.setEnabled(information_editable)
        is_blocked = self._current_review_status == "review_blocked" and not approved
        if hasattr(self, "manual_release_btn"):
            self.manual_release_btn.setVisible(is_blocked)
            self.manual_release_btn.setEnabled(information_editable and is_blocked)
            self.manual_release_btn.setToolTip(
                "人工确认独立审校提示后放行本张图纸；原阻断原因保留为提示并记录审计"
            )
        self.edit_comment_action.setEnabled(enabled)
        if hasattr(self, "void_status_combo"):
            self.void_status_combo.setEnabled(enabled)
        if not enabled:
            self.confirm_btn.setToolTip("未选择图纸或当前图纸独立校验尚未通过")
            self.confirm_btn.setEnabled(False)
            self.void_btn.setEnabled(
                information_editable and self._current_review_status == "review_blocked"
                and normalize_void_status(void_status) != VOID_STATUS_CONFIRMED)
            self.restore_valid_btn.setEnabled(False)
            self.restore_valid_action.setEnabled(False)
            self.reject_btn.setEnabled(False)
            self._update_crop_action_state()
            return
        v_st = normalize_void_status(void_status)
        choice = normalize_void_status(selected_void_choice) if selected_void_choice else v_st
        is_void_state = v_st in (VOID_STATUS_SUSPECTED, VOID_STATUS_CONFIRMED)
        allow_confirm_save = choice == VOID_STATUS_VALID and v_st != VOID_STATUS_CONFIRMED
        from apps.desktop.views.workflow_actions import ledger_reason
        reason=ledger_reason(self.ctx) if choice==VOID_STATUS_VALID else ""
        self.confirm_btn.setEnabled(allow_confirm_save and not reason)
        self.confirm_btn.setToolTip(reason or ("先将处置结论设为有效，或确认作废" if not allow_confirm_save else action+f"；当前关联 {len(self._current_group_versions)} 份文件，修改图号仅处理当前文件"))
        self.void_btn.setEnabled(v_st != VOID_STATUS_CONFIRMED)
        self.restore_valid_btn.setEnabled(is_void_state)
        self.restore_valid_action.setEnabled(is_void_state)
        self.reject_btn.setEnabled(True)
        self._update_crop_action_state()

    def _on_void_combo_changed(self) -> None:
        if self._current_drawing_id is None:
            return
        is_locked = self._current_review_status in LOCKED_REVIEW_STATUSES
        choice = str(self.void_status_combo.currentData() or self._current_void_status)
        self._set_review_actions_enabled(
            not is_locked,
            void_status=self._current_void_status,
            selected_void_choice=choice,
        )

    def _get_selected_record(self) -> Optional[Dict[str, Any]]:
        row = self.drawings_table.currentRow()
        if 0 <= row < len(self._drawings_cache):
            return self._drawings_cache[row]
        return None

    def _show_guidance(self, text: str, level: str = "warn") -> None:
        if not text:
            self.guidance_banner.setVisible(False)
            return
        self.guidance_banner.setLevel(level)
        self.guidance_banner.setText(text)
        self.guidance_banner.setVisible(True)

    # ------------------------------------------------------------------
    # 人工框选截面图：工具条、无损裁剪、右侧联动与自动截面还原
    # ------------------------------------------------------------------

    def _sync_crop_button(self, enabled: bool) -> None:
        if enabled:
            self._invalidate_section_ocr()
        self._update_section_ocr_button()
        if self.crop_section_btn.isChecked() != bool(enabled):
            self.crop_section_btn.blockSignals(True)
            self.crop_section_btn.setChecked(bool(enabled))
            self.crop_section_btn.blockSignals(False)

    def _toggle_crop_shortcut(self) -> None:
        focus = QApplication.focusWidget()
        if isinstance(focus, (QLineEdit, QTextEdit, QComboBox)):
            return
        if self.crop_section_btn.isEnabled():
            self.crop_section_btn.click()

    def _toggle_crop_mode(self, checked: bool) -> None:
        if checked and not self.canvas.has_valid_preview():
            self._sync_crop_button(False)
            show_toast(self, "当前图纸尚无高清预览图，无法框选截面图", toast_type="warning")
            return
        self.canvas.set_crop_mode(checked)

    def _update_crop_action_state(self) -> None:
        row = self._get_selected_record() or {}
        meta = self._parse_meta(row.get("metadata_json", "{}"))
        has_preview = self.canvas.has_valid_preview()
        enabled = bool(
            self._current_drawing_id is not None
            and has_preview
            and not self._selection_loading
            and not self._is_processing
        )
        self.crop_section_btn.setEnabled(enabled)
        self._update_section_ocr_button()
        if enabled:
            self.crop_section_btn.setToolTip("从高清原图人工框选截面图（快捷键 C，Esc / 右键取消）")
        else:
            reason = (
                "当前图纸尚无高清预览图，无法框选截面图"
                if not has_preview else "当前状态不可框选截面图"
            )
            self.crop_section_btn.setToolTip(reason)
            if self.crop_section_btn.isChecked():
                self.canvas.set_crop_mode(False)
        backup_path = str(meta.get("auto_section_image_path") or "")
        can_restore = bool(
            meta.get("manual_section_crop") and backup_path and Path(backup_path).is_file()
        )
        self.restore_auto_section_btn.setEnabled(can_restore)
        self.restore_auto_section_btn.setToolTip(
            "恢复为系统自动截取的截面图" if can_restore else "没有可还原的自动截面图"
        )

    def _sync_manual_section_state(self, path: str, meta: Dict[str, Any]) -> None:
        did = self._current_drawing_id
        serialized = json.dumps(meta, ensure_ascii=False)
        for cached in self._drawings_cache:
            if int(cached.get("id") or 0) == int(did or 0):
                cached["section_image_path"] = str(path or "")
                cached["metadata_json"] = serialized
                break
        row_idx = self.drawings_table.currentRow()
        if row_idx >= 0 and self.drawings_table.item(row_idx, 1) is not None:
            icon = self._thumbnail_icon(path) if path else None
            self.drawings_table.item(row_idx, 1).setIcon(icon if icon is not None else QIcon())
        state = self.business_panel.state
        if state:
            drawing = state.get("drawing")
            if drawing and int(drawing.get("id") or 0) == int(did or 0):
                drawing["section_image_path"] = str(path or "")
                drawing["metadata_json"] = serialized
            record = state.get("record")
            if isinstance(record, dict):
                record["section_image_path"] = str(path or "")
        self.business_panel.refresh_section_image(path)
        self._update_crop_action_state()

    def _on_crop_rect_selected(self, rect: QRect) -> None:
        did = self._current_drawing_id
        if did is None:
            return
        row = self.ctx.db.get_drawing(did)
        if not row:
            return
        self._invalidate_section_ocr()
        try:
            result = apply_manual_section_crop(
                self.ctx.db, did, rect, displayed_image=self.canvas.displayed_image(),
                display_sha256=self.canvas.displayed_sha256(),
                displayed_path=self.canvas.source_image_path(),
                expected_drawing_version=self._current_drawing_version,
            )
        except Exception as exc:
            show_toast(self, "框选截面图失败：" + friendly_exception(exc), toast_type="warning")
            return
        self._sync_manual_section_state(result["path"], result["meta"])
        show_toast(self, "截面图已更新")
        self.ctx.emit_event(
            "REVIEW_SECTION_MANUAL_CROP",
            "人工框选截面图已保存",
            extra={"drawing_id": int(did), "bbox": result["bbox"], "path": result["path"]},
        )

    def _invalidate_section_ocr(self, *_):
        self._section_generation += 1
        self._section_ocr.invalidate()
        self.section_ocr_btn.setText("识别截面宽高")

    def _section_ocr_available(self):
        return (not self._selection_loading and not self._is_processing and self.business_panel.ready
                and self.canvas.has_valid_preview() and not self.canvas.is_crop_mode()
                and self._current_review_status not in LOCKED_REVIEW_STATUSES)

    def _update_section_ocr_button(self):
        from modules.section_regions import active_region

        row = self._get_selected_record() or {}
        region = active_region(_drawing_meta(row), row) if row else None
        self.section_ocr_btn.setEnabled(bool(self._section_ocr_available() and region
                                            and region.get("crop_path") and region.get("crop_sha256")))

    def _section_ocr_key(self):
        if not self._section_ocr_available():
            return None
        row = self.ctx.db.get_drawing(self._current_drawing_id) if self._current_drawing_id else None
        if (not row or row["library_id"] != self.ctx.active_library_id
                or row["version"] != self._current_drawing_version):
            return None
        from modules.section_regions import active_region

        region = active_region(_drawing_meta(row), row)
        if not region:
            return None
        path = region.get("crop_path")
        crop_hash = region.get("crop_sha256")
        display_hash = self.canvas.displayed_sha256()
        if not (path and crop_hash and display_hash):
            return None
        return _SectionOcrKey(row["library_id"], row["id"], row["version"], display_hash, path, crop_hash,
                self._section_generation, tuple(field.text() for field in self._section_fields.values()),
                region["region_id"], row.get("source_sha256"), row.get("derived_sha256"))

    def _start_section_ocr(self):
        from PIL import Image
        from modules.ocr_engine import get_shared_ocr_engine
        from modules.section_dimensions import analyze_section, read_native_dimensions
        from modules.section_regions import active_region, cad_crop_transform

        self._invalidate_section_ocr()
        key = self._section_ocr_key()
        if not key:
            return
        try:
            png = Path(key.crop_path).read_bytes()
            if sha256(png).hexdigest() != key.crop_sha256:
                raise ValueError("截面图已变化，请重新框选")
        except (OSError, ValueError) as exc:
            show_toast(self, friendly_exception(exc), toast_type="warning")
            return

        row = self.ctx.db.get_drawing(key.drawing_id)
        if not row or (row["version"], row.get("source_sha256"), row.get("derived_sha256")) != (
                key.version, key.source_sha256, key.derived_sha256):
            return
        region = active_region(_drawing_meta(row), row)
        if not region or region["region_id"] != key.region_id:
            return
        region["cad_to_crop"] = cad_crop_transform(region)
        cad_config, sandbox_dir, guard = self.ctx.settings.autocad, self.ctx.sandbox_dir, self.ctx.safety_guard

        def recognize():
            with Image.open(BytesIO(png)) as image:
                native, reason = read_native_dimensions(row, region, cad_config, sandbox_dir, guard)
                result = analyze_section(image.convert("RGB"), get_shared_ocr_engine(), region,
                                         native=native, image_sha256=key.crop_sha256, source_format=row.get("file_format"))
                result["native_failure_reason"] = reason
                return png, result

        self.section_ocr_btn.setText("识别中…")
        self._section_ocr.submit(key, recognize)

    def _section_ocr_failed(self, key, message):
        self.section_ocr_btn.setText("识别截面宽高")
        if key == self._section_ocr_key():
            show_toast(self, "截面宽高识别失败：" + message, toast_type="warning")

    def _section_ocr_completed(self, key, payload, _elapsed):
        from apps.desktop.views.section_ocr_dialog import review_candidates

        self.section_ocr_btn.setText("识别截面宽高")
        if key != self._section_ocr_key():
            return
        png, candidates = payload
        values, retry = review_candidates(self, png, candidates, dict(zip(self._section_fields, key.field_texts)))
        if key != self._section_ocr_key():
            return
        if retry:
            self._start_section_ocr()
            return
        if not values:
            return
        try:
            if sha256(Path(key.crop_path).read_bytes()).hexdigest() != key.crop_sha256:
                raise ValueError("截面图已变化，请重新识别")
        except (OSError, ValueError) as exc:
            show_toast(self, friendly_exception(exc), toast_type="warning")
            return
        for axis, value in values.items():
            self._section_fields[axis].setText(value)

    def _restore_auto_section(self) -> None:
        self._invalidate_section_ocr()
        did = self._current_drawing_id
        if did is None:
            return
        try:
            result = restore_auto_section_crop(self.ctx.db, did)
        except Exception as exc:
            show_toast(self, "还原自动截面失败：" + friendly_exception(exc), toast_type="warning")
            return
        if not result:
            show_toast(self, "没有可还原的自动截面图", toast_type="info")
            return
        self._sync_manual_section_state(result["path"], result["meta"])
        show_toast(self, "已还原自动截面")

    def _thumbnail_icon(self, path: str) -> Optional[QIcon]:
        """按路径+文件时间戳缓存缩略图，避免 refresh() 每行重复解码同一张图。"""
        try:
            target = Path(path)
            if not target.is_file():
                return None
            st = target.stat()
            key = (str(target), st.st_mtime_ns, st.st_size)
        except OSError:
            return None
        cached = self._thumb_cache.get(key)
        if cached is not None:
            self._thumb_cache.move_to_end(key)
            return cached
        icon = QIcon(str(target))
        self._thumb_cache[key] = icon
        while len(self._thumb_cache) > _THUMB_CACHE_MAX:
            self._thumb_cache.popitem(last=False)
        return icon

    def eventFilter(self, watched, event) -> bool:
        # Input-method events arrive at the focused child, not at the review page.
        kind = event.type()
        if kind == QEvent.Type.FocusOut and watched is self._navigation_preedit_widget:
            self._navigation_preedit_widget = None
        if kind not in (QEvent.Type.InputMethod, QEvent.Type.KeyPress):
            return super().eventFilter(watched, event)
        if not isinstance(watched, QWidget) or not (watched is self or self.isAncestorOf(watched)):
            return super().eventFilter(watched, event)
        if kind == QEvent.Type.InputMethod:
            self._navigation_preedit_widget = watched if event.preeditString() else None
            return super().eventFilter(watched, event)
        if event.modifiers() == Qt.AltModifier and event.key() in (Qt.Key_Q, Qt.Key_W):
            focus = QApplication.focusWidget()
            if (self.isVisible() and focus is not None
                    and (focus is self or self.isAncestorOf(focus))
                    and not isinstance(focus, (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox))
                    and self._navigation_preedit_widget is None
                    and QApplication.activePopupWidget() is None
                    and QApplication.activeModalWidget() is None
                    and not any(dialog.isVisible() for dialog in self.window().findChildren(QDialog))):
                if not event.isAutoRepeat():
                    if event.key() == Qt.Key_Q:
                        self.go_previous()
                    else:
                        self.go_next()
                return True
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event) -> None:
        """审核键盘流：←/→ 或 ↑/↓ 平滑切图，Ctrl+Enter 批量确认，Ctrl+R 刷新。

        输入框、下拉、按钮有焦点时不拦截，保留其原生编辑与触发行为。
        """
        key = event.key()
        modifiers = event.modifiers()
        focus = QApplication.focusWidget()
        editing = isinstance(focus, (QLineEdit, QTextEdit, QComboBox))
        if not editing and not isinstance(focus, QPushButton) and not isinstance(focus, QToolButton):
            if key in (Qt.Key_Left, Qt.Key_Up):
                self.go_previous()
                return
            if key in (Qt.Key_Right, Qt.Key_Down):
                self.go_next()
                return
            if key == Qt.Key_Return and modifiers & Qt.ControlModifier:
                if self.batch_confirm_btn.isEnabled():
                    self.batch_confirm_checked()
                return
        if key == Qt.Key_R and modifiers & Qt.ControlModifier:
            self.refresh()
            return
        super().keyPressEvent(event)

    def _focus_search(self) -> None:
        """快捷键聚焦搜索框并全选已有文本"""
        self.drawing_search_edit.setFocus()
        self.drawing_search_edit.selectAll()

    def _get_selected_or_current_drawing_no(self) -> str:
        """获取当前高亮行或选中行的图号"""
        row_idx = self.drawings_table.currentRow()
        if row_idx >= 0:
            item = self.drawings_table.item(row_idx, 2)
            if item and item.text().strip():
                return item.text().strip()
        if self._current_drawing_id is not None:
            drawing = self.ctx.db.get_drawing(self._current_drawing_id)
            if drawing and drawing.get("drawing_no"):
                return str(drawing["drawing_no"]).strip()
        return ""

    def _copy_current_drawing_no(self) -> None:
        """一键复制当前图号到剪贴板并触发轻量 Toast"""
        dno = self._get_selected_or_current_drawing_no()
        if dno:
            QApplication.clipboard().setText(dno)
            show_toast(self, f"已复制图号: {dno}")
        else:
            show_toast(self, "当前未选中有效图纸记录", toast_type="info")

    def _show_drawings_table_context_menu(self, pos) -> None:
        """图纸列表右键高频直达菜单"""
        row_idx = self.drawings_table.rowAt(pos.y())
        if row_idx < 0:
            return
        self.drawings_table.selectRow(row_idx)

        # 获取该行图纸数据
        item_chk = self.drawings_table.item(row_idx, 0)
        did = item_chk.data(Qt.UserRole) if item_chk else None
        file_path = ""
        if did is not None:
            drawing = self.ctx.db.get_drawing(did)
            if drawing:
                file_path = (
                    drawing.get("official_file_path")
                    or drawing.get("staging_file_path")
                    or drawing.get("derived_file_path")
                    or drawing.get("source_file_path")
                    or ""
                )

        menu = QMenu(self)
        act_copy = menu.addAction("复制图号 (&C)")
        act_copy.triggered.connect(self._copy_current_drawing_no)

        if file_path:
            act_locate = menu.addAction("打开所在文件夹 (&F)")
            act_locate.triggered.connect(
                lambda: open_or_locate_local_file(self, file_path, locate=True)
            )

            act_open = menu.addAction("用默认程序/CAD 打开原图 (&O)")
            act_open.triggered.connect(
                lambda: open_or_locate_local_file(self, file_path, locate=False)
            )

        menu.exec(self.drawings_table.viewport().mapToGlobal(pos))

    def refresh(self, *, preferred_drawing_id: Optional[int] = None) -> None:
        self._review_search_timer.stop()
        self.invalidate_reads()
        prev_id = preferred_drawing_id if preferred_drawing_id is not None else self._current_drawing_id
        status_key = str(self.status_filter.currentData() or "pending_queue")
        review_filter: Optional[str] = None
        void_filter: Optional[str] = None
        admission_filter: Optional[str] = None
        if status_key == "pending_queue":
            admission_filter = "pending_queue"
        elif status_key == "approved":
            admission_filter = ADMISSION_STATUS_APPROVED
        elif status_key == "superseded":
            admission_filter = "superseded"
        elif status_key == "anomalies":
            review_filter = None
        elif status_key == "void_valid":
            void_filter = VOID_STATUS_VALID
        elif status_key == "suspected_void":
            void_filter = VOID_STATUS_SUSPECTED
        elif status_key == "void_confirmed":
            void_filter = VOID_STATUS_CONFIRMED
        elif status_key == "void_any":
            void_filter = "void_any"
        else:
            review_filter = status_key

        kw = self.drawing_search_edit.text().strip() if hasattr(self, "drawing_search_edit") else ""
        kw_low = kw.lower()

        if self._focused_drawing_id is not None:
            row = self.ctx.db.get_drawing(self._focused_drawing_id)
            rows = [row] if row and row["library_id"] == self.ctx.active_library_id else []
        elif self._batch_run_id:
            rows = self.ctx.db.list_drawings_by_run(self._batch_run_id)
            if self.ctx.active_library_id is not None:
                rows = [r for r in rows if int(r["library_id"]) == int(self.ctx.active_library_id)]
            if admission_filter == "pending_queue":
                rows = [
                    r
                    for r in rows
                    if str(r.get("admission_status") or "pending_review") != ADMISSION_STATUS_APPROVED
                    and normalize_void_status(r.get("void_status")) != VOID_STATUS_CONFIRMED
                    and str(r.get("review_status") or "") not in ("rejected","superseded")
                ]
            elif admission_filter is not None:
                rows = [r for r in rows if str(r.get("admission_status") or "") == admission_filter]
            if review_filter:
                rows = [r for r in rows if str(r.get("review_status") or "") == review_filter]
            if void_filter == "void_any":
                rows = [
                    r for r in rows
                    if normalize_void_status(r.get("void_status")) in (VOID_STATUS_SUSPECTED, VOID_STATUS_CONFIRMED)
                ]
            elif void_filter is not None:
                rows = [r for r in rows if normalize_void_status(r.get("void_status")) == void_filter]
            if kw:
                norm_kw = re.sub(r"[\s_\-—]+", "", kw).upper()
                rows = [
                    r for r in rows
                    if norm_kw in re.sub(
                        r"[\s_\-—]+", "",
                        f"{r.get('drawing_no', '')} {r.get('drawing_title', '')} "
                        f"{r.get('source_file_path', '')} {r.get('layout_or_page', '')}"
                    ).upper()
                    or kw_low in (
                        f"{r.get('drawing_no', '')} {r.get('drawing_title', '')} "
                        f"{r.get('source_file_path', '')} {r.get('layout_or_page', '')}"
                    ).lower()
                ]
        elif kw:
            rows = self.ctx.db.search_drawings(
                self.ctx.active_library_id,
                keyword=kw,
                review_status=review_filter,
                void_status=void_filter,
                admission_status=admission_filter,
                limit=500,
            )
        else:
            rows = self.ctx.db.list_drawings(
                self.ctx.active_library_id,
                review_status=review_filter,
                void_status=void_filter,
                admission_status=admission_filter,
                limit=500,
            )

        if status_key == "anomalies":
            filtered_rows: List[Dict[str, Any]] = []
            for item in rows:
                meta = self._parse_meta(item.get("metadata_json", "{}"))
                v_st = normalize_void_status(item.get("void_status") or meta.get("void_status"))
                if (
                    meta.get("anomaly_flags")
                    or not meta.get("integrity_ok", True)
                    or item.get("review_status") in ("review_blocked", "needs_reconcile")
                    or v_st != VOID_STATUS_VALID
                ):
                    filtered_rows.append(item)
            rows = filtered_rows
        self._drawings_cache = rows
        from modules.drawing_identity import cad_attribute_title
        from modules.review_metadata import suggested_attribute_number
        self.drawings_table.blockSignals(True)
        self.drawings_table.setRowCount(len(rows))
        for r, item in enumerate(rows):
            meta = self._parse_meta(item.get("metadata_json", "{}"))
            st_raw = str(item.get("review_status") or "")
            is_locked = st_raw in LOCKED_REVIEW_STATUSES
            v_st = normalize_void_status(item.get("void_status") or meta.get("void_status"))
            v_ev = parse_void_evidence(item.get("void_evidence_json") or meta.get("void_evidence"))

            chk_item = QTableWidgetItem()
            if is_locked:
                chk_item.setFlags(Qt.ItemIsSelectable)
            else:
                chk_item.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                chk_item.setCheckState(Qt.Unchecked)
            self.drawings_table.setItem(r, 0, chk_item)

            thumb_item = QTableWidgetItem()
            thumb_p = item.get("section_image_path", "")
            if thumb_p:
                icon = self._thumbnail_icon(thumb_p)
                if icon is not None:
                    thumb_item.setIcon(icon)
            self.drawings_table.setItem(r, 1, thumb_item)

            if st_raw == "reviewing":
                proposed = meta.get("m3_proposed_drawing_no") or "(未定)"
                disp_no = f"拟确认: {proposed} (审校中)"
            elif st_raw == "review_blocked":
                disp_no = "(审校阻断)"
            elif st_raw == "needs_reconcile":
                disp_no = "(待人工核对)"
            else:
                suggestion = suggested_attribute_number(item, meta) if not item.get("drawing_no") else ""
                disp_no = item.get("drawing_no") or (f"{suggestion}（待确认）" if suggestion else "(待确认)")
            title = item.get("drawing_title")
            if not title and not meta.get("manual_title_overridden"):
                evidence = meta.get("recognition_evidence") or {}
                title = cad_attribute_title(evidence.get("raw_native_texts") or [])
            number_text = disp_no + "\n" + (title or "未命名")
            number_item = QTableWidgetItem(number_text)
            number_item.setToolTip(number_text)
            self.drawings_table.setItem(r, 2, number_item)

            self.drawings_table.setItem(
                r, 3, QTableWidgetItem(f"{item['file_format'].upper()} | {item['layout_or_page']}")
            )
            st_disp = (
                format_void_status_label(v_st)
                if st_raw == "void"
                else STATUS_DISPLAY_MAP.get(st_raw, st_raw)
            )
            st_item = QTableWidgetItem(st_disp)
            st_item.setTextAlignment(Qt.AlignCenter)
            if st_raw in ("review_blocked", "rejected") or v_st == VOID_STATUS_CONFIRMED:
                fg, bg = COLOR_DANGER, QColor(COLOR_DANGER).lighter(235)
            elif st_raw in ("pending_review", "needs_reconcile") or v_st == VOID_STATUS_SUSPECTED:
                fg, bg = COLOR_WARNING, QColor(COLOR_WARNING).lighter(240)
            else:
                fg, bg = COLOR_SUCCESS, QColor(COLOR_SUCCESS).lighter(240)
            st_item.setForeground(QBrush(QColor(fg)))
            st_item.setBackground(QBrush(bg))
            self.drawings_table.setItem(r, 4, st_item)

            flags_list = [str(f) for f in (meta.get("anomaly_flags") or [])]
            v_summary = format_void_evidence_summary(v_ev)
            if v_st == VOID_STATUS_SUSPECTED:
                abn_disp = f"疑似作废({v_summary})" if v_summary != "-" else "疑似作废"
            elif v_st == VOID_STATUS_CONFIRMED:
                abn_disp = "已作废"
            elif flags_list:
                flag_cn = {
                    "missing_drawing_no": "缺图号",
                    "duplicate_no": "重号",
                    "low_image_quality": "模糊",
                    "material_conflict": "材质冲突",
                    "orientation_uncertain": "PDF图号方向待核对",
                    "dwg_no_independent_source_path": "无独立源文件",
                    "uncertain_boundary": "拆分边界不确定",
                }
                abn_disp = " · ".join(flag_cn.get(f) or issue_type_cn(f) for f in flags_list)
            else:
                abn_disp = "独立校验中" if st_raw == "reviewing" else "正常"
            abn_item = QTableWidgetItem(abn_disp)
            abn_item.setToolTip(abn_disp)
            self.drawings_table.setItem(r, 5, abn_item)
            number_item.setToolTip(number_item.toolTip()+'\n'+abn_disp)
            if flags_list:number_item.setForeground(QBrush(QColor(COLOR_WARNING)))

            type_disp = format_single_type_display(
                str(item.get("file_format") or ""),
                bool(item.get("is_countersigned")),
            )
            org_disp = format_organize_status_label(
                str(item.get("organized_status") or "unorganized")
            )
            self.drawings_table.setItem(r, 6, QTableWidgetItem(type_disp))
            self.drawings_table.setItem(r, 7, QTableWidgetItem(org_disp))

            void_badge_item = QTableWidgetItem(format_void_status_label(v_st))
            if v_st == VOID_STATUS_SUSPECTED:
                void_badge_item.setForeground(QBrush(QColor(COLOR_WARNING)))
                void_badge_item.setBackground(QBrush(QColor("#FEF3C7")))
            elif v_st == VOID_STATUS_CONFIRMED:
                void_badge_item.setForeground(QBrush(QColor(COLOR_DANGER)))
                void_badge_item.setBackground(QBrush(QColor("#FEE2E2")))
            else:
                void_badge_item.setForeground(QBrush(QColor(COLOR_SUCCESS)))
            self.drawings_table.setItem(r, 8, void_badge_item)

            v_ev_item = QTableWidgetItem(v_summary)
            if v_summary != "-":
                v_ev_item.setToolTip(v_summary)
            self.drawings_table.setItem(r, 9, v_ev_item)

            self.drawings_table.setRowHeight(r, 60)
        if rows:
            target_row = 0
            if prev_id is not None:
                for idx, item in enumerate(rows):
                    if int(item["id"]) == prev_id:
                        target_row = idx
                        break
            self._suppress_history_push = True
            self.drawings_table.selectRow(target_row)
            self.drawings_table.blockSignals(False)
            self._on_drawing_selected()
            self._suppress_history_push = False
        else:
            self.drawings_table.blockSignals(False)
            self._selection_loading = False
            self._current_drawing_id = None
            self._current_drawing_version = None
            self._current_review_status = ""
            self._current_void_status = VOID_STATUS_VALID
            self._set_review_actions_enabled(False)
            self.header_meta_lbl.setText("当前筛选条件下暂无图纸记录")
            if self._batch_complete_notice:
                self._show_guidance("✔ 当前批次待审核图纸已全部处理完成！", "success")
            else:
                self._show_guidance("", "warn")
            self.material_summary_lbl.setText("识别材质：-")
            self.material_sources_lbl.setVisible(False)
            self.countersign_chk.blockSignals(True)
            self.countersign_chk.setChecked(False)
            self.countersign_chk.setEnabled(False)
            self.countersign_chk.hide()
            self.countersign_chk.blockSignals(False)
            if hasattr(self, "void_status_combo"):
                self.void_status_combo.blockSignals(True)
                self.void_status_combo.setCurrentIndex(0)
                self.void_status_combo.setEnabled(False)
                self.void_status_combo.blockSignals(False)
            self.void_info_lbl.setText("作废状态：-")
            self.open_derived_btn.setEnabled(False)
            self.locate_source_btn.setEnabled(False)
            self.canvas.show_placeholder()
            self.meta_info_view.clear()
            self.candidates_table.setRowCount(0)
            self._native_rows_cache = []
            self.native_texts_table.setRowCount(0)
            self.structured_evidence_view.clear()
            self.history_table.setRowCount(0)
            self.drawing_no_edit.clear()
            self.drawing_title_edit.clear()
            self.material_edit.clear()

        self._update_nav_button_states()

    @staticmethod
    def _parse_meta(raw: str) -> Dict[str, Any]:
        try:
            data = json.loads(raw or "{}")
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _update_nav_button_states(self) -> None:
        self._update_selection_actions()
        cur_row = self.drawings_table.currentRow()
        has_rows = len(self._drawings_cache) > 0
        self.prev_btn.setEnabled(bool(self._nav_history) or cur_row > 0)
        self.next_btn.setEnabled(has_rows and (cur_row + 1 < len(self._drawings_cache)))

    def _on_drawing_selected(self) -> None:
        self._selection_reads.invalidate()
        self._prefetch_reads.invalidate()
        self._invalidate_section_ocr()
        self.business_panel.capture_draft()
        row = self.drawings_table.currentRow()
        if row < 0 or row >= len(self._drawings_cache):
            return
        if not self._suppress_history_push:
            self._batch_complete_notice = False
        item = self._drawings_cache[row]
        new_id = int(item["id"])
        if (
            not self._suppress_history_push
            and self._current_drawing_id is not None
            and self._current_drawing_id != new_id
        ):
            if not self._nav_history or self._nav_history[-1] != self._current_drawing_id:
                self._nav_history.append(self._current_drawing_id)
                if len(self._nav_history) > 100:
                    self._nav_history.pop(0)

        self._current_drawing_id = new_id
        self._current_drawing_version = int(item.get("version") or 1)
        self._selection_loading = True
        self.business_panel.clear()
        self._current_group_versions = {}
        self._set_review_actions_enabled(False)
        self.countersign_chk.setEnabled(False)
        self.candidates_table.setEnabled(False)
        self.drawing_no_edit.clear()
        self.drawing_title_edit.clear()
        self.material_edit.clear()
        self.header_meta_lbl.setText('正在加载当前图纸…')
        self.profile_dimensions_lbl.setText('正在读取当前图纸宽高…')
        self.material_summary_lbl.setText('正在读取当前图纸材质…')
        self.material_sources_lbl.setVisible(False)
        self.meta_info_view.clear()
        self.candidates_table.setRowCount(0)
        self.native_texts_table.setRowCount(0)
        self.structured_evidence_view.clear()
        self.history_table.setRowCount(0)
        self.canvas.show_placeholder('正在加载图纸预览…')
        self._show_guidance('正在读取图纸和识别依据，完成后可编辑保存。', 'warn')
        key = (self.ctx.active_library_id, new_id, self._current_drawing_version)
        db, cache = self.ctx.db, self._review_read_cache
        self._selection_reads.submit(key, lambda: cache.prepare(db, *key))
        self._update_nav_button_states()

    def invalidate_reads(self):
        self._selection_reads.invalidate()
        self._prefetch_reads.invalidate()
        self._invalidate_section_ocr()
        self.business_panel.capture_draft()
        self.business_panel.clear()
        self._review_search_timer.stop()
        self._selection_loading = True
        self._set_review_actions_enabled(False)
        self.countersign_chk.setEnabled(False)

    def prepare_close(self):
        from core.startup import create_app_qsettings

        settings = create_app_qsettings()
        settings.setValue("review_splitter_state", self.splitter.saveState())
        QApplication.instance().removeEventFilter(self)
        self._review_search_timer.stop()
        self._selection_reads.close()
        self._prefetch_reads.close()
        self._section_ocr.close()
        self.business_panel.prepare_close()

    def _selection_failed(self, key, message):
        if key == (self.ctx.active_library_id, self._current_drawing_id, self._current_drawing_version):
            self._show_guidance(f'图纸加载失败，已禁止保存：{message}', 'error')
            self.canvas.show_placeholder('加载失败，请刷新列表后重试')
            self._update_crop_action_state()

    def _accept_selection(self, key, payload, elapsed_ms):
        if key != (self.ctx.active_library_id, self._current_drawing_id, self._current_drawing_version):
            return
        started = perf_counter()
        self._selection_loading = False
        try:
            self._apply_prepared_selection(payload)
        except Exception as exc:
            self._selection_loading = True
            self._set_review_actions_enabled(False)
            self.countersign_chk.setEnabled(False)
            self._selection_failed(key, friendly_exception(exc))
            return
        self.candidates_table.setEnabled(True)
        draft = self._pending_selection_draft
        self._pending_selection_draft = None
        if draft and draft[0] == key:
            for widget, text in zip((self.drawing_no_edit, self.drawing_title_edit,
                                     self.material_edit, self.comment_edit), draft[1]):
                widget.setText(text)
        self.ctx.emit_event('PERFORMANCE', '审核图纸加载完成', extra={
            **payload['timings'], 'background_ms': elapsed_ms,
            'ui_ms': round((perf_counter()-started)*1000, 1), 'drawing_id': key[1]})
        row = self.drawings_table.currentRow() + 1
        if row < len(self._drawings_cache):
            next_item = self._drawings_cache[row]
            next_key = (key[0], int(next_item['id']), int(next_item.get('version') or 1))
            db, cache = self.ctx.db, self._review_read_cache
            self._prefetch_reads.submit(next_key, lambda: cache.prepare(db, *next_key))

    def _apply_prepared_selection(self, payload):
        item, members = payload['item'], payload['members']
        self._current_group_versions = {int(r['id']): int(r['version']) for r in members}
        member_names = [Path(r.get("staging_file_path") or r.get("official_file_path")
                             or r.get("derived_file_path") or "").name for r in members]
        self.confirm_btn.setToolTip("确认并保存将处理整个图组：\n" + "\n".join(member_names))
        self.void_btn.setToolTip("确认作废将处理整个图组：\n" + "\n".join(member_names))
        self._current_review_status = str(item.get("review_status") or "")
        is_locked = self._current_review_status in LOCKED_REVIEW_STATUSES
        meta = payload['meta']
        ev = meta.get("recognition_evidence") or {}
        if not isinstance(ev, dict):
            ev = {}
        v_st = normalize_void_status(item.get("void_status") or meta.get("void_status"))
        v_ev = parse_void_evidence(item.get("void_evidence_json") or meta.get("void_evidence"))
        self._current_void_status = v_st
        if hasattr(self, "void_status_combo"):
            self.void_status_combo.blockSignals(True)
            v_idx = self.void_status_combo.findData(v_st)
            self.void_status_combo.setCurrentIndex(v_idx if v_idx >= 0 else 0)
            self.void_status_combo.blockSignals(False)
        self._set_review_actions_enabled(not is_locked, void_status=v_st, selected_void_choice=v_st)
        active_split_path = (
            str(item.get("official_file_path") or "").strip()
            or str(item.get("staging_file_path") or "").strip()
            or str(item.get("derived_file_path") or "").strip()
        )
        self.open_derived_btn.setEnabled(bool(active_split_path))
        self.locate_source_btn.setEnabled(bool(item.get("source_file_path")))

        is_pdf = str(item.get("file_format") or "").strip().lower() == "pdf"
        # 老数据/识别漏判时 is_countersigned 可能未落库；文件名带「会签」的 PDF
        # 也按会签版预勾，用户仍可手动取消。否则会签 PDF 会被当成普通 PDF，
        # 与在库普通 PDF 误判为同角色而走不了新增角色入库。
        is_cs = bool(item.get("is_countersigned")) or (
            is_pdf and "会签" in Path(active_split_path).stem
        )
        self.countersign_chk.blockSignals(True)
        self.countersign_chk.setChecked(is_cs if is_pdf else False)
        self._current_loaded_countersigned = is_cs if is_pdf else False
        self.countersign_chk.setEnabled((not is_locked) and is_pdf)
        self.countersign_chk.setVisible(is_pdf)
        self.countersign_chk.blockSignals(False)

        frame_norm = meta.get("frame_norm_bbox")
        if not frame_norm and not payload['image'].isNull():
            from modules.section_preview import frame_preview_bounds
            image = payload['image']
            frame_norm = frame_preview_bounds(meta, (image.width(), image.height()))
            if frame_norm:
                meta = {**meta, "frame_norm_bbox": frame_norm}
        title_norm = meta.get("title_norm_bbox")
        from modules.profile_subject import confirmed_title_grid
        title_is_hint=(str(item.get('file_format') or '').lower() in ('dwg','dxf')
            and (not confirmed_title_grid(ev.get('title_block_grid'))
                 or bool((ev.get('profile_dimensions') or {}).get('title_roi_is_hint'))))
        preview_ok = self.canvas.load_preview(
            payload['preview'], frame_norm_bbox=frame_norm, title_norm_bbox=title_norm,
            prepared_image=payload['image'], title_is_hint=title_is_hint,
        )
        self.canvas.set_dimension_annotations(ev.get('profile_dimensions') or {},meta)
        if not preview_ok:
            self.status_banner.setText(
                "⚠ 当前图纸暂无有效静态预览（图片缺失或为空白），可点击上方「打开拆分图纸」或「定位源文件」查看原图。"
            )
        elif self.status_banner.text().startswith("⚠ 当前图纸暂无有效静态预览"):
            self.status_banner.setText("")
        self._update_crop_action_state()

        # 图号、图名填充
        cands = meta.get("candidates", [])
        ranking = ev.get("score_ranking", [])
        best_cand_no = ranking[0].get("drawing_no", "") if ranking else (cands[0]["normalized_value"] if cands else "")
        if self._current_review_status == "reviewing":
            self.drawing_no_edit.setText("")
            self.drawing_no_edit.setPlaceholderText(
                f"独立校验中（拟确认号 {meta.get('m3_proposed_drawing_no') or best_cand_no or '无'}）..."
            )
        else:
            self.drawing_no_edit.setText(item.get("drawing_no") or best_cand_no)
        self._current_loaded_number = self.drawing_no_edit.text()

        ext_title = str(item.get("drawing_title") or "") if meta.get('manual_title_overridden') else str(item.get("drawing_title") or ev.get("extracted_title") or "")
        self._current_loaded_title = ext_title
        self.drawing_title_edit.setText(ext_title)

        # 材质冲突与多来源并排展示（严禁静默覆盖提取结果）
        ext_mat = str(ev.get("extracted_material") or meta.get("extracted_material") or "")
        manual_mat = str(meta.get("manual_confirmed_material") or "")
        mat_vars = ev.get("material_variants") or meta.get("material_variants") or []
        mat_obs = meta.get("material_observations") or ev.get("material_observations") or []
        mat_conflict = bool(ev.get("material_conflict") or meta.get("material_conflict") or len(mat_vars) > 1)
        mat_missing = not bool(ext_mat) and bool(ev.get("material_missing") or meta.get("material_missing"))

        if ext_mat:
            self.material_summary_lbl.setText(
                f"识别材质：{ext_mat}"
                + (f"  |  人工采用：{manual_mat}" if manual_mat else "")
            )
        elif mat_missing:
            self.material_summary_lbl.setText("识别材质：未提取到（建议人工核对）")
        else:
            self.material_summary_lbl.setText("识别材质：无")

        source_lines: List[str] = []
        for mo in mat_obs:
            if isinstance(mo, dict):
                zone = origin_zone_cn(str(mo.get("origin_zone") or ""))
                val = str(mo.get("raw_value") or mo.get("canonical_value") or "")
                # 只展示简洁中文位置，不输出 ModelSpace#FrameN[x1,y1,x2,y2] 坐标串。
                source_lines.append(f"• {zone}：{val}")
        if not source_lines and len(mat_vars) > 1:
            source_lines = [f"• 候选材质变体：{', '.join(str(x) for x in mat_vars)}"]

        if mat_conflict or len(source_lines) > 1:
            hdr = "⚠ 检测到材质差异，各来源原值如下（保留所有原始出处，不静默覆盖）：\n" if mat_conflict else "材质提取来源参考：\n"
            self.material_sources_lbl.setText(hdr + "\n".join(source_lines))
            self.material_sources_lbl.setObjectName("InlineAlertWarn" if mat_conflict else "MutedText")
            self.material_sources_lbl.style().unpolish(self.material_sources_lbl)
            self.material_sources_lbl.style().polish(self.material_sources_lbl)
            self.material_sources_lbl.setVisible(True)
        else:
            self.material_sources_lbl.setVisible(False)

        eff_mat = manual_mat if 'manual_confirmed_material' in meta else ext_mat
        self._current_loaded_material = eff_mat
        self.material_edit.setText(eff_mat)
        from modules.profile_dimensions import for_ledger
        profile = for_ledger(meta)
        saved_fields=meta.get('ledger_draft_fields') or meta.get('ledger_fields')
        if saved_fields:
            if meta.get('ledger_draft_fields'):
                from modules.ledger_admission import apply_draft_fields, HEADERS
                base=[None]*15;base[5]=profile['width_mm'];base[6]=profile['height_mm']
                merged=apply_draft_fields(base,saved_fields,meta.get('ledger_explicit_fields') or ())
                saved_fields={**saved_fields,HEADERS[5]:merged[5],HEADERS[6]:merged[6]}
            width=saved_fields.get('总宽（MM）');height=saved_fields.get('总高（MM）')
            source='人工草稿' if meta.get('ledger_draft_fields') else '已保存台账'
            self.profile_dimensions_lbl.setText(f"台账宽高（mm，{source}）：{width if width is not None else '待核对'} × {height if height is not None else '待核对'}\n"
                f"识别参考：{profile['width_mm'] or '待核对'} × {profile['height_mm'] or '待核对'}；{profile['note']}")
        else:
            self.profile_dimensions_lbl.setText(
                f"台账宽高（mm）：{profile['width_mm'] or '待核对'} × "
                f"{profile['height_mm'] or '待核对'}\n{profile['note']}")

        # 状态与引导提示
        type_disp = format_single_type_display(str(item.get("file_format") or ""), is_cs)
        st_label = (
            format_void_status_label(v_st)
            if self._current_review_status == "void"
            else STATUS_DISPLAY_MAP.get(self._current_review_status, self._current_review_status)
        )
        adm_raw = str(item.get("admission_status") or "pending_review")
        adm_cn = {
            ADMISSION_STATUS_APPROVED: "已正式入库",
            ADMISSION_STATUS_VOID: "已作废(暂存)",
            ADMISSION_STATUS_FAILED: "待处理/失败(暂存)",
            "pending_review": "待审核(暂存)",
            "superseded": "旧版归档（仅供留痕）",
        }.get(adm_raw, adm_raw)
        v_disp = format_void_status_label(v_st)
        v_reason_disp = format_void_evidence_summary(v_ev)
        self.header_meta_lbl.setText(
            f"状态：{st_label} [{adm_cn}]  |  作废：{v_disp}  |  类型：{type_disp}  |  位置：{item.get('layout_or_page', '-')}"
        )
        self.void_info_lbl.setText(
            f"作废状态：{v_disp}" + (f"（依据：{v_reason_disp}）" if v_reason_disp != "-" else "")
        )

        # 生成明确可操作引导文案
        flags_list = [str(f) for f in (meta.get("anomaly_flags") or [])]
        blocked_reasons = meta.get("s2_blocking_reasons") or meta.get("s2_blocked_reasons") or []
        if self._batch_complete_notice:
            self._show_guidance("✔ 当前批次待审核图纸已全部处理完成！可直接查看或前往「图纸查询」。", "success")
        elif is_locked:
            reason_txt = friendly_reasons(blocked_reasons) if blocked_reasons else "独立校验正在进行或已阻断"
            self._show_guidance(f"独立校验未通过：{reason_txt}，暂无法确认入库。", "error")
        elif v_st in (VOID_STATUS_SUSPECTED, VOID_STATUS_CONFIRMED):
            self._show_guidance("")
        elif "missing_drawing_no" in flags_list or not str(item.get("drawing_no") or "").strip():
            self._show_guidance("未能自动识别图号，请参考画面标题栏手工输入图号后点击「确认并保存」。", "warn")
        elif "low_image_quality" in flags_list:
            self._show_guidance("扫描件清晰度较低，建议放大核对图号后点击「确认并保存」。", "warn")
        elif mat_conflict:
            self._show_guidance("存在多处材质描述差异，请在「采用材质」确认无误后点击「确认并保存」。", "warn")
        else:
            self._show_guidance("", "warn")

        # 填充默认折叠的「详细识别依据」（保留全量 7 维数据与兼容测试访问）
        s2_reviewed = bool(meta.get("s2_reviewed") is True and str(meta.get("s2_reviewer_id") or "").strip())
        if self._current_review_status == "reviewing":
            s2_badge = "审校中（等待 S2 独立取证核验）"
        elif self._current_review_status == "review_blocked" or meta.get("s2_blocked"):
            s2_badge = "独立审校阻断"
        elif self._current_review_status == "needs_reconcile":
            s2_badge = "待对账（S2 写入/账本待核对）"
        elif s2_reviewed:
            s2_badge = "已通过独立审校"
        else:
            s2_badge = "未经过独立审校（历史/非Agent记录）"

        flags_str = ", ".join(flags_list) or "无"
        title_status = ev.get("title_status") or "-"
        mat_disp = (
            f"{ext_mat}" + (f" (全变体: {', '.join(mat_vars)})" if len(mat_vars) > 1 else "")
            if ext_mat
            else ("(未提取 · 材质缺失提示)" if mat_missing else "(未提取)")
        )
        f_coords = f"[{frame_norm[0]:.2f},{frame_norm[1]:.2f}→{frame_norm[2]:.2f},{frame_norm[3]:.2f}]" if frame_norm else "无外框"
        t_coords = f"[{title_norm[0]:.2f},{title_norm[1]:.2f}→{title_norm[2]:.2f},{title_norm[3]:.2f}]" if title_norm else "未定位"
        org_disp = format_organize_status_label(str(item.get("organized_status") or "unorganized"))
        org_path_disp = str(item.get("organized_path") or "(尚未整理)")
        cs_src = str(item.get("countersign_source") or "").strip()
        cs_note = f" ({cs_src})" if is_cs and cs_src else ""
        proposed_note = (
            f" | M3 拟确认号(核验中): {meta.get('m3_proposed_drawing_no') or '无'}"
            if self._current_review_status == "reviewing"
            else ""
        )
        info_lines = [
            f"确认图号: {item.get('drawing_no') or '(待确认)'}{proposed_note} | 状态: {st_label} | 入库: {adm_cn} | 版本: v{self._current_drawing_version} | ID: {item['id']}",
            f"作废状态: {v_disp} | 作废依据: {v_reason_disp}",
            f"文件类型: {type_disp}{cs_note} | 整理状态: {org_disp} | 独立审校: {s2_badge}",
            f"主图名/零件: {ext_title or '(未提取)'} [{title_status}] | 主材质: {mat_disp}",
            f"来源文件: {meta.get('original_filename', '')} | 位置: {item['layout_or_page']} ({item['file_format'].upper()})",
            f"暂存文件: {item.get('staging_file_path') or '(已移出暂存或未暂存)'}",
            f"正式库文件: {item.get('official_file_path') or '(尚未正式入库)'}",
            f"当前输出路径: {item.get('derived_file_path') or '(无独立输出)'}",
            f"整理文件: {org_path_disp}",
            f"置信度: {item['recognition_confidence']:.2f} | 方法: {item['recognition_method']} | 异常: {flags_str}",
            f"归一化图框: {f_coords} | 标题栏 ROI: {t_coords}",
        ]
        if blocked_reasons:
            info_lines.append(f"阻断/待审原因: {friendly_reasons(blocked_reasons)}")
        elif meta.get("error_message"):
            info_lines.append(f"诊断信息: {friendly_error(meta['error_message'])}")
        self.meta_info_view.setPlainText("\n".join(info_lines))

        self.candidates_table.setRowCount(len(cands))
        for idx, c in enumerate(cands):
            self.candidates_table.setItem(idx, 0, QTableWidgetItem(c.get("normalized_value", "")))
            self.candidates_table.setItem(idx, 1, QTableWidgetItem(_format_track_label(c)))
            self.candidates_table.setItem(idx, 2, QTableWidgetItem(c.get("part_name", "") or "-"))
            self.candidates_table.setItem(idx, 3, QTableWidgetItem(c.get("source_type", "")))
            self.candidates_table.setItem(idx, 4, QTableWidgetItem(f"{c.get('confidence', 0.0):.2f}"))
            self.candidates_table.setItem(idx, 5, QTableWidgetItem(c.get("evidence_text", "")))

        raw_texts = ev.get("raw_texts_preserved") or []
        dim_texts = ev.get("dimension_texts") or []
        ocr_raws = ev.get("ocr_raw_texts") or []
        dim_set = set(str(x) for x in dim_texts)
        native_rows: List[tuple[str, str, str]] = []
        annot_idx = 0
        for txt in raw_texts:
            s = str(txt)
            if s in dim_set:
                continue
            annot_idx += 1
            cat = "OCR识别" if s in ocr_raws else "注释文字"
            native_rows.append((cat, f"#{annot_idx}", s))
        for d_idx, dtxt in enumerate(dim_texts, start=1):
            native_rows.append(("尺寸标注", f"D{d_idx}", str(dtxt)))
        self._native_rows_cache = native_rows
        self._apply_native_text_filter()

        self.structured_evidence_view.setPlainText(
            self._build_structured_evidence_text(ev, meta, s2_badge=s2_badge)
        )
        self._load_history(self._current_drawing_id, payload['history'])
        self.business_panel.bind(drawing_id=item['id'], versions=dict(self._current_group_versions),
            overrides=dict(fields={2:self.drawing_no_edit.text(),3:self.material_edit.text()},title=self.drawing_title_edit.text()))
        manual_path = str(item.get('section_image_path') or '')
        if meta.get('manual_section_crop') and manual_path:
            # 总账记录可能在保存前仍指向旧自动截面；人工框选结果优先。
            self.business_panel.refresh_section_image(manual_path)
            state = self.business_panel.state
            if state and isinstance(state.get('record'), dict):
                state['record']['section_image_path'] = manual_path
        if hasattr(self, 'rule_card'):
            cur_dwg = dict(item)
            cur_dwg['drawing_no'] = self.drawing_no_edit.text()
            cur_dwg['material'] = self.material_edit.text()
            from core.rules import evaluate_review_item
            self.rule_card.set_results(evaluate_review_item(cur_dwg, self.business_panel.state))
        self._update_nav_button_states()

    def _apply_native_text_filter(self) -> None:
        kw = self.text_search_edit.text().strip().lower()
        rows = [
            row
            for row in self._native_rows_cache
            if not kw or kw in row[0].lower() or kw in row[2].lower()
        ]
        self.native_texts_table.setRowCount(len(rows))
        for idx, (cat, seq, content) in enumerate(rows):
            self.native_texts_table.setItem(idx, 0, QTableWidgetItem(cat))
            self.native_texts_table.setItem(idx, 1, QTableWidgetItem(seq))
            self.native_texts_table.setItem(idx, 2, QTableWidgetItem(content))

    @staticmethod
    def _build_structured_evidence_text(
        ev: Dict[str, Any], meta: Dict[str, Any], *, s2_badge: str
    ) -> str:
        sections: List[str] = [f"【S2 独立审校凭据】\n  审校状态: {s2_badge}"]

        s2_obs = meta.get("s2_independent_observations") or ev.get("independent_observation")
        if isinstance(s2_obs, dict):
            sections.append(
                "【S2 原件独立重读结论】\n"
                f"  融合首选: {s2_obs.get('fused_preferred_no') or '无'} | "
                f"单条最高分候选: {s2_obs.get('top_single_candidate_no') or '无'} | "
                f"去重前确认号: {s2_obs.get('pre_dedup_confirmed_no') or '无'}\n"
                f"  独立结构化全号: {s2_obs.get('structured_full_nos', [])} | "
                f"独立语义线索: {s2_obs.get('semantic_clues', [])}"
            )

        grid = ev.get("title_block_grid")
        if isinstance(grid, dict):
            pairs = grid.get("cell_pairs") or []
            pair_desc = ", ".join(
                f"[{p.get('label', '')} -> {p.get('value', '')}]({p.get('relation', '')})"
                for p in pairs[:6]
            ) or "无直接邻格配对"
            sections.append(
                "【2D 标题栏格网定位】\n"
                f"  命中格网: {grid.get('grid_found')} | 估算单元格数: {grid.get('estimated_cells', 0)} | "
                f"无框格网互证: {ev.get('frameless_grid_verified', False)}\n"
                f"  格网配对: {pair_desc}"
            )
        else:
            sections.append("【2D 标题栏格网定位】\n  未检测到标题栏格网对象")

        ocr_regs = ev.get("ocr_regions") or []
        iq = ev.get("image_quality")
        if ocr_regs or iq:
            lines = ["【PDF 旋转裁剪 OCR 与图像质量审计】"]
            if isinstance(iq, dict):
                lines.append(
                    f"  清晰度 Laplacian={iq.get('laplacian_var')} | 对比度 std={iq.get('contrast_std')} | "
                    f"动态范围={iq.get('dynamic_range')} | 红章占比={iq.get('red_area_ratio')} "
                    f"(检出红章={iq.get('stamp_detected')}) | 低质阻断={iq.get('is_low_quality')} {iq.get('quality_reasons', [])}"
                )
            for idx, reg in enumerate(ocr_regs, start=1):
                st = reg.get("orientation_stats") or {}
                lines.append(
                    f"  区域#{idx}: 角落={reg.get('corner')} | 旋正角={reg.get('chosen_rotation')}° "
                    f"(尝试={reg.get('rotations_tried')}) | 格网互证={reg.get('ocr_grid_verified')} | "
                    f"红章={reg.get('stamp_detected')} | 行数={reg.get('lines_count')} | 平均置信度={st.get('avg_conf')}"
                )
            sections.append("\n".join(lines))
        else:
            sections.append("【PDF 旋转裁剪 OCR 与图像质量审计】\n  本图纸为 CAD/PDF 矢量来源或未执行光栅 OCR")

        dup_role = ev.get("duplicate_role")
        dup_diff = ev.get("duplicate_diff")
        sem = ev.get("semantic_identity")
        suppressed = ev.get("suppressed_project_prefixes") or []
        void_hits = ev.get("void_hits") or []
        mat_obs = (
            meta.get("material_observations")
            or ev.get("material_observations")
            or (s2_obs.get("material_observations") if isinstance(s2_obs, dict) else [])
            or []
        )

        sec3 = [
            "【材质审计（规则 B） / 语义保留 / 重复与作废裁决】",
            f"  主材质: {ev.get('extracted_material') or meta.get('extracted_material') or '无'} | "
            f"人工确认采用: {meta.get('manual_confirmed_material') or '未单独覆盖'} | "
            f"变体: {ev.get('material_variants') or meta.get('material_variants') or []} | "
            f"材质冲突: {ev.get('material_conflict', False)} | "
            f"材质缺失提示: {bool(ev.get('material_missing') or meta.get('material_missing'))}",
        ]
        for mo in mat_obs:
            sec3.append(
                f"    · 材质出处 {origin_zone_cn(str(mo.get('origin_zone') or ''))} "
                f"原始='{mo.get('raw_value', '')}' "
                f"(规范='{mo.get('canonical_value', '')}') "
                f"位置={split_location_brief(str(mo.get('location') or '')) or '未标注'} "
                f"原文='{mo.get('quote', '')}'"
            )
        sec3.extend(
            [
                f"  Track B 语义线索: {sem if sem else '无'} | 降权项目前缀: {suppressed}",
                f"  重复角色: {dup_role or '唯一/非重复'} | 作废词命中: {void_hits or '无'}",
            ]
        )
        if dup_diff:
            sec3.append(f"  同源孪生差异分析: {json.dumps(dup_diff, ensure_ascii=False)}")
        if meta.get("anomaly_flags"):
            sec3.append(f"  异常分类标志: {', '.join(meta['anomaly_flags'])}")
        sections.append("\n".join(sec3))

        v_ev = parse_void_evidence(meta.get("void_evidence") or ev.get("void_detection"))
        v_st = normalize_void_status(meta.get("void_status") or v_ev.get("void_status"))
        sec_void = [
            "【图纸作废识别审计（贯穿线 / 作废文字 / 作废印章）】",
            f"  当前作废状态: {format_void_status_label(v_st)} ({v_st})",
            f"  识别依据摘要: {format_void_evidence_summary(v_ev)}",
        ]
        for vm in (v_ev.get("matches") or [])[:12]:
            detail_parts = [f"类别={vm.get('reason', '')}", f"特征={vm.get('keyword', '')}", f"来源={vm.get('source', '')}"]
            if vm.get("length_ratio") is not None:
                detail_parts.append(f"跨度={vm.get('length_ratio')}")
            if vm.get("angle_deg") is not None:
                detail_parts.append(f"倾角={vm.get('angle_deg')}°")
            if vm.get("raw_text"):
                detail_parts.append(f"原文={str(vm.get('raw_text'))[:60]!r}")
            sec_void.append("    · " + " | ".join(detail_parts))
        if v_ev.get("false_positive_restored"):
            sec_void.append(
                f"  人工误判恢复: 已于 {v_ev.get('restored_at', '')} 由 {v_ev.get('restored_by', 'local_user')} 恢复为有效"
            )
        sections.append("\n".join(sec_void))

        return "\n\n".join(sections)

    def _adopt_candidate_row(self, row: int, _col: int) -> None:
        if self._selection_loading:
            self._show_guidance("当前图纸尚未加载完成，请稍候或刷新重试。", "warn")
            return False
        if self._current_review_status in LOCKED_REVIEW_STATUSES:
            return
        item = self.candidates_table.item(row, 0)
        if item:
            self.drawing_no_edit.setText(item.text().strip().upper())

    def _load_history(self, drawing_id: int, hist=None) -> None:
        if hist is None:
            hist = self.ctx.db.get_review_history(drawing_id)
        action_cn = {
            "edit_information": "修改业务信息",
            "confirm": "确认入库",
            "modify_no": "修改图号",
            "reject": "驳回",
            "void": "确认作废",
            "restore_valid": "恢复有效",
            "s2_independent_verdict": "独立校验",
            "batch_confirm": "批量确认入库",
            "replace_version": "替换版本",
            "restore_version": "恢复版本",
        }
        self.history_table.setRowCount(len(hist))
        for r, h in enumerate(hist):
            self.history_table.setItem(r, 0, QTableWidgetItem(h["created_at"][:19].replace("T", " ")))
            self.history_table.setItem(r, 1, QTableWidgetItem(action_cn.get(h["action"], h["action"])))
            self.history_table.setItem(
                r, 2, QTableWidgetItem(f"{h['old_drawing_no'] or '空'} -> {h['new_drawing_no'] or '空'}")
            )
            st_cn = STATUS_DISPLAY_MAP.get(str(h.get("new_status") or ""), str(h.get("new_status") or ""))
            cmt_cn = friendly_error(h.get("comment") or "", max_len=120)
            self.history_table.setItem(
                r, 3, QTableWidgetItem(f"{st_cn} | {cmt_cn}" if cmt_cn else st_cn)
            )

    # ------------------------------------------------------------------
    # 人工审核动作与连续审核跳下一张逻辑
    # ------------------------------------------------------------------

    def _persist_optional_title_and_material(self, drawing_id: int) -> None:
        """在核心审核提交成功后，安全保存修订的图名与人工选用材质（严格不覆盖原始提取材质字段）。"""
        new_title = self.drawing_title_edit.text().strip()
        new_mat = self.material_edit.text().strip()
        title_changed = new_title != self._current_loaded_title
        mat_changed = new_mat != self._current_loaded_material
        if not title_changed and not mat_changed:
            return
        with self.ctx.db.connect() as conn:
            row = conn.execute(
                "SELECT drawing_title, metadata_json FROM drawings WHERE id = ?",
                (drawing_id,),
            ).fetchone()
            if not row:
                return
            try:
                meta = json.loads(row["metadata_json"] or "{}")
                if not isinstance(meta, dict):
                    meta = {}
            except Exception:
                meta = {}
            eff_title = new_title if title_changed else str(row["drawing_title"] or "")
            if mat_changed:
                meta["manual_confirmed_material"] = new_mat
            conn.execute(
                "UPDATE drawings SET drawing_title = ?, metadata_json = ?, updated_at = ? WHERE id = ?",
                (eff_title, json.dumps(meta, ensure_ascii=False), utc_now_iso(), drawing_id),
            )

    def _find_next_actionable_id(
        self,
        snapshot_rows: List[Dict[str, Any]],
        after_row: int,
        exclude_id: int,
    ) -> Optional[int]:
        """寻找当前范围中下一张仍需人工审核或核查的图纸 ID（不含当前已处理项）。"""
        if not snapshot_rows:
            return None

        def _is_actionable(rec: Dict[str, Any]) -> bool:
            if int(rec["id"]) == exclude_id:
                return False
            st = str(rec.get("review_status") or "")
            adm = str(rec.get("admission_status") or "pending_review")
            v_st = normalize_void_status(rec.get("void_status"))
            if adm == ADMISSION_STATUS_APPROVED or v_st == VOID_STATUS_CONFIRMED or st == "rejected":
                return False
            return st not in LOCKED_REVIEW_STATUSES or v_st == VOID_STATUS_SUSPECTED

        n = len(snapshot_rows)
        start = max(0, after_row + 1)
        order = list(range(start, n)) + list(range(0, min(start, n)))
        for idx in order:
            if _is_actionable(snapshot_rows[idx]):
                return int(snapshot_rows[idx]["id"])
        return None

    def confirm_void(self) -> bool:
        if self._is_processing:
            self._show_guidance("后台任务正在执行，请等待结束后再操作作废。", "warn")
            return False
        if self._selection_loading:
            self._show_guidance("当前图纸尚未加载完成，请稍候或刷新重试。", "warn")
            return False
        if self._current_drawing_id is None:
            return False
        if (self._current_review_status in LOCKED_REVIEW_STATUSES
                and self._current_review_status != "review_blocked"):
            self._show_guidance("当前图纸处于审校锁定状态，禁止操作。", "error")
            self.status_banner.setText("⚠ 当前选中图纸处于审校锁定状态，禁止操作。")
            return False

        from apps.desktop.views.workflow_actions import confirm_action
        members=self.ctx.db.get_drawing_group(self._current_drawing_id)
        consequence='正式文件将退出正式库；原 Excel 行无其他有效关联文件时移除，否则只更新类别。' if any(r['admission_status']=='approved' for r in members) else '待审核文件留在暂存区，不写正式总账。'
        if not confirm_action(self,"确认作废",f"将确认当前图组 {len(members)} 份文件作废。原始总图保留；拆分文件不删除。"+consequence,
            "\n".join(f"#{r['id']} {r['drawing_no']}" for r in members),"确认作废"):
            return False
        cur_id = int(self._current_drawing_id)
        cur_row = self.drawings_table.currentRow()
        snapshot_before = list(self._drawings_cache)

        if hasattr(self, 'void_btn'):
            self.void_btn.setEnabled(False)
        if hasattr(self, 'confirm_btn'):
            self.confirm_btn.setEnabled(False)
        self.status_banner.setText("⏳ 正在执行图纸作废与 Excel 总账同步，请稍候...")
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        # 此处原先调用 QApplication.processEvents() 仅为刷新状态条文案；
        # 它会让主线程在处理中重入事件循环（可能在 DB 事务未结束前重新触发按钮/切行），已移除。
        # 关键按钮在上方已 setEnabled(False)，等待光标由 Qt 在下一个自然刷新周期绘制。
        def submit(*, allow_missing_ledger_row=False):
            self.ctx.db.confirm_drawing_void(
                cur_id,
                comment=self.comment_edit.text().strip(),
                expected_version=self._current_drawing_version,
                pending_review_dir=self.ctx.pending_review_dir,
                official_library_dir=self.ctx.official_library_dir,
                safety_guard=self.ctx.safety_guard,
                expected_group_versions=self._current_group_versions,
                allow_cross_volume=True,
                allow_missing_ledger_row=allow_missing_ledger_row,
            )

        from core.void_ledger import MissingLedgerRow
        try:
            try:
                submit()
            except MissingLedgerRow:
                QApplication.restoreOverrideCursor()
                try:
                    accepted = confirm_action(self, "总账已无该图号",
                        "原 XLS 总账已无该图号。继续将退库并清理残留索引，Excel 不写入。",
                        execute_text="继续退库")
                finally:
                    QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
                if not accepted:
                    self.status_banner.setText("")
                    return False
                submit(allow_missing_ledger_row=True)
        except Exception as exc:
            from core.admission_batch import describe_failure
            reason = describe_failure(exc)
            self.ctx.emit_event(
                "VOID_FAILED", "确认作废失败", level="ERROR",
                extra={
                    "drawing_id": cur_id,
                    "member_ids": [r["id"] for r in members],
                    "error_type": type(exc).__name__,
                    "error_message": str(exc),
                    "traceback": traceback.format_exc(),
                },
            )
            self._show_guidance(f"确认作废失败（已保留当前输入，未跳转）：{reason}", "error")
            self.status_banner.setText(f"⚠ 确认作废失败：{reason}")
            return False
        finally:
            QApplication.restoreOverrideCursor()
            self._set_review_actions_enabled(self._current_review_status not in LOCKED_REVIEW_STATUSES,
                                             void_status=self._current_void_status,
                                             selected_void_choice=self.void_status_combo.currentData())

        from apps.desktop.views.workflow_actions import action_report
        self._last_ui_report_path=action_report(self.ctx,'void',{'drawing_ids':[r['id'] for r in members],'reason':self.comment_edit.text().strip()})
        if not self._nav_history or self._nav_history[-1] != cur_id:
            self._nav_history.append(cur_id)
            if len(self._nav_history) > 100:
                self._nav_history.pop(0)

        self.comment_edit.clear()
        next_pending_id = self._find_next_actionable_id(snapshot_before, cur_row, cur_id)
        self._batch_complete_notice = False
        self.refresh(preferred_drawing_id=next_pending_id)
        self.status_banner.setText("")
        from apps.desktop.html_catalog_sync import schedule_html_catalog_publish
        schedule_html_catalog_publish(self.ctx)
        if self.on_data_changed:
            self.on_data_changed()
        return True

    def _edit_review_comment(self):
        if not self.edit_comment_action.isEnabled():
            return
        note, accepted = QInputDialog.getText(
            self, '审核备注', '审核备注（可留空）', text=self.comment_edit.text())
        if accepted:
            self.comment_edit.setText(note)

    def restore_valid(self) -> None:
        if self._selection_loading:
            self._show_guidance("当前图纸尚未加载完成，请稍候或刷新重试。", "warn")
            return False
        if self._current_drawing_id is None:
            return
        if self._current_review_status in LOCKED_REVIEW_STATUSES:
            self._show_guidance("当前图纸处于审校锁定状态，禁止恢复。", "error")
            self.status_banner.setText("⚠ 当前选中图纸处于审校锁定状态，禁止恢复。")
            return
        # 恢复有效是单步界面操作，不再强制填写原因；审计仍保留操作人和时间。
        reason = "恢复有效（界面确认）"
        self.comment_edit.setText(reason)
        cur_id = int(self._current_drawing_id)
        try:
            next_rev_st = self.ctx.db.restore_drawing_valid(
                cur_id,
                comment=self.comment_edit.text().strip(),
                expected_version=self._current_drawing_version,
                expected_group_versions=self._current_group_versions,
            )
        except Exception as exc:
            self._show_guidance(f"恢复有效失败：{friendly_exception(exc)}", "error")
            self.status_banner.setText(f"⚠ 恢复有效失败: {friendly_exception(exc)}")
            return
        self.comment_edit.clear()
        self.status_banner.setText(
            f"✔ 已恢复为有效待审图纸：ID={cur_id} -> 状态={STATUS_DISPLAY_MAP.get(next_rev_st, next_rev_st)}"
        )
        self.refresh(preferred_drawing_id=cur_id)
        if self.on_data_changed:
            self.on_data_changed()

    def _information_overrides(self):
        overrides={'fields':{},'versions':dict(self._current_group_versions)}
        title=self.drawing_title_edit.text().strip()
        material=self.material_edit.text().strip()
        number=self.drawing_no_edit.text().strip().upper()
        if title!=self._current_loaded_title:overrides['title']=title
        if material!=self._current_loaded_material:overrides['fields'][3]=material
        if number!=self._current_loaded_number:overrides['fields'][2]=number
        if self.countersign_chk.isChecked()!=self._current_loaded_countersigned:
            overrides['is_countersigned']=self.countersign_chk.isChecked()
        return overrides

    def _business_ready(self, ready):
        self._update_section_ocr_button()
        if self._selection_loading:return
        self._set_review_actions_enabled(self._current_review_status not in LOCKED_REVIEW_STATUSES,
            void_status=self._current_void_status,selected_void_choice=self.void_status_combo.currentData())
        self._update_nav_button_states()

    def edit_excel_fields(self):
        self.business_panel.show_differences()
        self.business_panel.diff.ensureCursorVisible()

    def manual_release_review_block(self) -> bool:
        """人工复核放行当前审校阻断图纸，使其进入可确认入库状态。"""
        import getpass
        from apps.desktop.views.workflow_actions import confirm_action

        drawing_id = self._current_drawing_id
        if drawing_id is None or self._selection_loading or self._is_processing:
            self._show_guidance('请选中一张审校阻断图纸后再放行。', 'warn')
            return False
        row = self.ctx.db.get_drawing(drawing_id)
        if not row or str(row.get('review_status') or '') != 'review_blocked':
            self._show_guidance('当前图纸不是审校阻断状态，无需放行。', 'info')
            return False
        meta = self._parse_meta(row.get('metadata_json', '{}'))
        number = (
            self.drawing_no_edit.text().strip()
            or str(row.get('drawing_no') or '').strip()
            or str(meta.get('manual_proposed_drawing_no') or '').strip()
            or str(meta.get('m3_proposed_drawing_no') or '').strip()
        )
        if not number:
            self._show_guidance('请先核对标题栏并填写图号，再人工放行。', 'warn')
            return False
        reasons = meta.get('s2_blocking_reasons') or meta.get('s2_blocked_reasons') or []
        reason_lines = '\n'.join(f'  · {item}' for item in reasons[:8]) or '  · 独立审校未给出具体原因'
        note = self.comment_edit.text().strip()
        if not confirm_action(
            self,
            '人工复核放行',
            f'图号 {number} 当前被独立审校阻断。',
            '人工放行后该图纸进入待确认入库队列；原阻断原因会保留为审校提示，'
            '操作人、时间、备注写入审计记录。\n\n'
            '阻断原因：\n' + reason_lines + '\n\n'
            '请确认你已经人工核对图纸、图号、材质和截面图。',
            '确认放行',
        ):
            return False
        now = utc_now_iso()
        operator = getpass.getuser()
        updates = {
            's2_blocked': False,
            's2_reviewed': True,
            's2_outcome': 'needs_human_review',
            's2_advisory_reasons': list(reasons),
            's2_manual_release': True,
            's2_manual_release_by': operator,
            's2_manual_release_at': now,
            's2_manual_release_note': note or '人工复核确认无误',
        }
        try:
            self.ctx.db.transition_drawing_s2_verdict(
                drawing_id,
                expected_version=int(row['version']),
                new_status='auto_confirmed',
                confirmed_drawing_no=number,
                metadata_updates=updates,
                reviewer=operator,
                comment='人工复核放行审校阻断：' + (note or '无备注'),
            )
            with self.ctx.db.connect() as conn:
                conn.execute(
                    'INSERT INTO review_history(drawing_id,action,old_drawing_no,new_drawing_no,'
                    'old_status,new_status,comment,reviewer,created_at) VALUES (?,?,?,?,?,?,?,?,?)',
                    (drawing_id, 'manual_release_s2', row.get('drawing_no') or '', number,
                     'review_blocked', 'auto_confirmed',
                     '人工放行；' + (note or '无备注') + '；原原因：' + '；'.join(reasons[:3]),
                     operator, now),
                )
        except Exception as exc:
            self._show_guidance('人工放行未完成：' + friendly_exception(exc), 'error')
            return False
        current = self.ctx.db.get_drawing(drawing_id)
        if current:
            self._current_drawing_version = current['version']
            self._current_group_versions = {r['id']: r['version'] for r in self.ctx.db.get_drawing_group(drawing_id)}
        self.refresh(preferred_drawing_id=drawing_id)
        self._show_guidance('已人工放行，可继续确认入库。', 'success')
        if self.on_data_changed:
            self.on_data_changed()
        return True

    def save_information(self, *, refresh_after=True, on_success=None):
        if self._selection_loading or not self.business_panel.ready:
            self._show_guidance('请等待完整业务字段加载后再保存。','warn')
            return False
        did=self._current_drawing_id
        def completed(result):
            if did==self._current_drawing_id:
                current=self.ctx.db.get_drawing(did)
                if current:
                    self._current_drawing_version=current['version']
                    self._current_group_versions={r['id']:r['version'] for r in self.ctx.db.get_drawing_group(did)}
                if on_success:
                    on_success(result)
                elif refresh_after:
                    self.refresh(preferred_drawing_id=did)
            if self.on_data_changed:self.on_data_changed()
        return self.business_panel.save(on_success=completed,
            is_countersigned=self.countersign_chk.isChecked() if self.countersign_chk.isEnabled() else None,
            show_feedback=on_success is None)

    def replace_official_version(self, restore=False):
        if self._selection_loading or self.business_panel.busy or self._is_processing:
            self._show_guidance('请等待当前读取或保存完成。', 'warn')
            return False
        if self._current_drawing_id is None or not self.business_panel.ready:
            return False
        if self._current_review_status in LOCKED_REVIEW_STATUSES:
            self._show_guidance('当前图纸仍处于审校锁定状态，不能替换版本。', 'warn')
            return False
        try:
            current=self.ctx.db.get_drawing(self._current_drawing_id)
            if not current:
                raise UserFacingError('图纸记录已不存在，请刷新审核列表')
            if restore:
                if self.business_panel.has_changes():
                    self.business_panel.show_differences()
                    raise UserFacingError('请先核对右侧未保存的字段，再恢复上一版本')
                return self._preview_official_version(current['id'], restore=True)
            if current['admission_status'] in ('approved', 'superseded'):
                raise UserFacingError('请选择要入库的新版图纸，再替换已有版本')
            if not self.drawing_no_edit.text().strip():
                raise UserFacingError('请核对标题栏并填写完整图号，再替换已有版本')
            if normalize_void_status(self.void_status_combo.currentData()) != VOID_STATUS_VALID:
                raise UserFacingError('请先核实新版图纸的有效状态，再替换已有版本')
            meta = self._parse_meta(current.get('metadata_json', '{}'))
            material = meta.get('manual_confirmed_material')
            if material is None:
                material = (meta.get('recognition_evidence') or {}).get('extracted_material')
            if (self.business_panel.has_changes()
                    or self.drawing_no_edit.text().strip().upper() != str(current['drawing_no']).strip().upper()
                    or self.drawing_title_edit.text().strip() != str(current['drawing_title'] or '').strip()
                    or self.material_edit.text().strip() != str(material or '').strip()
                    or (current['file_format'] == 'pdf'
                        and bool(self.countersign_chk.isChecked()) != bool(current['is_countersigned']))):
                return self.save_information(refresh_after=False,
                    on_success=lambda _result: self._preview_official_version(current['id'], restore=False))
            return self._preview_official_version(current['id'], restore=False)
        except Exception as exc:
            self._version_failed(friendly_exception(exc))
            return False

    def _preview_official_version(self, drawing_id, *, restore):
        from core.drawing_replacement import DrawingReplacementService

        service = DrawingReplacementService(self.ctx.db, self.ctx.safety_guard)
        official, pending = self.ctx.official_library_dir, self.ctx.pending_review_dir
        countersign_override = (
            self.countersign_chk.isChecked()
            if getattr(self, "countersign_chk", None) and self.countersign_chk.isEnabled()
            else None
        )
        return self._start_version_job(
            lambda _progress: service.preview(
                drawing_id, official=official, pending=pending, restore=restore,
                countersign_override=countersign_override,
            ),
            lambda preview: self._confirm_version_preview(service, preview, restore),
            '正在检查图纸、总账和截面图差异…')

    def _start_version_job(self,operation,completed,message):
        from apps.desktop.views.workers import FunctionWorker
        if getattr(self,'_version_busy',False):return False
        self._version_busy=True
        self.setEnabled(False)
        self.status_banner.setText(message)
        worker=FunctionWorker(operation,self)
        self._version_worker=worker
        worker.progressed.connect(self.status_banner.setText)
        # 等线程完成后才清空引用和恢复操作，避免信号早于 run() 返回时重复提交。
        box={}
        worker.completed.connect(lambda result:box.update(result=result))
        worker.failed.connect(lambda error:box.update(error=error))
        def finished():
            self._version_busy=False
            self.setEnabled(True)
            self._version_worker=None
            worker.deleteLater()
            if getattr(self,'_closing',False):return
            if 'error' in box:self._version_failed(box['error'])
            elif 'result' in box:completed(box['result'])
        worker.finished.connect(finished)
        worker.start()
        return True

    def _version_failed(self,message):
        self._show_guidance(
            explain_failure(message, next_step="按上述原因处理后重试；技术详情已写入日志。"),
            "error",
        )
        self.ctx.emit_event('ADMISSION_BLOCKED','版本操作未完成',level='WARNING',extra={'error':message})

    def _confirm_version_preview(self,service,preview,restore):
        from apps.desktop.views.workflow_actions import confirm_action
        from modules.ledger_admission import HEADERS
        try:
            action='恢复上一版本' if restore else '替换已有版本'
            # 确认窗口本身就是明确确认，不再额外要求手填原因；审计保留操作人。
            reason = f"{action}（界面确认）"
            changes=[f'{HEADERS[i]}：{old if old not in (None, "") else "空"} → {new if new not in (None, "") else "空"}'
                     for i,(old,new) in enumerate(zip(preview['before_values'],preview['values'])) if old!=new]
            changes += [f"旧版记录 {i} 将归档" for i in preview['old_ids']]
            changes += [f"新启用记录 {i}" for i in preview['new_ids']]
            changes += [f'{kind}：{action}' for kind,action in preview.get('role_actions',{}).items()]
            if preview.get('ledger_sources'):
                # 替换总账原行时，历史图纸目录里的旧图会随本次替换移入版本归档。
                names = '、'.join(Path(item['path']).name for item in preview['ledger_sources'])
                changes.append(f"历史总账原图 {len(preview['ledger_sources'])} 份将移入「已替换文档」：{names}")
            changes += [f"名称：{', '.join(preview['old_titles'].values()) or '空'} → {preview['title'] or '沿用旧值'}"]
            changes += ['截面图：替换' if preview['image_changed'] else '截面图：保留旧图']
            if preview.get('ledger_row_replacement'):
                changes.append('旧版本：总账最初的一行（正式库没有同类别旧图纸）')
            old_sec = str(preview.get('old_section_image_path') or '')
            new_sec = str(preview.get('new_section_image_path') or '')
            if preview.get('image_changed') and (
                (old_sec and Path(old_sec).is_file()) or (new_sec and Path(new_sec).is_file())
            ):
                try:
                    show_section_comparison(self, old_sec, new_sec, restore=restore)
                except Exception:
                    pass  # 对比是辅助确认，不阻断本次受控替换
            if preview['missing_fields']:
                changes.append('沿用旧版，待核对：'+'、'.join(preview['missing_fields']))
            if not confirm_action(self,action+'前核对',
                    f"模具编号：{preview['number']}。将更新原 Excel 第 {preview['edits']['edit_row']} 行"
                    + ('并归档旧正式图纸。' if preview.get('old_ids')
                       else '；正式库没有同类别旧图纸，本次替换总账最初的一行。') + '\n'
                    '存放地、定尺、物料编码及备注等人工字段保留。',
                    '\n'.join(changes),'确认'+action):return False
            return self._start_version_job(lambda progress:service.execute(preview,reason=reason,progress_cb=progress,allow_cross_volume=True),
                lambda result:self._version_completed(result,restore),'正在准备总账副本和版本归档…')
        except Exception as exc:
            self._version_failed(friendly_exception(exc))
            return False

    def _version_completed(self,result,restore):
        from apps.desktop.views.workflow_actions import action_report
        action='恢复上一版本' if restore else '替换已有版本'
        try:
            self._last_ui_report_path=action_report(self.ctx,'restore_version' if restore else 'replace_version',result)
            self.ctx.emit_event('ADMISSION_RESTORED' if restore else 'ADMISSION_REPLACED',action+'完成',extra=result)
            self._last_approved_id=result['drawing_ids'][0]
            # 替换完成后留在审核页默认待审列表，不跳到「全部图纸」。
            self.set_batch_scope('',target_drawing_id=result['drawing_ids'][0],status_filter='pending_queue')
            self._show_guidance(action+'完成；原 Excel 已同步，旧版本已留档。','success')
            from apps.desktop.html_catalog_sync import schedule_html_catalog_publish
            schedule_html_catalog_publish(self.ctx)
            if self.on_data_changed:self.on_data_changed()
            return True
        except Exception as exc:
            self._show_guidance(f'版本操作未完成：{friendly_exception(exc)}','error')
            self.ctx.emit_event('ADMISSION_BLOCKED','版本操作未完成',level='WARNING',extra={'error':str(exc)})
            return False

    def confirm_and_save(self) -> bool:
        if self._is_processing:
            self._show_guidance('后台任务正在执行，请等待结束后再确认入库。','warn')
            return False
        if self._selection_loading or not self.business_panel.ready:
            self._show_guidance('完整业务字段尚未加载完成，请稍候。','warn')
            return False
        choice=self.void_status_combo.currentData()
        if choice!=VOID_STATUS_VALID:
            self._show_guidance('请使用单独的作废入口，或先核实处置结论。','warn')
            return False
        current=self.ctx.db.get_drawing(self._current_drawing_id)
        is_approved=bool(current and current['admission_status']=='approved')
        if current and not is_approved and self._current_review_status not in LOCKED_REVIEW_STATUSES:
            from core.drawing_replacement import DrawingReplacementService, role

            service = DrawingReplacementService(self.ctx.db, self.ctx.safety_guard)
            try:
                number = self.drawing_no_edit.text().strip()
                matches = service.matching_approved(current['library_id'], number)
                if matches:
                    members = self.ctx.db.get_drawing_group(current['id'])
                    # 会签勾选只对当前 PDF 成员有意义；CAD 成员不能被它会签标记，
                    # 否则整组角色集合会把 CAD 误算成 countersign 并与在库会签 PDF 冲突。
                    current_is_pdf = str(current.get('file_format') or '').strip().lower() == 'pdf'
                    pending_roles = {
                        role(dict(member, is_countersigned=self.countersign_chk.isChecked())
                             if member['id'] == current['id'] and current_is_pdf else member)
                        for member in members
                    }
                    if pending_roles.intersection(map(role, matches)):
                        self._show_guidance('已有同图号、同文件类别的正式版本，请点击「替换已有版本…」。'
                                            '如果是另一张图纸，请核对并修改图号。', 'warn')
                        return False
            except Exception as exc:
                self._show_guidance('无法核对已有版本：'+friendly_exception(exc), 'error')
                return False
        # 规则引擎红灯入库防呆门禁：存在严重规则冲突时必须弹出明确二次确认提示，禁止静默直接放行。
        # 已入库图纸改名（图号变更）会同步更新总账模具编号，改名瞬间图号暂不一致（ID-004）
        # 属于正常过渡，不作为红灯阻断；跨图号冲突仍由底层 _check_number_conflict 兜底。
        conflict_approved = False
        ambiguous_ledger_ok = False
        checks = []
        errors = []
        if hasattr(self, 'rule_card') and self.rule_card.has_errors():
            errors = self.rule_card.get_errors() if hasattr(self.rule_card, 'get_errors') else []
            if is_approved:
                errors = [e for e in errors if e.get('rule_id') != 'ID-004']
            if not is_approved or errors:
                conflict_list = "\n".join(f"• {e.get('summary', str(e))}" for e in errors) if errors else "检测到严重工程规则冲突"
                checks.append({
                    "label": "工程规则冲突",
                    "severity": "阻断需确认",
                    "detail": conflict_list,
                })
        ambiguous = False
        if not is_approved and current:
            from core.rules.engineering_admission_gate import (
                INCONCLUSIVE as _INCONCLUSIVE,
                evaluate_gate as _evaluate_gate,
                is_ambiguous_ledger_problem as _is_ambiguous_ledger_problem,
            )
            gate = _evaluate_gate(
                self.ctx.db, current,
                new_drawing_no=(self.drawing_no_edit.text().strip().upper()
                                if getattr(self, "drawing_no_edit", None) else ""),
                material_override=(self.material_edit.text().strip()
                                   if getattr(self, "material_edit", None) else ""),
            )
            ambiguous = (gate["status"] == _INCONCLUSIVE
                         and _is_ambiguous_ledger_problem(gate["reason"]))
            if ambiguous:
                checks.append({
                    "label": "总账重号归属",
                    "severity": "需人工核对",
                    "detail": "同一图号在总账中存在多条记录。请先在「当前总账」核对截面图和材质，"
                              "确认本图对应的总账行；本次放行会写入入库日志。",
                })
        if checks:
            from apps.desktop.views.workflow_actions import confirm_verification
            accepted = confirm_verification(
                self, "入库前核对清单",
                f"图号：{self.drawing_no_edit.text().strip().upper() or '(未填写)'}\n"
                f"以下 {len(checks)} 项需要你确认后才会继续入库：",
                checks, execute_text="已核对，继续入库",
            )
            if not accepted:
                self._show_guidance("已取消入库。请先完成清单中的核对项。", "warn")
                return False
            conflict_approved = bool(errors)
            ambiguous_ledger_ok = ambiguous
        if is_approved:return self.save_information()
        # Persist the complete draft before admitting; the callback only runs after
        # the existing ledger transaction succeeded and versions were refreshed.
        return self.save_information(refresh_after=False,
            on_success=lambda result:self.submit_review('confirmed','confirm',auto_advance=True,
                conflict_approved=conflict_approved, ambiguous_ledger_ok=ambiguous_ledger_ok))

    def submit_review(
        self,
        new_status: str,
        action: str,
        *,
        auto_advance: bool = True,
        conflict_approved: bool = False,
        ambiguous_ledger_ok: bool = False,
    ) -> bool:
        """提交审核并在成功时支持连续跳转；失败时保留用户输入并停留当前页给出非阻塞错误提示。"""
        # 每次提交只保留一套权威状态，先清掉上一次的提示与草稿阶段通知。
        self._show_guidance('')
        if hasattr(self.business_panel, "_set_notice"):
            self.business_panel._set_notice('')
        if self._selection_loading:
            self._show_guidance("当前图纸尚未加载完成，请稍候或刷新重试。", "warn")
            return False
        if self._current_drawing_id is None:
            return False
        if self._current_review_status in LOCKED_REVIEW_STATUSES:
            msg = f"当前图纸状态为「{STATUS_DISPLAY_MAP.get(self._current_review_status, self._current_review_status)}」，独立校验通过前禁止确认或修改。"
            self._show_guidance(msg, "error")
            self.status_banner.setText("")
            if new_status == "confirmed":
                self.ctx.emit_event(
                    "ADMISSION_BLOCKED",
                    msg,
                    level="WARN",
                    extra={
                        "reason": "locked_review_status",
                        "drawing_id": self._current_drawing_id,
                        "review_status": self._current_review_status,
                    },
                )
            return False

        chosen_void = (
            str(self.void_status_combo.currentData() or self._current_void_status)
            if hasattr(self, "void_status_combo")
            else self._current_void_status
        )
        cur_v = normalize_void_status(self._current_void_status)
        if new_status == "confirmed":
            if chosen_void != VOID_STATUS_VALID:
                msg = "疑似作废/已作废图纸禁止直接确认入正式库，请将处置结论改为「有效」或点击「确认作废」。"
                self._show_guidance(msg, "error")
                self.status_banner.setText("")
                self.ctx.emit_event(
                    "ADMISSION_BLOCKED",
                    msg,
                    level="WARN",
                    extra={
                        "reason": "void_status_not_valid",
                        "drawing_id": self._current_drawing_id,
                        "void_status": chosen_void,
                    },
                )
                return False

        new_no = self.drawing_no_edit.text().strip().upper()
        if new_status == "confirmed" and not new_no:
            msg = "保存失败：图号不能为空，请先填写或双击候选图号（当前其余编辑内容已保留）。"
            self._show_guidance(msg, "error")
            self.status_banner.setText("")
            self.ctx.emit_event(
                "ADMISSION_BLOCKED",
                msg,
                level="WARN",
                extra={
                    "reason": "empty_drawing_no",
                    "drawing_id": self._current_drawing_id,
                },
            )
            return False

        cur_id = int(self._current_drawing_id)
        cur_row = self.drawings_table.currentRow()
        snapshot_before = list(self._drawings_cache)

        ambiguous_ledger_ok = bool(ambiguous_ledger_ok)
        try:
            old_rec = self.ctx.db.get_drawing(cur_id)
            if new_status == "confirmed" and old_rec and str(old_rec.get("admission_status")) != "approved":
                from core.rules.engineering_admission_gate import (
                    INCONCLUSIVE as _INCONCLUSIVE,
                    evaluate_gate as _evaluate_gate,
                    is_ambiguous_ledger_problem as _is_ambiguous_ledger_problem,
                )
                _gate = _evaluate_gate(
                    self.ctx.db, old_rec, new_drawing_no=new_no,
                    material_override=(self.material_edit.text().strip()
                                       if getattr(self, "material_edit", None) else ""),
                )
                if (_gate["status"] == _INCONCLUSIVE
                        and _is_ambiguous_ledger_problem(_gate["reason"])
                        and not ambiguous_ledger_ok):
                    from apps.desktop.views.workflow_actions import confirm_verification
                    accepted = confirm_verification(
                        self, "入库前核对清单",
                        f"图号：{new_no}\n总账重号归属需要人工核对后才会继续入库：",
                        [{"label": "总账重号归属", "severity": "需人工核对",
                          "detail": "同一图号在总账中存在多条记录。请先在「当前总账」核对截面图和材质，"
                                    "确认本图对应的总账行；本次放行会写入入库日志。"}],
                        execute_text="已核对，继续入库",
                    )
                    if not accepted:
                        msg = "总账重号归属未确认，已停止入库。请在「当前总账」页核对后重试。"
                        self._show_guidance(msg, "warn")
                        self.status_banner.setText("")
                        self.ctx.emit_event(
                            "ADMISSION_BLOCKED", msg, level="WARN",
                            extra={"reason": "ambiguous_ledger_not_confirmed",
                                   "drawing_id": cur_id, "drawing_no": new_no},
                        )
                        return False
                    ambiguous_ledger_ok = True
            if new_status == "confirmed":
                is_pdf = bool(
                    old_rec and str(old_rec.get("file_format") or "").strip().lower() == "pdf"
                )
                eff_action = (
                    "modify_no"
                    if old_rec and str(old_rec.get("drawing_no") or "") != new_no and action == "confirm"
                    else action
                )
                self.ctx.emit_event(
                    "ADMISSION_STARTED",
                    f"开始正式入库：{new_no}",
                    extra={
                        "drawing_id": cur_id,
                        "drawing_no": new_no,
                        "action": eff_action,
                        "agent_run_id": str((old_rec or {}).get("agent_run_id") or "") or None,
                    },
                )
                # 工程冲突人工决定：单张红灯二次确认后，先落一条与当前规则结果绑定的
                # 决定记录，再请求底层入库。底层门禁会重新计算并校验该决定，防止伪造放行。
                # 已入库图纸的编辑（modify_no）不在此记录工程决定，保持与底层门禁豁免一致。
                if conflict_approved and (not old_rec or str(old_rec.get("admission_status")) != "approved"):
                    from core.rules.engineering_admission_gate import (
                        INCONCLUSIVE as _INCONCLUSIVE,
                        REVIEW_REQUIRED as _REVIEW_REQUIRED,
                        evaluate_gate as _evaluate_gate,
                        record_conflict_decision as _record_conflict_decision,
                    )
                    _gate = _evaluate_gate(
                        self.ctx.db, old_rec, new_drawing_no=new_no,
                        material_override=self.material_edit.text().strip(),
                    )
                    _ambiguous_with_errors = (
                        _gate["status"] == _INCONCLUSIVE
                        and _gate.get("ledger_ambiguous")
                        and _gate.get("drawing_only_status") == _REVIEW_REQUIRED
                    )
                    if _gate["status"] == _REVIEW_REQUIRED or _ambiguous_with_errors:
                        import getpass as _getpass
                        _record_conflict_decision(
                            self.ctx.db, cur_id,
                            new_drawing_no=new_no,
                            material_override=self.material_edit.text().strip(),
                            decision="approve",
                            reason=self.comment_edit.text().strip() or f"人工确认工程冲突后放行：{', '.join(_gate['error_rule_ids'])}",
                            operator=_getpass.getuser(),
                        )
                self.ctx.db.approve_drawing_admission(
                    cur_id,
                    new_drawing_no=new_no,
                    official_library_dir=self.ctx.official_library_dir,
                    pending_review_dir=self.ctx.pending_review_dir,
                    safety_guard=self.ctx.safety_guard,
                    drawing_title=self.drawing_title_edit.text().strip(),
                    manual_confirmed_material=self.material_edit.text().strip(),
                    is_countersigned=(self.countersign_chk.isChecked() if is_pdf else None),
                    allow_restore_valid=(cur_v != VOID_STATUS_VALID and chosen_void == VOID_STATUS_VALID),
                    action=eff_action,
                    comment=(
                        (self.comment_edit.text().strip() + "；" if self.comment_edit.text().strip() else "")
                        + "人工核对总账重号归属后放行"
                    ) if ambiguous_ledger_ok else self.comment_edit.text().strip(),
                    expected_version=self._current_drawing_version,
                    expected_group_versions=self._current_group_versions,
                    allow_cross_volume=True,
                    allow_ambiguous_ledger=ambiguous_ledger_ok,
                )
            else:
                eff_action = (
                    "modify_no"
                    if old_rec and str(old_rec.get("drawing_no") or "") != new_no and action == "confirm"
                    else action
                )
                self.ctx.db.update_drawing_review(
                    cur_id,
                    new_drawing_no=new_no,
                    new_status=new_status,
                    action=eff_action,
                    comment=self.comment_edit.text().strip(),
                    expected_version=self._current_drawing_version,
                )
                self._persist_optional_title_and_material(cur_id)
        except Exception as exc:
            from core.admission_batch import describe_failure
            reason = (
                describe_failure(exc)
                if isinstance(exc, (ValueError, PermissionError)) and getattr(exc, 'errno', None) is None
                and any("\u4e00" <= ch <= "\u9fff" for ch in str(exc or ""))
                else friendly_exception(exc)
            )
            plain_msg = f"保存失败（已保留当前输入，未发生跳转）：{reason}"
            msg = explain_failure(
                reason, next_step="当前输入已保留且未跳转；按上述原因处理后重试。"
            )
            self._show_guidance(msg, "error")
            self.status_banner.setText("")  # 权威状态只在 guidance_banner 显示一次
            if new_status == "confirmed":
                self.ctx.emit_event(
                    "ADMISSION_BLOCKED",
                    plain_msg,
                    level="ERROR",
                    extra={
                        "reason": "admission_exception",
                        "drawing_id": cur_id,
                        "drawing_no": new_no,
                        "action": action,
                        "error": str(exc),
                    },
                )
            return False

        if new_status == "confirmed":
            from apps.desktop.html_catalog_sync import schedule_html_catalog_publish
            schedule_html_catalog_publish(self.ctx)
            self.ctx.emit_event(
                "REVIEW_CONFIRMED",
                f"人工确认通过：{new_no}",
                extra={
                    "drawing_id": cur_id,
                    "drawing_no": new_no,
                    "action": action,
                },
            )
            self.ctx.emit_event(
                "ADMISSION_FINISHED",
                f"正式入库完成：{new_no}",
                extra={
                    "drawing_id": cur_id,
                    "drawing_no": new_no,
                    "action": action,
                },
            )

        # 记录回看历史（便于用户点击「上一张」回退修订）
        if not self._nav_history or self._nav_history[-1] != cur_id:
            self._nav_history.append(cur_id)
            if len(self._nav_history) > 100:
                self._nav_history.pop(0)

        if new_status=='confirmed':
            self._last_approved_id=cur_id
            self.view_result_btn.setEnabled(self.on_view_official is not None)
        self.comment_edit.clear()
        next_pending_id: Optional[int] = None
        if auto_advance:
            next_pending_id = self._find_next_actionable_id(snapshot_before, cur_row, cur_id)

        if next_pending_id is not None:
            self._batch_complete_notice = False
            self.refresh(preferred_drawing_id=next_pending_id)
            self.status_banner.setText(
                f"✔ 已审核入库 {new_no or '(无图号)'}（移至正式库），已自动跳转下一张待审图纸"
            )
        else:
            # 本批/当前范围已无其余待审项：显示完成提示，不越权跳去其他批次
            self._batch_complete_notice = (new_status == "confirmed")
            self.refresh(preferred_drawing_id=cur_id)
            if self._batch_complete_notice:
                self.status_banner.setText(
                    f"✔ 已正式入库 {new_no} — 当前范围待审核图纸已全部处理完成！"
                )
            else:
                self.status_banner.setText(
                    f"✔ 已提交审核：ID={cur_id}, 图号={new_no or '(空)'}, 状态={STATUS_DISPLAY_MAP.get(new_status, new_status)}"
                )

        if self.on_data_changed:
            self.on_data_changed()
        return True

    def go_previous(self) -> bool:
        """返回上一张查看或刚审核确认过的图纸。"""
        self._batch_complete_notice = False
        cur_row = self.drawings_table.currentRow()

        while self._nav_history:
            prev_id = self._nav_history.pop()
            if prev_id == self._current_drawing_id:
                continue
            row_idx = next(
                (i for i, it in enumerate(self._drawings_cache) if int(it["id"]) == prev_id),
                None,
            )
            if row_idx is not None:
                self._suppress_history_push = True
                self.drawings_table.blockSignals(True)
                self.drawings_table.selectRow(row_idx)
                self.drawings_table.blockSignals(False)
                self._on_drawing_selected()
                self._suppress_history_push = False
                return True
            # 若刚审核完毕导致退出待审队列，切到「已正式入库」回看该图；
            # 审核页不再提供「全部图纸」筛选，也不自动跳过去。
            rec = self.ctx.db.get_drawing(prev_id)
            if rec is not None:
                view_idx = self.status_filter.findData("approved")
                if view_idx >= 0:
                    self.status_filter.blockSignals(True)
                    self.status_filter.setCurrentIndex(view_idx)
                    self.status_filter.blockSignals(False)
                self._suppress_history_push = True
                self.refresh(preferred_drawing_id=prev_id)
                self._suppress_history_push = False
                return True

        if cur_row > 0:
            self.drawings_table.selectRow(cur_row - 1)
            return True
        self._update_nav_button_states()
        return False

    def go_next(self) -> bool:
        """前往列表中的下一张图纸。"""
        self._batch_complete_notice = False
        cur_row = self.drawings_table.currentRow()
        if cur_row + 1 < len(self._drawings_cache):
            self.drawings_table.selectRow(cur_row + 1)
            return True
        return False

    # ------------------------------------------------------------------
    # 批量入库与文件查看/整理辅助
    # ------------------------------------------------------------------

    def _checked_drawing_ids(self):
        return [int(item['id']) for r,item in enumerate(self._drawings_cache)
                if self.drawings_table.item(r,0) and self.drawings_table.item(r,0).checkState()==Qt.Checked]

    @staticmethod
    def _can_bulk_void(item):
        return (item.get('admission_status') == 'pending_review'
                and item.get('review_status') not in LOCKED_REVIEW_STATUSES
                and item.get('review_status') != 'rejected'
                and normalize_void_status(item.get('void_status')) != VOID_STATUS_CONFIRMED)

    def _update_selection_actions(self):
        from apps.desktop.views.workflow_actions import ledger_reason
        selected=self._checked_drawing_ids();reason=ledger_reason(self.ctx)
        with self.ctx.db.connect() as conn:
            count=conn.execute("SELECT COUNT(*) FROM drawings WHERE library_id=? AND review_status='auto_confirmed' AND admission_status!='approved'",(self.ctx.active_library_id,)).fetchone()[0]
        running=self.is_processing()
        last=self.ctx.db.get_drawing(self._last_approved_id) if self._last_approved_id is not None else None
        self.view_result_btn.setEnabled(bool(self.on_view_official and last and last['library_id']==self.ctx.active_library_id and last['admission_status']=='approved'))
        selected_set = set(selected)
        can_void = bool(selected) and all(
            self._can_bulk_void(item) for item in self._drawings_cache if int(item['id']) in selected_set)
        self.delete_selected_btn.setEnabled(can_void and not running)
        self.delete_selected_btn.setToolTip("作废所选待审图纸，文件与记录留档" if can_void else "批量作废只处理待审图纸；已入库图纸请逐张核对")
        self.batch_confirm_btn.setText(f"入库所选（{len(selected)}）")
        self.batch_confirm_btn.setEnabled(bool(selected) and not running and not reason)
        self.batch_confirm_btn.setToolTip(reason or ("请先勾选图纸" if not selected else "先检查并确认，关联文件将按图组一起入库"))
        # 入库被前置条件挡住时，明确告诉用户卡在哪、怎么解除
        if reason and self.on_goto_ledger is not None:
            self.ledger_hint_lbl.setText(
                f'<a href="goto_ledger" style="color:#c0392b;">⚠ {reason} · 点此去导入</a>'
            )
            self.ledger_hint_lbl.setVisible(True)
        else:
            self.ledger_hint_lbl.clear()
            self.ledger_hint_lbl.setVisible(False)
        self.save_confirmed_btn.setText(f"全库预确认入库（{count}）")
        self.save_confirmed_btn.setEnabled(bool(count) and not running and not reason)
        self.save_confirmed_btn.setToolTip(reason or ("当前无预确认图纸" if not count else "范围：当前图库全部批次；执行前显示检查清单"))
        self.link_group_btn.setEnabled(len(selected)>=2 and not running)
        self.link_group_btn.setToolTip("至少勾选两个文件，核对图号和文件角色后关联" if len(selected)<2 else "关联后审核及作废操作将处理整组")

    def _on_ledger_hint_clicked(self, _link: str) -> None:
        """点击入库前置引导：跳转到导入页的「导入当前图库」。"""
        if self.on_goto_ledger is not None:
            self.on_goto_ledger()

    def view_official_result(self):
        if self._last_approved_id is not None and self.on_view_official:
            self.on_view_official(self._last_approved_id)

    def _batch_inputs_saved(self):
        if self.business_panel.has_changes():
            self.business_panel.show_differences()
            self._show_guidance('右侧字段有未保存修改，请先保存信息。','warn')
            return False
        if self._selection_loading or not self.business_panel.ready:
            self._show_guidance('请等待当前图纸加载完成后再执行批量操作。', 'warn')
            return False
        if self._current_drawing_id is None:return True
        overrides=self._information_overrides()
        if overrides.get('fields') or 'title' in overrides or 'is_countersigned' in overrides:
            show_toast(self, '当前表单有未保存修改，请先保存再执行批量操作', toast_type='warning')
            return False
        return True

    def show_preflight(self):
        from apps.desktop.views.workflow_actions import confirm_admission
        ids=self._checked_drawing_ids() or ([self._current_drawing_id] if self._current_drawing_id is not None else [])
        confirm_admission(self.ctx,self,ids,preview_only=True)

    def show_current_report(self):
        from apps.desktop.views.workflow_actions import show_report
        row=self._get_selected_record() or {};meta=self._parse_meta(row.get('metadata_json','{}'))
        show_report(self.ctx,self,explicit=getattr(self,'_last_ui_report_path',None),
            run_id=row.get('agent_run_id',''),run_dir=meta.get('sandbox_run_dir'),opener=self.file_opener)

    def confirm_all_auto_confirmed(self) -> int:
        if self.ctx.active_library_id is None:
            return 0
        if self.is_processing():
            self._show_guidance("请等待当前处理任务结束后再入库。", "warn")
            return 0
        if not self._batch_inputs_saved():return 0
        from apps.desktop.views.workflow_actions import confirm_admission
        with self.ctx.db.connect() as conn:
            ids=[r[0] for r in conn.execute("SELECT id FROM drawings WHERE library_id=? AND review_status='auto_confirmed' AND admission_status!='approved' ORDER BY id",(self.ctx.active_library_id,))]
        self.ctx.emit_event(
            "ADMISSION_STARTED",
            f"开始批量入库（自动预确认，候选 {len(ids)} 组）",
            extra={"mode": "auto_confirmed", "candidate_count": len(ids), "library_id": self.ctx.active_library_id},
        )
        preflight=confirm_admission(self.ctx,self,ids,only_auto=True)
        if preflight is None:
            self.ctx.emit_event(
                "ADMISSION_BLOCKED",
                "批量入库已取消或前置检查未通过",
                level="WARN",
                extra={"mode": "auto_confirmed", "candidate_count": len(ids), "reason": "precheck_cancelled"},
            )
            return 0
        if preflight['library_id']!=self.ctx.active_library_id:
            self._show_guidance("图库已切换，请重新前置检查。","warn");return 0
        failures = list(preflight['blocked'])
        stopped=False
        try:
            promoted = self.ctx.db.promote_auto_confirmed(
                self.ctx.active_library_id,
                official_library_dir=self.ctx.official_library_dir,
                pending_review_dir=self.ctx.pending_review_dir,
                safety_guard=self.ctx.safety_guard,
                failures=failures,
                candidate_ids=preflight['ready'], expected_versions=preflight['versions'],
                allow_cross_volume=True,
            )
        except Exception as exc:
            promoted=list(getattr(exc,'promoted_ids',[]))
            failures.append(f'入库已中止，需先处理恢复问题：{friendly_exception(exc)}')
            stopped=True
            self.ctx.emit_event(
                "ADMISSION_BLOCKED",
                f"批量入库中止，需先处理恢复问题：{friendly_exception(exc)}",
                level="ERROR",
                extra={
                    "mode": "auto_confirmed",
                    "reason": "recovery_or_admission_exception",
                    "promoted_count": len(promoted),
                    "error": str(exc),
                },
            )
        self.status_banner.setText(
            ("预确认入库已中止：" if stopped else "预确认入库完成：")
            + f"已入库 {len(promoted)} 份，失败/跳过 {len(failures)} 组。"
            + (" 原因：" + "；".join(failures[:5]) if failures else "")
        )
        self.ctx.emit_event(
            "ADMISSION_FINISHED",
            f"自动预确认入库结束：已入库 {len(promoted)} 份，失败/跳过 {len(failures)} 组",
            level="ERROR" if stopped else ("WARN" if failures else "INFO"),
            extra={
                "mode": "auto_confirmed",
                "promoted_count": len(promoted),
                "failure_count": len(failures),
                "stopped": stopped,
            },
        )
        from apps.desktop.views.workflow_actions import action_report
        self._last_ui_report_path=action_report(self.ctx,'batch_auto_admission',{'admitted_ids':promoted,'failures':failures,'stopped':stopped})
        if promoted:
            self._last_approved_id=promoted[0]
            self.view_result_btn.setEnabled(self.on_view_official is not None)
        self.refresh()
        if self.on_data_changed:
            self.on_data_changed()
        return len(promoted)

    def select_all_pending(self):
        eligible = [(r, item) for r, item in enumerate(self._drawings_cache)
                    if self._can_bulk_void(item)]
        eligible_rows = {r for r, _ in eligible}
        checked = not all(self.drawings_table.item(r, 0).checkState() == Qt.Checked
                          for r in eligible_rows)
        # itemChanged 每次都会触发 _update_selection_actions()（含全表 COUNT 与总账查询）。
        # 批量勾选期间屏蔽信号，结束后统一刷新一次，避免「全选 N 行」变成 N 次全表扫描。
        self.drawings_table.blockSignals(True)
        try:
            for r, item in enumerate(self._drawings_cache):
                box = self.drawings_table.item(r, 0)
                if box:
                    box.setCheckState(Qt.Checked if checked and r in eligible_rows
                                      else Qt.Unchecked)
        finally:
            self.drawings_table.blockSignals(False)
        self._update_selection_actions()

    def delete_selected_pending(self):
        """Compatibility entry point: the UI action now means void, never delete."""
        if self.is_processing():
            self._show_guidance('请等待当前任务完成后再作废。', 'warn')
            return
        ids = self._checked_drawing_ids()
        if not ids:
            self._show_guidance('请先勾选要作废的图纸。', 'warn')
            return
        selected = set(ids)
        rows = [item for item in self._drawings_cache if int(item['id']) in selected]
        if len(rows) != len(ids) or not all(self._can_bulk_void(item) for item in rows):
            self._show_guidance('批量作废只处理待审图纸，已入库图纸请逐张核对后作废。', 'warn')
            return
        versions = {int(item['id']): int(item['version']) for item in rows}
        from apps.desktop.views.workflow_actions import confirm_action
        if not confirm_action(self, '作废所选图纸',
            f'将作废勾选的 {len(ids)} 份待审图纸。文件及操作记录保留。\n\n'
            '图组必须完整勾选；失败的组保持原状。',
            execute_text='确认作废'):
            return
        self._start_cleanup_async(ids, versions)

    # ------------------------------------------------------------------
    # 审校阻断清理（物理删记录 + 文件隔离，保留隔离产物可回滚）
    # ------------------------------------------------------------------
    def _build_blocked_cleanup_service(self):
        from core.review_blocked_cleanup import ReviewBlockedCleanupService
        return ReviewBlockedCleanupService(
            self.ctx.db,
            self.ctx.sandbox_dir,
            self.ctx.pending_review_dir,
            self.ctx.official_library_dir,
            self.ctx.safety_guard,
        )

    def purge_review_blocked(self) -> None:
        """清理全部审校阻断记录；范围锁死，二次确认，异步执行。"""
        if self.is_processing():
            self._show_guidance('请等待当前任务完成后再清理审校阻断。', 'warn')
            return
        if self.ctx.active_library_id is None:
            self._show_guidance('请先选择当前图库再清理。', 'warn')
            return
        service = self._build_blocked_cleanup_service()
        try:
            preview = service.preview(self.ctx.active_library_id)
        except Exception as exc:
            self._show_guidance(f'无法读取审校阻断列表：{friendly_exception(exc)}', 'error')
            return
        if not preview.get('count'):
            self._show_guidance('当前图库没有需要清理的审校阻断图纸。', 'info')
            return

        run_ids = preview.get('run_ids') or []
        scope = f'共 {len(run_ids)} 个处理批次' if run_ids else '当前图库未关联批次的阻断记录'
        unsafe = preview.get('unsafe') or []
        detail_lines = [
            f'将清理 {preview["count"]} 份审校阻断图纸（状态：审校阻断 / 处理失败）。',
            f'涉及范围：{scope}',
            f'将先隔离 {preview["file_count"]} 份拆分产物，校验后彻底清除（不可找回）。',
            '源图纸文件（个人目录）不会被删除；已正式入库图纸不受影响。',
            '此操作会物理删除这些记录，且不生成整库备份。',
        ]
        if unsafe:
            detail_lines.append(
                f'注意：有 {len(unsafe)} 个文件位于非受管目录，将保留文件、仅删除对应记录。'
            )
        from apps.desktop.views.workflow_actions import confirm_action
        if not confirm_action(self, '清理审校阻断',
                '将清理当前图库全部审校阻断图纸，此操作不可撤销。',
                '\n'.join(detail_lines), execute_text='确认清理'):
            return
        versions = {int(r['id']): int(r['version']) for r in service.list_blocked(self.ctx.active_library_id)}
        self._start_purge_blocked_async(service, versions)

    def _start_purge_blocked_async(self, service, versions: Dict[int, int]) -> bool:
        if self._purge_worker is not None and self._purge_worker.isRunning():
            self._show_guidance('清理任务正在进行，请稍候。', 'warn')
            return False
        self._set_processing_state(True, '⏳ 正在清理审校阻断记录，文件将移入隔离目录…')
        worker = ReviewBlockedPurgeWorker(service, self.ctx.active_library_id, versions, parent=self)
        worker.progressed.connect(self._on_cleanup_progress)
        worker.completed.connect(self._on_purge_blocked_completed)
        worker.failed.connect(self._on_purge_blocked_failed)
        worker.finished.connect(self._clear_purge_worker)
        self._purge_worker = worker
        worker.start()
        return True

    def _on_purge_blocked_completed(self, result: Any) -> None:
        result = dict(result or {})
        skipped = result.get('skipped') or []
        message = (
            f"已清理 {result.get('deleted_records', 0)} 份审校阻断图纸，"
            f"清除 {result.get('purged_files', 0)} 份拆分产物。"
        )
        if result.get('pending_files'):
            message += f" 另有 {result['pending_files']} 份因校验未过暂留隔离区。"
        if skipped:
            message += f" 保留/跳过 {len(skipped)} 项。"
        from apps.desktop.views.workflow_actions import action_report
        try:
            self._last_ui_report_path = action_report(self.ctx, 'purge_review_blocked', result)
        except Exception:
            pass
        self.ctx.emit_event('REVIEW_BLOCKED_PURGED', message, extra=result)
        self.refresh()
        self._set_processing_state(False, message)
        if self.on_data_changed:
            self.on_data_changed()

    def _on_purge_blocked_failed(self, err_text: str) -> None:
        message = f'清理审校阻断未完成：{friendly_error(err_text)}'
        self._show_guidance(message, 'error')
        self.ctx.emit_event('REVIEW_BLOCKED_PURGE_FAILED', message, level='WARNING')
        self.refresh()
        self._set_processing_state(False, message)
        if self.on_data_changed:
            self.on_data_changed()

    def _clear_purge_worker(self) -> None:
        sender = self.sender()
        worker = sender if isinstance(sender, ReviewBlockedPurgeWorker) else self._purge_worker
        if worker is None:
            return
        if worker is self._purge_worker:
            self._purge_worker = None
        if worker.isRunning():
            worker.wait(5000)
        worker.deleteLater()

    # ------------------------------------------------------------------
    # 审校阻断退回待审（只改状态，不删记录、不动文件）
    # ------------------------------------------------------------------
    def _build_blocked_requeue_service(self):
        from core.blocked_requeue import BlockedRequeueService
        return BlockedRequeueService(self.ctx.db, audit_dir=self.ctx.logs_dir)

    def requeue_review_blocked(self) -> None:
        """把审校阻断记录退回待人工审核队列；二次确认后异步执行。"""
        if self.is_processing():
            self._show_guidance('请等待当前任务完成后再退回审校阻断。', 'warn')
            return
        if self.ctx.active_library_id is None:
            self._show_guidance('请先选择当前图库再退回。', 'warn')
            return

        service = self._build_blocked_requeue_service()
        try:
            preview = service.preview(self.ctx.active_library_id)
        except Exception as exc:
            self._show_guidance(f'无法读取审校阻断列表：{friendly_exception(exc)}', 'error')
            return
        if not preview.get('count'):
            self._show_guidance('当前图库没有审校阻断记录，无需退回。', 'info')
            return

        reasons = preview.get('reasons') or []
        detail_lines = [
            f'将把 {preview["count"]} 份审校阻断图纸退回「待人工审核」队列。',
            f'涉及范围：{len(preview.get("run_ids") or [])} 个处理批次',
        ]
        if reasons:
            detail_lines.append('阻断原因分布：')
            detail_lines.extend(f'  · {item["label"]}：{item["count"]} 份' for item in reasons[:5])
        detail_lines.extend([
            '只修改审核状态，不删除任何记录，不移动或删除任何文件。',
            '原阻断原因会写入该记录的退回历史，可随时追溯。',
            '退回后这些图纸进入人工复核，不会自动变成已确认或已入库。',
        ])

        from apps.desktop.views.workflow_actions import confirm_action
        if not confirm_action(
            self, '阻断退回待审',
            f'将 {preview["count"]} 份审校阻断图纸退回待人工审核队列。',
            '\n'.join(detail_lines), execute_text='确认退回',
        ):
            return

        self._start_requeue_blocked_async(service, preview.get('versions') or {})

    def _start_requeue_blocked_async(self, service, versions: Dict[int, int]) -> bool:
        worker = getattr(self, '_requeue_worker', None)
        if worker is not None and worker.isRunning():
            self._show_guidance('退回任务正在进行，请稍候。', 'warn')
            return False
        self._set_processing_state(True, '⏳ 正在把审校阻断记录退回待审…')
        from apps.desktop.views.workers import BlockedRequeueWorker
        worker = BlockedRequeueWorker(service, self.ctx.active_library_id, versions, parent=self)
        worker.progressed.connect(self._on_cleanup_progress)
        worker.completed.connect(self._on_requeue_blocked_completed)
        worker.failed.connect(self._on_requeue_blocked_failed)
        worker.finished.connect(self._clear_requeue_worker)
        self._requeue_worker = worker
        worker.start()
        return True

    def _on_requeue_blocked_completed(self, result: Any) -> None:
        result = dict(result or {})
        count = result.get('requeued', 0)
        message = f'已退回 {count} 份审校阻断图纸，转入待人工审核队列。'
        reasons = result.get('reasons') or []
        if reasons:
            message += '（' + '；'.join(f'{r["label"]} {r["count"]} 份' for r in reasons[:3]) + '）'
        try:
            from apps.desktop.views.workflow_actions import action_report
            self._last_ui_report_path = action_report(self.ctx, 'requeue_review_blocked', result)
        except Exception:
            pass
        self.ctx.emit_event('REVIEW_BLOCKED_REQUEUED', message, extra=result)
        self.refresh()
        self._set_processing_state(False, message)
        self._show_guidance(message, 'info')
        if self.on_data_changed:
            self.on_data_changed()

    def _on_requeue_blocked_failed(self, err_text: str) -> None:
        message = f'退回待审未完成：{friendly_error(err_text)}'
        self._show_guidance(message, 'error')
        self.ctx.emit_event('REVIEW_BLOCKED_REQUEUE_FAILED', message, level='WARNING')
        self.refresh()
        self._set_processing_state(False, message)
        if self.on_data_changed:
            self.on_data_changed()

    def _clear_requeue_worker(self) -> None:
        from apps.desktop.views.workers import BlockedRequeueWorker
        sender = self.sender()
        worker = sender if isinstance(sender, BlockedRequeueWorker) else getattr(self, '_requeue_worker', None)
        if worker is None:
            return
        if worker is getattr(self, '_requeue_worker', None):
            self._requeue_worker = None
        if worker.isRunning():
            worker.wait(5000)
        worker.deleteLater()

    def _start_cleanup_async(self, ids: List[int], versions: Dict[int, int]) -> bool:
        """后台执行受控作废，保留文件和记录。"""
        if self._cleanup_worker is not None and self._cleanup_worker.isRunning():
            self._show_guidance("作废任务正在进行，请稍候。", "warn")
            return False
        self._cleanup_ids = list(ids)
        self._set_processing_state(
            True,
            f"⏳ 正在后台作废 {len(ids)} 份图纸并同步总账，文件和记录保留...",
        )
        from core.drawing_void import BatchVoidService
        worker = VoidWorker(
            BatchVoidService(self.ctx.db, self.ctx.pending_review_dir, self.ctx.official_library_dir, self.ctx.safety_guard),
            self.ctx.active_library_id,
            ids,
            expected_versions=versions,
            parent=self,
        )
        worker.progressed.connect(self._on_cleanup_progress)
        worker.completed.connect(self._on_cleanup_completed)
        worker.failed.connect(self._on_cleanup_failed)
        worker.finished.connect(self._clear_cleanup_worker)
        self._cleanup_worker = worker
        worker.start()
        return True

    def _write_cleanup_report(self, payload: Dict[str, Any], summary: str) -> None:
        from apps.desktop.views.workflow_actions import action_report
        self._last_ui_report_path = action_report(
            self.ctx, 'void_selected',
            {'selected_ids': list(self._cleanup_ids or []), 'summary': summary, **payload},
        )

    def _on_cleanup_progress(self, pct: int, text: str) -> None:
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(max(0, min(100, int(pct))))
        if text:
            self.status_banner.setText(f"⏳ {text}")

    def _on_cleanup_completed(self, result: Any) -> None:
        result = dict(result or {})
        skipped = result.get("skipped") or []
        message = (f"已作废 {result.get('voided_records', 0)} 份图纸；文件及记录留档，保留 {len(skipped)} 组。")
        if skipped:
            message += " 原因：" + "；".join(friendly_error(x.get("reason")) for x in skipped[:3] if x.get("reason"))
        self._write_cleanup_report({'result': result}, message)
        self.ctx.emit_event('DRAWINGS_VOIDED', message, extra=result)
        self.refresh()
        self._set_processing_state(False, message)
        if self.on_data_changed:
            self.on_data_changed()

    def _on_cleanup_failed(self, err_text: str) -> None:
        message = f"作废未完成：{friendly_error(err_text)}。恢复日志已保留。"
        self._write_cleanup_report({'error': err_text}, message)
        self.refresh()
        self._set_processing_state(False, message)
        if self.on_data_changed:
            self.on_data_changed()

    def link_checked_group(self) -> bool:
        selected = [item for r, item in enumerate(self._drawings_cache)
                    if self.drawings_table.item(r, 0)
                    and self.drawings_table.item(r, 0).checkState() == Qt.Checked]
        from apps.desktop.views.workflow_actions import confirm_action
        if len(selected)<2:
            self._show_guidance("至少勾选两个文件才能关联图组。","warn");return False
        if not confirm_action(self,"关联文件为图组",f"将关联 {len(selected)} 个勾选文件。之后入库和作废会按图组处理；修改图号仍仅影响当前文件。",
            "\n".join(f"#{r['id']} {r['drawing_no']} {r['file_format']}" for r in selected),"确认关联"):
            return False
        try:
            gid = self.ctx.db.link_drawing_group(
                [int(r["id"]) for r in selected],
                expected_versions={int(r["id"]): int(r["version"]) for r in selected},
            )
        except Exception as exc:
            self._show_guidance(f"关联失败：{friendly_exception(exc)}", "error")
            return False
        from apps.desktop.views.workflow_actions import action_report
        self._last_ui_report_path=action_report(self.ctx,'link_group',{'drawing_ids':[r['id'] for r in selected],'group_id':gid})
        self.refresh(preferred_drawing_id=int(selected[0]["id"]))
        self.status_banner.setText(f"已关联 {len(selected)} 个文件为同一图组；保存将整组入库。")
        if self.on_data_changed:
            self.on_data_changed()
        return True

    def batch_confirm_checked(self) -> int:
        """勾选确认并整组入库。

        入库逐条移文件 + 校验哈希，全在主线程跑会把界面冻住（11 条就明显卡顿、
        期间软件点不动）。因此前置检查仍在主线程（要弹确认框），真正的入库循环
        交给 BatchAdmissionWorker 后台执行，主线程只更新进度。
        返回 0 仅表示"没有发起入库"，实际结果在完成回调里汇总。
        """
        if self.is_processing():
            self._show_guidance("请等待当前处理结束后再入库。", "warn")
            return 0
        if not self._batch_inputs_saved():
            return 0
        from apps.desktop.views.workflow_actions import confirm_admission
        checked_ids = self._checked_drawing_ids()
        self.ctx.emit_event(
            "ADMISSION_STARTED",
            f"开始批量入库（勾选确认，候选 {len(checked_ids)} 组）",
            extra={"mode": "checked", "candidate_count": len(checked_ids), "library_id": self.ctx.active_library_id},
        )
        preflight = confirm_admission(self.ctx, self, checked_ids)
        if preflight is None:
            self.ctx.emit_event(
                "ADMISSION_BLOCKED",
                "批量入库已取消或前置检查未通过",
                level="WARN",
                extra={"mode": "checked", "candidate_count": len(checked_ids), "reason": "precheck_cancelled"},
            )
            return 0
        if preflight['library_id'] != self.ctx.active_library_id:
            self._show_guidance("图库已切换，请重新前置检查。", "warn")
            return 0

        from core.admission_batch import BatchAdmissionService
        from apps.desktop.views.workers import BatchAdmissionWorker

        service = BatchAdmissionService(
            self.ctx.db,
            official_library_dir=self.ctx.official_library_dir,
            pending_review_dir=self.ctx.pending_review_dir,
            safety_guard=self.ctx.safety_guard,
        )
        ready = [int(i) for i in preflight['ready']]
        self._admission_failures = list(preflight['blocked'])
        self._set_processing_state(True, f'⏳ 正在入库 0/{len(ready)} 组，界面可继续浏览…')
        worker = BatchAdmissionWorker(service, ready, preflight['versions'], parent=self)
        worker.progressed.connect(self._on_batch_admission_progress)
        worker.completed.connect(self._on_batch_admission_completed)
        worker.failed.connect(self._on_batch_admission_failed)
        worker.finished.connect(self._clear_batch_admission_worker)
        self._admission_worker = worker
        worker.start()
        return 0

    def _on_batch_admission_progress(self, done: int, total: int, text: str) -> None:
        # 进度条 + 文案由主线程更新，后台线程只发信号
        self.status_banner.setText(f"⏳ 正在进行工作台批量确认入库（{done}/{total} 组）…")
        if hasattr(self, 'progress_bar'):
            try:
                self.progress_bar.setMaximum(max(1, int(total)))
                self.progress_bar.setValue(int(done))
            except Exception:
                pass

    def _on_batch_admission_completed(self, result: Any) -> None:
        result = dict(result or {})
        confirmed_cnt = int(result.get('confirmed', 0))
        failures = list(self._admission_failures)
        failures.extend(result.get('failures') or [])
        stopped = bool(result.get('stopped'))

        message = (
            ("批量入库已中止：" if stopped else "批量入库完成：")
            + f"已入库 {confirmed_cnt} 份，失败/跳过 {len(failures)} 组。"
        )
        # 失败原因常常整批一致（典型：图号为空）。全部相同就合并成一句，
        # 不再把同样的话重复 11 遍，用户扫一眼就知道该改什么。
        details = list(result.get('failure_details') or [])
        distinct = {d.get('reason') for d in details if d.get('reason')}
        if len(distinct) == 1 and len(details) > 1:
            message += f" 全部因：{distinct.pop()}"
        elif failures:
            message += " 原因：" + "；".join(failures[:3])

        if confirmed_cnt > 0:
            from apps.desktop.html_catalog_sync import schedule_html_catalog_publish
            schedule_html_catalog_publish(self.ctx)
        last_id = result.get('last_approved_id')
        if last_id is not None:
            self._last_approved_id = int(last_id)
            self.view_result_btn.setEnabled(self.on_view_official is not None)

        self.ctx.emit_event(
            "ADMISSION_FINISHED",
            f"勾选批量入库结束：已入库 {confirmed_cnt} 份，失败/跳过 {len(failures)} 组",
            level="WARN" if failures else "INFO",
            extra={
                "mode": "checked",
                "admitted_count": confirmed_cnt,
                "failure_count": len(failures),
            },
        )
        if failures:
            self.ctx.emit_event(
                "ADMISSION_BLOCKED",
                "批量入库存在失败或跳过的图组",
                level="WARN",
                extra={
                    "mode": "checked",
                    "reason": "partial_failure",
                    "failure_count": len(failures),
                    "failures": failures[:10],
                },
            )
        from apps.desktop.views.workflow_actions import action_report
        try:
            self._last_ui_report_path = action_report(
                self.ctx, 'batch_checked_admission',
                {'admitted_count': confirmed_cnt, 'failures': failures})
        except Exception:
            pass
        self._set_processing_state(False, message)
        if failures and confirmed_cnt == 0:
            self._show_guidance(message, 'error')
        self.refresh()
        if self.on_data_changed:
            self.on_data_changed()

    def _on_batch_admission_failed(self, err_text: str) -> None:
        message = f'批量入库未完成：{err_text}'
        self._show_guidance(message, 'error')
        self.ctx.emit_event('ADMISSION_FINISHED', message, level='WARNING',
                            extra={'mode': 'checked', 'error': err_text})
        self._set_processing_state(False, message)
        self.refresh()

    def _clear_batch_admission_worker(self) -> None:
        from apps.desktop.views.workers import BatchAdmissionWorker
        sender = self.sender()
        worker = sender if isinstance(sender, BatchAdmissionWorker) else getattr(self, '_admission_worker', None)
        if worker is None:
            return
        if worker is getattr(self, '_admission_worker', None):
            self._admission_worker = None
        if worker.isRunning():
            worker.wait(5000)
        worker.deleteLater()

    def open_selected_derived_file(self) -> tuple[bool, str]:
        rec = self._get_selected_record()
        if not rec:
            msg = "请先在左侧选择一条图纸记录"
            self.status_banner.setText(f"⚠ {msg}")
            return False, msg
        target_p = (
            str(rec.get("official_file_path") or "").strip()
            or str(rec.get("staging_file_path") or "").strip()
            or str(rec.get("derived_file_path") or "").strip()
        )
        ok, msg = open_or_locate_local_file(
            target_p,
            locate_in_explorer=False,
            file_opener=self.file_opener,
        )
        self.status_banner.setText(("✔ " if ok else "⚠ ") + msg)
        return ok, msg

    def locate_selected_source_file(self) -> tuple[bool, str]:
        rec = self._get_selected_record()
        if not rec:
            msg = "请先在左侧选择一条图纸记录"
            self.status_banner.setText(f"⚠ {msg}")
            return False, msg
        ok, msg = open_or_locate_local_file(
            rec.get("source_file_path", ""),
            locate_in_explorer=True,
            file_opener=self.file_opener,
        )
        self.status_banner.setText(("✔ " if ok else "⚠ ") + msg)
        return ok, msg

    def organize_output_root(self) -> Path:
        return (self.ctx.sandbox_dir / "整理输出").resolve()

    def _on_countersign_toggled(self, checked: bool) -> None:
        if self._selection_loading or self._current_drawing_id is None:
            return
        cur_id = int(self._current_drawing_id)
        draft_no = self.drawing_no_edit.text()
        draft_title = self.drawing_title_edit.text()
        draft_mat = self.material_edit.text()
        draft_cmt = self.comment_edit.text()
        try:
            self.ctx.db.set_drawing_countersign(cur_id, bool(checked))
        except Exception as exc:
            self.countersign_chk.blockSignals(True)
            self.countersign_chk.setChecked(not checked)
            self.countersign_chk.blockSignals(False)
            self.status_banner.setText(f"⚠ 切换会签状态失败: {friendly_exception(exc)}")
            return
        self.status_banner.setText(
            f"✔ 已手动{'标记' if checked else '取消'}会签 PDF（ID={cur_id}）"
        )
        self.refresh(preferred_drawing_id=cur_id)
        if self._current_drawing_id == cur_id:
            key = (self.ctx.active_library_id, cur_id, self._current_drawing_version)
            self._pending_selection_draft = (key, (draft_no, draft_title, draft_mat, draft_cmt))
        if self.on_data_changed:
            self.on_data_changed()

    def organize_selected_drawings(self) -> Dict[str, Any]:
        if self.ctx.active_library_id is None:
            return {"total_targets": 0, "organized_count": 0, "pending_check_count": 0}
        ids: List[int] = []
        for r, item in enumerate(self._drawings_cache):
            chk = self.drawings_table.item(r, 0)
            if chk and chk.checkState() == Qt.Checked:
                if str(item.get("admission_status") or "") == ADMISSION_STATUS_APPROVED:
                    ids.append(int(item["id"]))
        if not ids and self._current_drawing_id is not None:
            cur_rec = self.ctx.db.get_drawing(int(self._current_drawing_id))
            if cur_rec and str(cur_rec.get("admission_status") or "") == ADMISSION_STATUS_APPROVED:
                ids.append(int(self._current_drawing_id))
        if not ids:
            self.status_banner.setText("⚠ 仅已人工审核正式入库的图纸允许按图号整理归档。")
            return {"total_targets": 0, "organized_count": 0, "pending_check_count": 0}
        from apps.desktop.views.workflow_actions import organize_with_preview
        summary=organize_with_preview(self.ctx,self,ids,self.organize_output_root())
        if summary is None:return {"total_targets":0,"organized_count":0,"pending_check_count":0}
        self.refresh()
        if self.on_data_changed:
            self.on_data_changed()
        return summary

    def organize_confirmed_batch(self) -> Dict[str, Any]:
        if self.ctx.active_library_id is None:
            return {"total_targets": 0, "organized_count": 0, "pending_check_count": 0}
        approved_rows = self.ctx.db.list_official_drawings(int(self.ctx.active_library_id), limit=5000)
        ids = [int(r["id"]) for r in approved_rows]
        if not ids:
            self.status_banner.setText("⚠ 当前图库暂无已正式入库图纸可整理归档。")
            return {"total_targets": 0, "organized_count": 0, "pending_check_count": 0}
        from apps.desktop.views.workflow_actions import organize_with_preview
        summary=organize_with_preview(self.ctx,self,ids,self.organize_output_root())
        if summary is None:return {"total_targets":0,"organized_count":0,"pending_check_count":0}
        self.refresh()
        if self.on_data_changed:
            self.on_data_changed()
        return summary

    def open_organize_directory(self) -> tuple[bool, str]:
        out_dir = self.organize_output_root()
        self.ctx.safety_guard.assert_writable(out_dir, operation="open_organize_directory")
        ok, msg = open_or_locate_local_file(
            out_dir,
            locate_in_explorer=False,
            file_opener=self.file_opener,
        )
        self.status_banner.setText(("✔ " if ok else "⚠ ") + msg)
        return ok, msg

    # ------------------------------------------------------------------
    # 后台拆分兼容入口（供工作台快速导入及集成测试调用）
    # ------------------------------------------------------------------

    def is_processing(self) -> bool:
        return self._is_processing or getattr(self,'_version_busy',False) or self._selection_loading or self.business_panel.busy

    def wait_for_background(self, timeout_ms: int = 30000) -> bool:
        version=getattr(self,'_version_worker',None)
        if version is not None and version.isRunning() and not version.wait(timeout_ms):return False
        w = self._worker
        if w is not None and w.isRunning():
            return bool(w.wait(timeout_ms))
        return True

    def wait_for_cleanup(self, timeout_ms: int = 60000) -> bool:
        """等待后台清理线程结束（供集成测试与窗口关闭时使用）。"""
        w = self._cleanup_worker
        if w is not None and w.isRunning():
            return bool(w.wait(timeout_ms))
        return True

    def _set_processing_state(self, running: bool, banner_text: Optional[str] = None) -> None:
        self._is_processing = running
        self.save_confirmed_btn.setEnabled(not running)
        self.batch_confirm_btn.setEnabled(not running)
        if hasattr(self, "purge_blocked_btn"):
            self.purge_blocked_btn.setEnabled(not running)
        if hasattr(self, "requeue_blocked_btn"):
            self.requeue_blocked_btn.setEnabled(not running)
        # 后台任务运行期间冻结列表切行：切行会触发图纸切换与表单重载，
        # 与正在进行的作废/入库事务叠加会造成同一图纸并发重入。
        if hasattr(self, "drawings_table"):
            self.drawings_table.setEnabled(not running)
        self._update_selection_actions()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setVisible(running)
        if banner_text is not None:
            self.status_banner.setText(banner_text)

    def _on_task_manager_event(self, event: str, payload: Dict[str, Any]) -> None:
        if not self._is_processing:
            return
        stage = str(payload.get("stage") or "").strip()
        if not stage and event == "task_created":
            stage = "已创建后台拆分与识别任务"
        if stage:
            try:
                self._agent_stage_signal.emit(stage)
            except RuntimeError:
                pass

    def _on_background_stage(self, stage: str) -> None:
        if self._is_processing and stage:
            self.status_banner.setText(f"⏳ 正在处理（{friendly_task_stage(stage)}）...")

    def _clear_worker_ref(self) -> None:
        sender = self.sender()
        w = sender if isinstance(sender, DrawingProcessWorker) else self._worker
        if w is None:
            return
        if w is self._worker:
            self._worker = None
        if w.isRunning():
            w.wait(5000)
        w.deleteLater()

    def _clear_cleanup_worker(self) -> None:
        sender = self.sender()
        w = sender if isinstance(sender, VoidWorker) else self._cleanup_worker
        if w is None:
            return
        if w is self._cleanup_worker:
            self._cleanup_worker = None
        if w.isRunning():
            w.wait(5000)
        w.deleteLater()

    def _on_worker_completed(self, report: AgentExecutionReport) -> None:
        if report is not None and getattr(report, "task_id", ""):
            self.ctx.db.stage_run_units_to_pending_review(
                str(report.task_id),
                self.ctx.pending_review_dir,
                safety_guard=self.ctx.safety_guard,
            )
        self.last_agent_report = report
        summary = report.review_verdict.get("unit_audit_summary") or {}
        auto_cnt = int(summary.get("auto_confirmed_count", 0))
        pend_cnt = int(summary.get("pending_review_count", 0))
        blocked_cnt = int(summary.get("blocked_count", 0))
        total_cnt = int(summary.get("total_units", len(report.m3_batch_summary.get("units", []))))
        if report.replayed_from_idempotency:
            msg = (
                f"♻ 处理完成（幂等重放命中历史完好批次，未重复入库）：单元 {total_cnt} 份"
            )
        elif report.status == "completed":
            msg = (
                f"✔ 处理完成：拆分文件已进入待审核暂存目录（共 {total_cnt} 份，自动预确认 {auto_cnt} 份，等待人工审核入库）"
            )
        elif report.status == "needs_human_review":
            msg = (
                f"⚠ 处理完成（存在待人工确认图纸）：共 {total_cnt} 份（预确认 {auto_cnt} / 待审 {pend_cnt}，均留在暂存目录等待审核）"
            )
        elif report.status == "partial_blocked":
            msg = (
                f"⚠ 部分通过（共 {total_cnt} 份：预确认 {auto_cnt} / 待审 {pend_cnt}，已阻断 {blocked_cnt} 份；通过图纸可正常审核入库）"
            )
        else:
            msg = (
                f"✖ 处理完成（独立审校阻断）：{friendly_error(report.error_message, max_len=160) or '请核对图纸信息'}"
            )
        self._batch_complete_notice = False
        self.refresh()
        self._set_processing_state(False, msg)
        if self.on_data_changed:
            self.on_data_changed()
        self.processing_finished.emit(report)

    def _on_worker_failed(self, err_text: str, paths: List[str]) -> None:
        self.last_agent_report = None
        try:
            tid = self.ctx.task_manager.create_task(
                "图纸导入预检失败",
                "split",
                library_id=self.ctx.active_library_id,
                user_prompt=f"输入路径: {paths}",
            )
            self.ctx.task_manager.start_task(tid, "执行前置校验或安全拦截")
            self.ctx.task_manager.add_step(
                tid,
                1,
                "LocalFirstDrawingAgent",
                skill_name="drawing-library-pipeline",
                tool_name="inspect_inputs",
                status="failed",
                evidence={"input_paths": list(paths), "error": err_text},
                output_summary=err_text,
            )
            self.ctx.task_manager.fail_task(tid, err_text)
        except Exception:
            pass
        self._set_processing_state(False, f"✖ 导入处理异常（未入库）: {friendly_error(err_text)}")
        self.refresh()
        if self.on_data_changed:
            self.on_data_changed()
        self.processing_finished.emit(None)

    def start_split_files_async(self, paths: List[str]) -> bool:
        if not paths or self.ctx.active_library_id is None:
            return False
        if self._is_processing:
            self.status_banner.setText("⏳ 当前已有图纸正在处理，请等待完成后再提交。")
            return False

        if self._worker is not None and self._worker.isRunning():
            self._worker.wait(5000)

        req = AgentTaskRequest(
            intent=f"桌面工作台导入图纸拆分、识别与独立审校 ({len(paths)} 份路径)",
            input_paths=[str(p) for p in paths],
            library_id=int(self.ctx.active_library_id),
            source_name="gui_review_import",
            mode=AgentTaskMode.LOCAL_FIRST,
            allow_network_llm=False,
        )
        self.last_agent_report = None
        self._set_processing_state(
            True,
            f"⏳ 正在处理 {len(paths)} 份图纸（后台运行，界面可正常切换与查看）...",
        )
        worker = DrawingProcessWorker(
            self.ctx.agent,
            req,
            pending_review_dir=self.ctx.pending_review_dir,
            safety_guard=self.ctx.safety_guard,
            parent=self,
        )
        worker.completed.connect(self._on_worker_completed)
        worker.failed.connect(self._on_worker_failed)
        worker.finished.connect(self._clear_worker_ref)
        self._worker = worker
        worker.start()
        return True

    def run_split_files(
        self, paths: List[str], *, wait: bool = True
    ) -> Optional[AgentExecutionReport]:
        if not self.start_split_files_async(paths):
            return None
        if not wait:
            return None
        loop = QEventLoop(self)
        self.processing_finished.connect(loop.quit)
        try:
            if self._is_processing:
                loop.exec()
        finally:
            try:
                self.processing_finished.disconnect(loop.quit)
            except (RuntimeError, TypeError):
                pass
        self.wait_for_background(timeout_ms=5000)
        return self.last_agent_report

