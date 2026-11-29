"""Synthetic read scheduling/cache cases; never open a business database or CAD."""
from threading import Event
from time import monotonic

import pytest
from PySide6.QtCore import QThread
from PySide6.QtGui import QColor, QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from apps.desktop.views.read_jobs import LatestRead
from apps.desktop.views.review_reads import ReviewReadCache


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def drain(app, reader):
    deadline = monotonic() + 5
    while reader.busy and monotonic() < deadline:
        app.processEvents()
        QTest.qWait(5)
    assert not reader.busy


def test_latest_read_drops_old_result_and_intermediate_work(app):
    release = Event()
    started = Event()
    executed, delivered, threads = [], [], []
    reader = LatestRead()

    def first():
        started.set()
        release.wait(2)
        return 'old'

    def latest():
        executed.append('latest')
        return 'new'

    def receive(key, value, elapsed):
        delivered.append((key, value))
        threads.append(QThread.currentThread())

    reader.completed.connect(receive)
    reader.submit(1, first)
    try:
        assert started.wait(1)
        reader.submit(2, lambda: executed.append('discarded'))
        reader.submit(3, latest)
    finally:
        release.set()
        drain(app, reader)
        reader.close()
    assert executed == ['latest']
    assert delivered == [(3, 'new')]
    assert threads == [app.thread()]


def test_close_discards_pending_and_active_results(app):
    release = Event()
    reader = LatestRead()
    results = []
    reader.completed.connect(lambda *args: results.append(args))
    reader.submit('active', lambda: release.wait(2))
    reader.submit('pending', lambda: 'must not run')
    reader.close()
    release.set()
    drain(app, reader)
    assert results == []


def test_image_cache_tracks_file_revision_and_missing_file(tmp_path):
    path = tmp_path / 'preview.png'
    cache = ReviewReadCache()
    image = QImage(20, 10, QImage.Format_RGB32)
    image.fill(QColor('red'))
    assert image.save(str(path))
    first, hit = cache.image(path)
    assert not hit and first.pixelColor(0, 0) == QColor('red')
    assert cache.image(path)[1]
    replacement = QImage(30, 10, QImage.Format_RGB32)
    replacement.fill(QColor('blue'))
    assert replacement.save(str(path))
    second, hit = cache.image(path)
    assert not hit and second.width() == 30
    assert second.pixelColor(0, 0) == QColor('blue')
    path.unlink()
    assert cache.image(path)[0].isNull()
