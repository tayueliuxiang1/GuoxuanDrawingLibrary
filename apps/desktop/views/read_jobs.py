"""Bounded background reads; only the newest request may update the GUI."""
from time import perf_counter

from PySide6.QtCore import QObject, QThread, Signal, Slot

from apps.desktop.error_display import friendly_exception


class _ReadWorker(QThread):
    def __init__(self, operation, parent):
        super().__init__(parent)
        self.operation = operation
        self.result = None
        self.error = None

    def run(self):
        started = perf_counter()
        try:
            self.result = self.operation()
        except Exception as exc:
            self.error = friendly_exception(exc)
        self.elapsed_ms = round((perf_counter() - started) * 1000, 1)


class LatestRead(QObject):
    """One running read plus one replaceable pending read, never a thread per click.

    Callbacks and result delivery run on the owning GUI thread. Operations must
    capture plain values and must not read widgets or create QPixmaps.
    """
    completed = Signal(object, object, float)
    failed = Signal(object, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._generation = 0
        self._pending = None
        self._worker = None
        self._active = None
        self._closed = False

    @property
    def busy(self):
        return self._worker is not None

    def invalidate(self):
        self._generation += 1
        self._pending = None

    def submit(self, key, operation):
        if self._closed:
            return
        self.invalidate()
        self._pending = (self._generation, key, operation)
        self._start_pending()

    def _start_pending(self):
        if self._worker is not None or self._pending is None or self._closed:
            return
        generation, key, operation = self._pending
        self._pending = None
        self._active = (generation, key)
        self._worker = _ReadWorker(operation, self)
        self._worker.finished.connect(self._finished)
        self._worker.start()

    @Slot()
    def _finished(self):
        worker = self._worker
        generation, key = self._active
        self._worker = None
        self._active = None
        worker.deleteLater()
        if not self._closed and generation == self._generation:
            if worker.error is None:
                self.completed.emit(key, worker.result, worker.elapsed_ms)
            else:
                self.failed.emit(key, worker.error)
        self._start_pending()

    def close(self):
        self._closed = True
        self.invalidate()
