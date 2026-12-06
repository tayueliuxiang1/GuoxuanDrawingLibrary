"""静态预览读取与适应面板显示，不使用按文件路径隐式缓存的 QPixmap 加载。"""
from pathlib import Path
import json
from collections import OrderedDict
from core.file_cache import file_signature,display_sha256

_PIXMAPS=OrderedDict()
_PIXMAP_BYTES=0
_PIXMAP_LIMIT=128*1024*1024

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QImageReader, QPixmap, QTransform
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout,
)


def verified_drawing_preview(db, drawing_id, file_path=None):
    """只接受该记录绑定的预览，源文件已变化时拒绝显示旧缓存。"""
    from core.hashing import sha256_file
    row=db.get_drawing(drawing_id)
    if not row:return None
    source=Path(row.get('official_file_path') or row.get('staging_file_path') or row.get('derived_file_path') or '')
    preview=Path(row.get('section_image_path') or '')
    try:
        if file_path and source.resolve()!=Path(file_path).resolve():return None
        if not source.is_file() or not preview.is_file() or not row.get('derived_sha256'):return None
        if display_sha256(source)!=row['derived_sha256']:return None
        ev=(json.loads(row.get('metadata_json') or '{}').get('recognition_evidence') or {})
        if ev.get('preview_sha256') and display_sha256(preview)!=ev['preview_sha256']:return None
        return preview
    except (OSError,ValueError,TypeError,AttributeError):
        return None


def read_preview_pixmap(path: str | Path) -> QPixmap:
    global _PIXMAP_BYTES
    try:key=file_signature(path)
    except OSError:return QPixmap()
    if key in _PIXMAPS:
        _PIXMAPS.move_to_end(key);return QPixmap(_PIXMAPS[key][0])
    reader = QImageReader(str(path))
    reader.setAutoTransform(True)
    image = reader.read()
    if image.isNull():
        return QPixmap()
    pixmap = QPixmap.fromImage(image)
    # @2x 文件名/PNG 元数据不应改变图纸的像素坐标和 ROI 坐标。
    pixmap.setDevicePixelRatio(1.0)
    size=pixmap.width()*pixmap.height()*4
    try:unchanged=file_signature(path)==key
    except OSError:return QPixmap()
    if not unchanged:return QPixmap()
    if size<=_PIXMAP_LIMIT:
        _PIXMAPS[key]=(QPixmap(pixmap),size);_PIXMAP_BYTES+=size
        while _PIXMAP_BYTES>_PIXMAP_LIMIT or len(_PIXMAPS)>32:
            _,(_,old_size)=_PIXMAPS.popitem(last=False);_PIXMAP_BYTES-=old_size
    return pixmap


class PreviewImageLabel(QLabel):
    """保留原图，每次按可见内容区缩放；支持滚轮缩放、双击旋转、右键复位。"""
    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self._source_pixmap = QPixmap()
        self._zoom = 1.0
        self._rotation = 0
        self.setAlignment(Qt.AlignCenter)
        self.setWordWrap(True)
        self.setMinimumHeight(190)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setToolTip("滚轮缩放 · 双击旋转 90° · 右键复位")

    def sizeHint(self):
        return QSize(320, 210)

    def minimumSizeHint(self):
        return QSize(0, 190)

    def source_pixmap(self):
        return QPixmap(self._source_pixmap)

    def set_preview_pixmap(self, pixmap):
        self._source_pixmap = QPixmap(pixmap)
        self._source_pixmap.setDevicePixelRatio(1.0)
        self._zoom = 1.0
        self._rotation = 0
        self.setText("")
        self._fit_preview()

    def clear_preview(self, text):
        self._source_pixmap = QPixmap()
        self._zoom = 1.0
        self._rotation = 0
        self.clear()
        self.setText(text)

    def _fit_preview(self):
        area = self.contentsRect().size()
        if self._source_pixmap.isNull() or area.width() <= 0 or area.height() <= 0:
            return
        source = self._source_pixmap
        if self._rotation:
            source = source.transformed(QTransform().rotate(self._rotation), Qt.SmoothTransformation)
        fitted = source.scaled(area, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        if self._zoom != 1.0:
            size = fitted.size()
            target = QSize(max(1, int(size.width() * self._zoom)),
                           max(1, int(size.height() * self._zoom)))
            fitted = source.scaled(target, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        self.setPixmap(fitted)

    def wheelEvent(self, event):
        if self._source_pixmap.isNull():
            return
        steps = event.angleDelta().y() / 120.0
        self._zoom = max(0.5, min(5.0, self._zoom * (1.15 ** steps)))
        self._fit_preview()
        event.accept()

    def mouseDoubleClickEvent(self, event):
        if self._source_pixmap.isNull():
            return
        self._rotation = (self._rotation + 90) % 360
        self._fit_preview()

    def mousePressEvent(self, event):
        if event.button() == Qt.RightButton and not self._source_pixmap.isNull():
            self._zoom = 1.0
            self._rotation = 0
            self._fit_preview()
            event.accept()
            return
        super().mousePressEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_preview()


def show_section_comparison(parent, old_path: str, new_path: str, *, restore: bool = False) -> None:
    """替换/恢复确认前并排展示旧版与新版截面图，图像均已由导入链路抽取到磁盘。"""
    left_path, right_path = (new_path, old_path) if restore else (old_path, new_path)
    dialog = QDialog(parent)
    dialog.setWindowTitle("截面图对比" + ("（恢复）" if restore else "（替换）"))
    dialog.resize(980, 520)
    layout = QVBoxLayout(dialog)

    row = QHBoxLayout()
    for title, path in (("当前正式版" if not restore else "待恢复版本", left_path),
                        ("待入库新版" if not restore else "当前正式版", right_path)):
        box = QVBoxLayout()
        caption = QLabel(title, dialog)
        caption.setAlignment(Qt.AlignCenter)
        box.addWidget(caption)
        preview = PreviewImageLabel("截面图不可用", dialog)
        pixmap = QPixmap(str(path)) if path else QPixmap()
        if not pixmap.isNull():
            preview.set_preview_pixmap(pixmap)
        else:
            preview.clear_preview("截面图不可用")
        box.addWidget(preview, 1)
        row.addLayout(box, 1)
    layout.addLayout(row, 1)

    hint = QLabel("滚轮缩放 · 双击旋转 90° · 右键复位", dialog)
    hint.setAlignment(Qt.AlignCenter)
    layout.addWidget(hint)

    buttons = QDialogButtonBox(dialog)
    buttons.addButton("关闭", QDialogButtonBox.AcceptRole)
    buttons.accepted.connect(dialog.accept)
    layout.addWidget(buttons)
    dialog.exec()
