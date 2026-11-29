r"""打包完整性回归：OCR 引擎的配置与模型文件必须随包。

背景（v0.1.4 真实事故）：
    `rapidocr_onnxruntime` 用 `Path(__file__).resolve().parent` 定位 `config.yaml`，
    冻结后解析为 `<sys._MEIPASS>/rapidocr_onnxruntime/`。spec 只收了纯 Python 模块
    （进 PYZ，import 能过），没收集数据文件，于是 `RapidOCR()` 构造时
    FileNotFoundError → S2 独立审校把所有 PDF 判为阻断（实测 16/16 PDF 阻断、
    16/16 DWG 通过，分界 100% 按格式切）。

这组测试的目的：任何人以后再动 spec，只要把 OCR 数据收集删了就会立刻失败。
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SPEC_PATH = REPO_ROOT / "tools" / "packaging" / "GuoxuanDrawingLibrary.spec"


def test_spec_collects_rapidocr_data_files() -> None:
    """spec 必须显式收集 rapidocr_onnxruntime 的数据文件。"""
    text = SPEC_PATH.read_text(encoding="utf-8")
    assert 'collect_data_files("rapidocr_onnxruntime")' in text, (
        "spec 丢失了对 rapidocr_onnxruntime 的数据收集——这会让所有 PDF 在 S2 独立审校被阻断"
    )


def test_spec_collects_onnxruntime_binaries() -> None:
    """onnxruntime 的原生 DLL 必须显式收集，避免 hook 变更后静默退化。"""
    text = SPEC_PATH.read_text(encoding="utf-8")
    assert 'collect_dynamic_libs("onnxruntime")' in text
    # binaries 必须真的传给 Analysis，否则收集了也不进包
    assert "binaries=binaries" in text


def test_spec_keeps_pypdfium2_data() -> None:
    """pypdfium2 的 pdfium.dll 是 PDF 渲染前提，改 spec 时容易连带删掉。"""
    text = SPEC_PATH.read_text(encoding="utf-8")
    assert 'collect_data_files("pypdfium2")' in text


def test_rapidocr_package_ships_config_and_models() -> None:
    """依赖包本身必须带 config.yaml 与 3 个 onnx 模型，否则收集也无从谈起。"""
    pytest.importorskip("rapidocr_onnxruntime")
    pkg = Path(__import__("rapidocr_onnxruntime").__file__).resolve().parent

    assert (pkg / "config.yaml").is_file(), "rapidocr_onnxruntime 缺少 config.yaml"

    models = sorted((pkg / "models").glob("*.onnx"))
    assert len(models) == 3, f"期望 3 个 onnx 模型（det/rec/cls），实际 {[m.name for m in models]}"
    # det/rec/cls 三类缺一不可
    names = " ".join(m.name.lower() for m in models)
    assert "det" in names and "rec" in names and "cls" in names


def test_collect_data_files_returns_expected_layout() -> None:
    """collect_data_files 的落点目录必须与 rapidocr 运行时拼出的路径一致。"""
    pytest.importorskip("rapidocr_onnxruntime")
    from PyInstaller.utils.hooks import collect_data_files

    assets = collect_data_files("rapidocr_onnxruntime")
    dests = {}
    for src, dst in assets:
        dests[Path(src).name] = dst.replace("\\", "/")

    # config.yaml 必须落在包根目录：<MEIPASS>/rapidocr_onnxruntime/config.yaml
    assert dests.get("config.yaml") == "rapidocr_onnxruntime"
    # 模型必须落在 models 子目录：<MEIPASS>/rapidocr_onnxruntime/models/*.onnx
    for name, dst in dests.items():
        if name.endswith(".onnx"):
            assert dst == "rapidocr_onnxruntime/models", f"{name} 落点错误：{dst}"
