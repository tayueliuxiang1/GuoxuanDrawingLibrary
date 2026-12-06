# -*- coding: utf-8 -*-
"""性能提速第二阶段回归：大图跳过哈希、S2 证据复用、多页 PDF 安全并发。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256 as real_sha256
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pymupdf
from PIL import Image

from core.agent.reviewer import IndependentDrawingReviewer
from modules.drawing_identity import detect_void_markers
import pdfplumber
from modules import pdf_splitter as pdf_splitter_module
from modules.ocr_engine import LocalOcrEngine, clear_ocr_cache
from modules.pdf_splitter import PdfSplitter
from modules.split_models import SplitDrawingUnit


def _fake_ocr_engine() -> MagicMock:
    engine = MagicMock()
    engine.return_value = (
        [[[[0, 0], [20, 0], [20, 10], [0, 10]], "TEST", 0.95]],
        0.01,
    )
    return engine


def _make_pdf(path: Path, pages: int = 1) -> Path:
    doc = pymupdf.open()
    for _ in range(pages):
        page = doc.new_page(width=200, height=200)
        page.insert_text((20, 30), "TEST PAGE", fontsize=10)
    doc.save(str(path))
    doc.close()
    return path


def test_vector_page_does_not_open_pdfplumber(tmp_path: Path, monkeypatch) -> None:
    """PyMuPDF 已能取到文本时，不再为每一页重复打开整本 pdfplumber 文档。"""
    pdf = _make_pdf(tmp_path / "vector.pdf", pages=1)
    opens = []
    real_open = pdfplumber.open

    def counting_open(*args, **kwargs):
        opens.append(args)
        return real_open(*args, **kwargs)

    monkeypatch.setattr(pdf_splitter_module.pdfplumber, "open", counting_open)
    splitter = PdfSplitter(ocr_engine=MagicMock())
    plans, filtered = splitter._plan_one_page(
        src=pdf, page_idx=0, fn_cand=None, page_count=1, prefer_rot_hint=None
    )
    assert plans and not filtered
    assert not opens


def test_pdf_split_reports_page_and_export_progress(tmp_path: Path) -> None:
    pdf = _make_pdf(tmp_path / "progress.pdf", pages=2)
    events = []
    splitter = PdfSplitter(ocr_engine=MagicMock())
    units, _ = splitter.split_file(
        pdf, tmp_path / "out", progress_cb=lambda pct, text: events.append((int(pct), text))
    )
    assert units
    assert any("第 1/2 页" in text for _, text in events)
    assert any("正在导出" in text for _, text in events)


def test_large_image_skips_hash_and_cache_while_small_image_hits() -> None:
    """小图命中 LRU，大图跳过 SHA-256 哈希且不写缓存。"""
    clear_ocr_cache()
    fake_engine = _fake_ocr_engine()
    hash_calls = {"count": 0}

    def counting_sha256(*args, **kwargs):
        hash_calls["count"] += 1
        return real_sha256(*args, **kwargs)

    small = np.full((100, 200, 3), 255, dtype=np.uint8)
    large = np.full((1400, 1000, 3), 255, dtype=np.uint8)  # 140 万像素 > 阈值 120 万

    with patch.object(LocalOcrEngine, "_get_engine", return_value=fake_engine), \
         patch("modules.ocr_engine.sha256", side_effect=counting_sha256):
        engine = LocalOcrEngine()
        small_first = engine.recognize_image(
            small, upscale_if_small=False, rotation=0, use_angle_cls=False
        )
        small_second = engine.recognize_image(
            small, upscale_if_small=False, rotation=0, use_angle_cls=False
        )
        hashes_after_small = hash_calls["count"]
        engine.recognize_image(large, upscale_if_small=False, rotation=0, use_angle_cls=False)
        hashes_after_large_first = hash_calls["count"]
        engine.recognize_image(large, upscale_if_small=False, rotation=0, use_angle_cls=False)
        hashes_after_large_second = hash_calls["count"]

    assert small_first == small_second, "小图缓存命中应返回一致结果"
    assert fake_engine.call_count == 3, "小图 1 次推理 + 大图 2 次推理"
    assert hashes_after_small >= 1, "小图应计算内容哈希以构造缓存键"
    assert hashes_after_large_first == hashes_after_small, "大图不应计算内容哈希"
    assert hashes_after_large_second == hashes_after_small, "大图重复识别仍不应计算哈希"
    clear_ocr_cache()


def _unit_with_s1_evidence(tmp_path: Path) -> SplitDrawingUnit:
    pdf = _make_pdf(tmp_path / "s1.pdf")
    return SplitDrawingUnit(
        unit_id="u_s1",
        original_filename="s1.pdf",
        source_file=str(pdf),
        source_sha256="sha256-stub",
        split_location="PDF:P1",
        file_format="pdf",
        recognition_method="ocr",
        recognition_evidence={
            "s1_ocr_items": [
                {
                    "text": "DK2406-01",
                    "in_title_block": True,
                    "ocr_conf": 0.98,
                    "ocr_grid_verified": True,
                },
                {
                    "text": "作废",
                    "in_title_block": True,
                    "ocr_conf": 0.99,
                },
            ],
            "image_quality": {"is_low_quality": False},
            "ocr_regions": [{"corner": "default_roi"}],
        },
    )


def _reviewer_with_fake_ocr() -> tuple[IndependentDrawingReviewer, MagicMock]:
    reviewer = IndependentDrawingReviewer.__new__(IndependentDrawingReviewer)
    fake_ocr = MagicMock()
    reviewer.ocr_engine = fake_ocr
    return reviewer, fake_ocr


def test_s2_reuses_trusted_s1_evidence_and_keeps_void_rule(tmp_path: Path) -> None:
    """S2 复用可信 S1 OCR 文本，不再重复推理，但作废规则仍独立生效。"""
    u = _unit_with_s1_evidence(tmp_path)
    reviewer, fake_ocr = _reviewer_with_fake_ocr()
    good_quality = {
        "is_low_quality": False,
        "laplacian_var": 120.0,
        "contrast_std": 45.0,
    }

    with patch("core.agent.reviewer.compute_image_quality", return_value=good_quality), \
         patch(
             "core.agent.reviewer.render_pdf_page_image",
             return_value=Image.new("RGB", (200, 200), "white"),
         ), \
         patch("core.agent.reviewer.detect_pdf_title_block_candidates", return_value=[]):
        obs = reviewer._observe_unit_independently(u=u, ind_dxf_path=None)

    assert obs.ocr_recheck.get("reused_s1_evidence") is True
    assert fake_ocr.recognize_crop_multiorientation.call_count == 0
    texts = [str(item.get("text", "")) for item in obs.observed_texts]
    assert "DK2406-01" in texts
    assert "作废" in texts
    assert detect_void_markers(texts), "复用证据中的作废规则必须仍被独立检出"
    assert obs.void_detected is True


def test_s2_low_quality_blocks_reuse_without_weakening_gate(tmp_path: Path) -> None:
    """S2 独立质量门禁判低质时不复用 S1 证据，且不降级为可确认。"""
    u = _unit_with_s1_evidence(tmp_path)
    reviewer, fake_ocr = _reviewer_with_fake_ocr()
    bad_quality = {
        "is_low_quality": True,
        "laplacian_var": 5.0,
        "contrast_std": 3.0,
        "quality_reasons": ["severe_blur"],
    }

    with patch("core.agent.reviewer.compute_image_quality", return_value=bad_quality), \
         patch(
             "core.agent.reviewer.render_pdf_page_image",
             return_value=Image.new("RGB", (200, 200), "white"),
         ), \
         patch("core.agent.reviewer.detect_pdf_title_block_candidates", return_value=[]):
        obs = reviewer._observe_unit_independently(u=u, ind_dxf_path=None)

    assert obs.ocr_recheck["checked"] is True
    assert obs.ocr_recheck["is_low_quality"] is True
    assert not obs.ocr_recheck.get("reused_s1_evidence")
    assert fake_ocr.recognize_crop_multiorientation.call_count == 0


def test_split_file_merges_page_plans_in_ascending_order(
    tmp_path: Path, monkeypatch
) -> None:
    """并发规划后严格按页码升序合并，且确实使用了多个线程。"""
    pdf = _make_pdf(tmp_path / "multi.pdf", pages=4)
    splitter = PdfSplitter(ocr_engine=MagicMock())
    thread_ids: list[int] = []
    captured: dict[str, list[dict]] = {}

    def fake_plan_one_page(*, src, page_idx, fn_cand, page_count, prefer_rot_hint):
        thread_ids.append(threading.get_ident())
        return ([{"page_idx": page_idx, "page_no": page_idx + 1, "ocr_meta": {}}], [])

    def fake_group(plans):
        captured["plans"] = list(plans)
        return []

    monkeypatch.setattr(splitter, "_plan_one_page", fake_plan_one_page)
    monkeypatch.setattr(splitter, "_group_multipage_plans", fake_group)
    splitter.split_file(pdf, tmp_path / "staging")

    assert [p["page_idx"] for p in captured["plans"]] == [0, 1, 2, 3]
    assert len(set(thread_ids)) > 1, "多页规划应实际使用线程池并发"


def test_plan_one_page_opens_pymupdf_inside_each_worker_thread(
    tmp_path: Path, monkeypatch
) -> None:
    """每个 worker 线程独立打开/关闭 PyMuPDF 文档，不跨线程共享句柄。"""
    pdf = _make_pdf(tmp_path / "threads.pdf", pages=3)
    splitter = PdfSplitter(ocr_engine=MagicMock())
    real_open = pymupdf.open
    opened_by_thread: list[int] = []

    def tracking_open(*args, **kwargs):
        opened_by_thread.append(threading.get_ident())
        return real_open(*args, **kwargs)

    monkeypatch.setattr("modules.pdf_splitter.pymupdf.open", tracking_open)

    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [
            pool.submit(
                splitter._plan_one_page,
                src=pdf,
                page_idx=i,
                fn_cand=None,
                page_count=3,
                prefer_rot_hint=None,
            )
            for i in range(3)
        ]
        results = [future.result() for future in futures]

    # 线程池可能复用线程；关键是每次规划都独立 open，而不是跨任务共享句柄。
    assert len(opened_by_thread) == 3, "3 页必须各自独立打开 PDF"
    for page_idx, (plans, filtered) in enumerate(results):
        assert all(p["page_idx"] == page_idx for p in plans)
        assert filtered == []
