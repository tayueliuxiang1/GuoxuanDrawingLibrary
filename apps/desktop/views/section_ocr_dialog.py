"""Explicit review of section suggestions in the crop's own pixel coordinates."""

import math

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QPen, QPolygonF, QPixmap
from PySide6.QtWidgets import (QCheckBox, QComboBox, QDialog, QGraphicsScene,
                               QGraphicsView, QHBoxLayout, QLabel, QPushButton,
                               QVBoxLayout)

from modules.section_dimensions import AXES, FAILURES, build_pair, manual_candidate


def review_candidates(parent, png, candidates, existing):
    dialog = QDialog(parent)
    dialog.setWindowTitle("截面宽高候选")
    dialog.resize(760, 590)
    layout = QVBoxLayout(dialog)
    analysis = candidates if isinstance(candidates, dict) else None
    subject_combo = None
    recommendation = QLabel()
    recommendation.setWordWrap(True)
    if analysis is not None:
        candidates = analysis["candidates"]
        subjects = analysis["subjects"]
        subject_combo = QComboBox()
        if len(subjects) != 1:
            subject_combo.addItem("请选择截面主体" if subjects else "主体未核实")
        for index, subject in enumerate(subjects, 1):
            subject_combo.addItem(f"截面主体 {index}", subject)
        layout.addWidget(subject_combo)
        layout.addWidget(recommendation)
    else:
        layout.addWidget(QLabel("首选为各方向的最大有效候选。请核对是否为总尺寸，方向不明的数字需人工选择。"))
        layout.addWidget(QLabel("未找到尺寸候选，可手动填写。" if not candidates else
                                "选择候选可在截面图中定位。"))
    scene = QGraphicsScene(dialog)
    pixmap = QPixmap()
    pixmap.loadFromData(png)
    pixmap.setDevicePixelRatio(1)
    scene.addPixmap(pixmap)
    scene.setSceneRect(0, 0, pixmap.width(), pixmap.height())
    view = QGraphicsView(scene, dialog)
    layout.addWidget(view, 1)
    body = scene.addRect(QRectF(), QPen(QColor("#22775a"), 2, Qt.DashLine))
    error = QLabel()
    error.setWordWrap(True)
    fields = {}
    directions = {'width_mm': '横向', 'height_mm': '竖向', None: '方向未确定'}
    sources = {"CAD_DISPLAY":"CAD 显示", "CAD_DEFAULT_DISPLAY":"CAD 默认显示", "OCR":"OCR", "MANUAL":"手动"}

    for axis, label, color in zip(AXES, ("总宽", "总高"), ("#1668dc", "#a34d16")):
        row = QHBoxLayout()
        checkbox = QCheckBox(f"回填{label}（mm）")
        combo = QComboBox()
        combo.setEditable(True)
        combo.setInsertPolicy(QComboBox.NoInsert)
        if existing[axis].strip():
            checkbox.setText(f"覆盖{label}（当前 {existing[axis]} mm）")
        marker = scene.addPolygon(QPolygonF(), QPen(QColor(color), 2))
        marker.setZValue(1)

        def highlight(index, combo=combo, marker=marker):
            item = combo.itemData(index)
            marker.hide()
            if item:
                points = item.get("polygon")
                if not points and item.get("bbox"):
                    l,t,r,b = item["bbox"]
                    if l == r or t == b:
                        l,t,r,b = l-5,t-5,r+5,b+5
                    points = [(l,t),(r,t),(r,b),(l,b)]
                if points:
                    marker.setPolygon(QPolygonF([QPointF(*point) for point in points]))
                    marker.show()
                combo.setEditText(f"{item['value_mm' if analysis is not None else 'value']:g}")
            elif index == 0:
                combo.clearEditText()

        combo.currentIndexChanged.connect(highlight)
        combo.activated.connect(highlight)
        combo.lineEdit().textEdited.connect(lambda _text, marker=marker: marker.hide())
        row.addWidget(checkbox)
        row.addWidget(combo, 1)
        layout.addLayout(row)
        fields[axis] = checkbox, combo, highlight

    def show_subject():
        subject = subject_combo.currentData() if subject_combo is not None else None
        subject_id = subject["subject_id"] if subject else None
        if subject:
            l,t,r,b = subject["bbox"]
            body.setRect(l,t,r-l,b-t)
        body.setVisible(bool(subject))
        pair = None
        if analysis is not None:
            pair = next((pair for pair in analysis["pairs"] if pair["subject_id"] == subject_id), None)
            rejected = next((FAILURES.get(analysis.get(key)) for key in
                            ("failure_reason","native_failure_reason","ocr_failure_reason")
                             if analysis.get(key) and (key != "failure_reason" or pair is None)), None)
            if pair:
                text = (f"建议 {pair['width_mm']:g} × {pair['height_mm']:g} mm"
                        f" · {pair['confidence_level']}")
                if pair["competing_candidates"]:
                    text += f" · {len(pair['competing_candidates'])} 个竞争候选"
                recommendation.setText(text + (f" · {rejected}" if rejected else ""))
                error.clear()
            else:
                recommendation.setText(rejected or "暂无成对推荐，可单项核对或手动填写")
                error.setStyleSheet("color: #64748B;")
                error.setText("算法未自动关联成对主体，请核对上方框选无误后直接勾选回填（支持同时回填宽高）。")

        for axis, (checkbox, combo, highlight) in fields.items():
            combo.clear()
            combo.addItem("请选择或输入数值")
            if analysis is None:
                options = [item for item in candidates if item['axis'] == axis]
                for item in options + [item for item in candidates if item['axis'] is None]:
                    confidence = '较高' if item['axis'] and item['confidence'] >= .9 else '待核对'
                    combo.addItem(f"{item['value']:g}  ·  {directions[item['axis']]}  ·  {confidence}  ·  {item['text']}", item)
                selection = 1 if options else 0
            else:
                options = [item for item in candidates if item["value_mm"] is not None
                           and item["axis"] in (axis, None)
                           and (item["subject_id"] is None or item["subject_id"] == subject_id)]
                options.sort(key=lambda c: (c["qualification_status"] == "QUALIFIED", c["score"]), reverse=True)
                selection = 0
                for item in options:
                    text = f"{item['value_mm']:g} · {sources[item['source_type']]}"
                    if item["text"]:
                        text += f" · {item['text']}"
                    if item["measurement"] is not None:
                        text += f" · 测量值 {item['measurement']}（原单位）"
                    if item["rejection_reason"]:
                        text += f" · {FAILURES.get(item['rejection_reason'], item['rejection_reason'])}"
                    combo.addItem(text, item)
                    if pair and item["candidate_id"] == pair[("width" if axis == AXES[0] else "height")+"_candidate_id"]:
                        selection = combo.count()-1
                if selection == 0 and options:
                    # 截面图是用户自己框选的，框内识别出的该方向合格标注直接选中并勾选，
                    # 免去「先勾前面的框再确认」这一步。方向不明、带拒绝原因的候选仍留给人工。
                    trusted = [item for item in options
                               if item["axis"] == axis
                               and item.get("qualification_status") == "QUALIFIED"
                               and not item.get("rejection_reason")]
                    if trusted:
                        selection = options.index(trusted[0]) + 1
            checkbox.setChecked(bool(selection) and not existing[axis].strip())
            combo.setCurrentIndex(selection)
            highlight(selection)

    if subject_combo is not None:
        subject_combo.currentIndexChanged.connect(show_subject)
    show_subject()
    layout.addWidget(error)
    buttons = QHBoxLayout()
    retry = QPushButton("重新识别")
    cancel = QPushButton("取消")
    apply = QPushButton("确认并回填")
    buttons.addWidget(retry)
    buttons.addStretch()
    buttons.addWidget(cancel)
    buttons.addWidget(apply)
    layout.addLayout(buttons)
    values = {}

    def confirm():
        selected = {}
        selected_candidates = []
        subject = subject_combo.currentData() if subject_combo is not None else None
        for axis, (checkbox, combo, _) in fields.items():
            if not checkbox.isChecked():
                continue
            try:
                value = float(combo.currentText().strip())
            except ValueError:
                value = 0
            if not math.isfinite(value) or value <= 0:
                error.setStyleSheet("color: #DC2626;")
                error.setText("请选择候选或输入有效的正数。")
                return
            selected[axis] = str(value)
            if analysis is not None:
                candidate = combo.currentData()
                if not candidate or value != candidate["value_mm"]:
                    candidate = manual_candidate(analysis["region_id"],
                                                 subject["subject_id"] if subject else None, axis, value)
                selected_candidates.append(candidate)
        if not selected:
            error.setStyleSheet("color: #DC2626;")
            error.setText("请选择要回填的字段。")
            return
        if analysis is not None:
            manual_only = all(c["source_type"] == "MANUAL" for c in selected_candidates)
            if len(selected_candidates) == 2 and (subject or not manual_only):
                confirmed, failure = build_pair(*selected_candidates)
                if not failure and confirmed is not None:
                    confirmed["manual_confirmed"] = True
                    analysis["confirmed_pair"] = confirmed
            analysis["manual_selection"] = selected_candidates
        values.update(selected)
        dialog.accept()

    apply.clicked.connect(confirm)
    cancel.clicked.connect(dialog.reject)
    retry.clicked.connect(lambda: dialog.done(2))
    QTimer.singleShot(0, dialog, lambda: view.fitInView(scene.sceneRect(), Qt.KeepAspectRatio))
    result = dialog.exec()
    return values, result == 2

