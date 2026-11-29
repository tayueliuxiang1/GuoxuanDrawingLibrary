# -*- coding: utf-8 -*-
"""性能提速回归：单会话批量 PLOT 与 OCR 进程级缓存（零精度损失）。"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
from PIL import Image

from modules.autocad_bridge import AcCoreConsoleRunner
from modules.ocr_engine import OcrLine, clear_ocr_cache
from core.config import AutoCADConfig


def _runner(tmp_path: Path) -> AcCoreConsoleRunner:
    cfg = AutoCADConfig(
        accoreconsole_path=str(tmp_path / "accoreconsole.exe"),
        timeout_seconds=120,
        isolate_profile=True,
    )
    return AcCoreConsoleRunner(cfg)


def test_batch_preview_uses_single_run_script_and_five_plot_calls(tmp_path: Path) -> None:
    """5 个图框仅在一次 AcCoreConsole 会话内渲染，LISP 含 5 次 _.-PLOT。"""
    runner = _runner(tmp_path)
    src = tmp_path / "source.dwg"
    src.write_bytes(b"stub")
    jobs = []
    for i in range(5):
        dwg = tmp_path / f"u_{i}.dwg"
        dwg.write_bytes(b"stub")
        jobs.append({
            "out_dwg": dwg,
            "thumb_png": tmp_path / f"u_{i}.png",
            "layout_name": "Model",
            "clip_bbox": (0.0, 0.0, 100.0 + i, 50.0),
            "title_roi": [10.0, 10.0, 30.0, 20.0],
        })

    seen = {}

    def fake_run_script(self, lines, **kwargs):
        seen["lines"] = list(lines)
        seen["calls"] = seen.get("calls", 0) + 1
        seen.setdefault("inputs", []).append(kwargs.get("input_dwg"))
        return MagicMock(timed_out=False, returncode=0, stdout_preview="")

    with patch.object(AcCoreConsoleRunner, "is_available", return_value=True), \
         patch.object(AcCoreConsoleRunner, "_get_a3_paper_names",
                      return_value=("ISO full bleed A3 (420.00 x 297.00 毫米)",
                                    "ISO full bleed A3 (297.00 x 420.00 毫米)")), \
         patch.object(AcCoreConsoleRunner, "run_script", new=fake_run_script), \
         patch.object(AcCoreConsoleRunner, "_rasterize_batch_pdf",
                      side_effect=lambda **kw: {"preview_size": [2000, 1414]}):
        # 用真实实例调用，但 run_script 已被替换为捕获函数
        results = runner.render_dwg_previews_batch(src, jobs)

    assert seen["calls"] == 1, "5 个图框应只调用一次 run_script"
    script = "\n".join(seen["lines"])
    assert script.count("_.-PLOT") == 5, script
    assert len(results) == 5
    assert all(v and v["preview_size"] == [2000, 1414] for v in results.values())


def test_ocr_cache_runs_inference_once_for_identical_image() -> None:
    """同一图像连续识别两次，底层 RapidOCR 推理只执行一次且结果一致。"""
    clear_ocr_cache()

    from modules.ocr_engine import LocalOcrEngine

    arr = np.full((120, 240, 3), 255, dtype=np.uint8)
    cv2_put = Image.fromarray(arr)
    # 写入文字让结果非空，确保走完整解析路径
    from PIL import ImageDraw
    draw = ImageDraw.Draw(cv2_put)
    draw.text((10, 10), "DT2229", fill=(0, 0, 0))
    img = cv2_put

    fake_engine = MagicMock()
    fake_engine.return_value = (
        [[[[0, 0], [60, 0], [60, 20], [0, 20]], "DT2229", 0.99]],
        0.01,
    )

    with patch.object(LocalOcrEngine, "_get_engine", return_value=fake_engine):
        engine = LocalOcrEngine()
        first = engine.recognize_image(img, upscale_if_small=True, rotation=0, use_angle_cls=False)
        second = engine.recognize_image(img, upscale_if_small=True, rotation=0, use_angle_cls=False)

    assert fake_engine.call_count == 1, "底层推理应只执行一次"
    assert first == second
    assert isinstance(first[0], OcrLine)
    clear_ocr_cache()


def test_ocr_cache_does_not_reuse_results_from_replaced_engine(monkeypatch):
    from modules.ocr_engine import LocalOcrEngine

    image = Image.new("RGB", (120, 80), "white")
    local = LocalOcrEngine()

    def backend(text):
        return MagicMock(return_value=([[[[0, 0], [60, 0], [60, 20], [0, 20]], text, 0.99]], 0.01))

    first, second = backend("20"), backend("30")
    monkeypatch.setattr(local, "_get_engine", lambda: first)
    assert local.recognize_image(image)[0].text == "20"
    monkeypatch.setattr(local, "_get_engine", lambda: second)
    assert local.recognize_image(image)[0].text == "30"
    assert local.recognize_image(image)[0].text == "30"
    assert first.call_count == second.call_count == 1
    clear_ocr_cache()


def test_inflight_ocr_does_not_repopulate_cleared_cache(monkeypatch):
    from modules.ocr_engine import LocalOcrEngine

    image = Image.new("RGB", (120, 80), "white")
    local = LocalOcrEngine()
    calls = []

    def infer(arr, *, use_cls):
        calls.append(1)
        if len(calls) == 1:
            clear_ocr_cache()
        return [], 0.01

    monkeypatch.setattr(local, "_get_engine", lambda: infer)
    assert local.recognize_image(image) == []
    assert local.recognize_image(image) == []
    assert local.recognize_image(image) == []
    assert len(calls) == 2
    clear_ocr_cache()
