"""Read-only preparation of review data and bounded, versioned image caching."""
import json
from collections import OrderedDict
from threading import RLock
from time import perf_counter

from PySide6.QtGui import QImage, QImageReader
from PySide6.QtCore import QSize, Qt

from core.file_cache import file_signature
from apps.desktop.views.preview_image import verified_drawing_preview
from modules.review_metadata import enrich


class ReviewReadCache:
    def __init__(self):
        self._images = OrderedDict()
        self._bytes = 0
        self._lock = RLock()

    def image(self, path, bounds=None):
        if not path:
            return QImage(), False
        try:
            signature = file_signature(path)
            key = (signature, bounds)
            # Serialize decoding only; never serialize database work or GUI painting.
            with self._lock:
                if key in self._images:
                    self._images.move_to_end(key)
                    if file_signature(path) != signature:
                        return QImage(), False
                    return QImage(self._images[key]), True
                reader = QImageReader(str(path))
                reader.setAutoTransform(True)
                if bounds and reader.size().isValid():
                    reader.setScaledSize(reader.size().scaled(QSize(*bounds), Qt.KeepAspectRatio))
                image = reader.read()
                if image.isNull() or file_signature(path) != signature:
                    return QImage(), False
                image.setDevicePixelRatio(1.0)
                size = image.sizeInBytes()
                if size <= 64 * 1024 * 1024:
                    self._images[key] = QImage(image)
                    self._bytes += size
                    while self._bytes > 64 * 1024 * 1024 or len(self._images) > 16:
                        _, old = self._images.popitem(last=False)
                        self._bytes -= old.sizeInBytes()
                return image, False
        except OSError:
            return QImage(), False

    def prepare(self, db, library_id, drawing_id, version):
        started = perf_counter()
        item = db.get_drawing(drawing_id)
        if not item or item['library_id'] != library_id or int(item.get('version') or 1) != version:
            raise ValueError('当前图纸版本已变化，请刷新列表')
        members = db.get_drawing_group(drawing_id)
        versions = {int(row['id']): int(row['version']) for row in members}
        if versions.get(drawing_id) != version:
            raise ValueError('当前图组版本已变化，请刷新列表')
        database_ms = (perf_counter() - started) * 1000
        metadata_started = perf_counter()
        meta = json.loads(item.get('metadata_json') or '{}')
        meta = enrich(item, meta if isinstance(meta, dict) else {})
        metadata_ms = (perf_counter() - metadata_started) * 1000
        image_started = perf_counter()
        preview = verified_drawing_preview(db, drawing_id)
        image, cache_hit = self.image(preview)
        return dict(item=item, members=members, meta=meta, preview=str(preview or ''),
                    image=image, history=db.get_review_history(drawing_id),
                    timings=dict(database_ms=round(database_ms, 1),
                                 metadata_ms=round(metadata_ms, 1),
                                 image_ms=round((perf_counter()-image_started)*1000, 1),
                                 image_cache_hit=cache_hit))
