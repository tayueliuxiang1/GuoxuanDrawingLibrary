"""Overlay semantics with a synthetic PNG only; no CAD or ledger access."""
from PySide6.QtWidgets import QApplication, QGraphicsSimpleTextItem
from PySide6.QtGui import QImage, QColor, QPainter

from apps.desktop.views.review_page import DrawingCanvasView


def test_guessed_title_region_and_dimension_subject_are_distinguishable(tmp_path):
    app=QApplication.instance() or QApplication([])
    image=QImage(600,400,QImage.Format_RGB32)
    image.fill(QColor('white'))
    painter=QPainter(image)
    painter.drawRect(200,100,140,145)
    painter.end()
    path=tmp_path/'synthetic.png'
    assert image.save(str(path))
    canvas=DrawingCanvasView()
    assert canvas.load_preview(str(path),frame_norm_bbox=[0,0,1,1],
        title_norm_bbox=[.48,.72,1,1],prepared_image=image,title_is_hint=True)
    canvas.set_dimension_annotations(dict(subject_verified=True,subject_bbox=[100,80,135,116.2],
        selected_annotations={'width_mm':dict(value_mm=35,p1=[100,116.2],p2=[135,116.2]),
                              'height_mm':dict(value_mm=36.2,p1=[135,80],p2=[135,116.2])}),
        dict(frame_bbox=dict(x1=0,y1=0,x2=297,y2=210),frame_norm_bbox=[0,0,1,1]))
    labels=[item.text() for item in canvas.scene().items() if isinstance(item,QGraphicsSimpleTextItem)]
    assert any('候选标题区（非硬排除）' in value for value in labels)
    assert '尺寸归属主体' in labels
    assert '总宽取值：35 mm' in labels and '总高取值：36.2 mm' in labels
    canvas.set_overlays_visible(False)
    assert all(not item.isVisible() for item in canvas._overlay_items)
    canvas.close()
