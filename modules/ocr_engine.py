"""离线工程图纸 OCR 识别与扫描件预处理封装模块（Milestone 3 沙箱版本）。

Milestone 3 增强要点：
1. 红色印章/会签章过滤 (`suppress_red_stamps`)：温和提亮红章墨迹至纸张背景亮度，同时保护黑字笔划。
2. 图像清晰度与扫描质量评估 (`compute_image_quality`)：检测模糊（Laplacian 方差）、低对比度与红章遮挡，阻断低质误确认。
3. 对比度自适应增强 (`enhance_for_ocr`)：LAB 空间局部直方图均衡（CLAHE），提升弱对比标题栏可读性。
4. 仅针对裁剪标题栏区域执行快速多方向 `(0, 90, 180, 270)` 旋转评估 (`recognize_crop_multiorientation`)，
   并支持高可信早停策略与精准逆向边界框回映射，大幅降低耗时的同时兼容竖排与倒置扫描图纸。
"""

from __future__ import annotations

from collections import OrderedDict
from copy import deepcopy
from dataclasses import dataclass
from functools import lru_cache
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import re
import threading
from typing import Any, Dict, Iterable, List, Optional, Tuple

import cv2
import numpy as np
from PIL import Image


# 进程级共享 OCR 引擎与有界结果缓存：消除重复 ONNX 初始化与同一图像重复推理。
_OCR_ENGINE_LOCK = threading.Lock()
_OCR_CACHE_LOCK = threading.RLock()
_OCR_CACHE_MAX_ENTRIES = 256
_OCR_PREPROCESS_VERSION = 1
# 仅对不超过该像素数的小图/标题栏 ROI 做内容哈希与 LRU 缓存；
# 全页大图（如 2806×1984）实测缓存命中率为 0，跳过哈希可消除固定开销。
_OCR_CACHE_MAX_PIXELS = 1_200_000
_OCR_RESULT_CACHE: "OrderedDict[Tuple[Any, ...], List[OcrLine]]" = OrderedDict()
_SHARED_LOCAL_OCR: Optional["LocalOcrEngine"] = None
_SHARED_LOCAL_OCR_CLASS: Any = None
_OCR_CACHE_GENERATION = 0


@lru_cache(maxsize=1)
def _ocr_runtime_version() -> str | None:
    try:
        return version("rapidocr-onnxruntime")
    except PackageNotFoundError:
        return None


def clear_ocr_cache() -> None:
    """清空进程级 OCR 结果缓存（供测试隔离与长周期任务释放内存）。"""
    global _OCR_CACHE_GENERATION
    with _OCR_CACHE_LOCK:
        _OCR_RESULT_CACHE.clear()
        _OCR_CACHE_GENERATION += 1


def get_shared_ocr_engine() -> "LocalOcrEngine":
    """返回进程级共享 LocalOcrEngine；被 patch 的类会自动失效并重新获取。"""
    global _SHARED_LOCAL_OCR, _SHARED_LOCAL_OCR_CLASS
    with _OCR_ENGINE_LOCK:
        if _SHARED_LOCAL_OCR is None or _SHARED_LOCAL_OCR_CLASS is not LocalOcrEngine:
            _SHARED_LOCAL_OCR = LocalOcrEngine()
            _SHARED_LOCAL_OCR_CLASS = LocalOcrEngine
            clear_ocr_cache()
        return _SHARED_LOCAL_OCR


TITLE_ORIENTATION_KEYWORDS = (
    "图号",
    "图纸编号",
    "名称",
    "图名",
    "型材",
    "材料",
    "材质",
    "物料编码",
    "阶段标记",
    "阶段",
    "版次",
    "日期",
    "比例",
    "重量",
    "国轩",
    "会签",
    "DWG",
    "DRAWING",
    "TITLE",
    "MATERIAL",
    "SCALE",
)
_STRUCTURED_CODE_HINT_RE = re.compile(
    r"(?<![A-Z0-9/\-])([A-Z]{1,6}(?:[-_][A-Z0-9]{1,8}){1,4}|[A-Z]{1,4}\d{2,6}(?:[-_.][A-Z0-9]{1,6})*)(?![A-Z0-9])"
)
_ALLOY_EXCLUDE_RE = re.compile(r"^(?:AL)?[1-9]\d{3}-(?:T\d+|H\d+|O|F)$")


@dataclass
class OcrLine:
    text: str
    confidence: float
    bbox: List[float]  # [x1, y1, x2, y2] in input image coordinates
    rotation: int = 0
    polygon: Optional[List[List[float]]] = None


def _to_rgb_array(image_input: str | Path | Image.Image | np.ndarray) -> np.ndarray:
    if isinstance(image_input, (str, Path)):
        return np.array(Image.open(image_input).convert("RGB"))
    if isinstance(image_input, Image.Image):
        return np.array(image_input.convert("RGB"))
    arr = np.asarray(image_input)
    if arr.ndim == 2:
        return cv2.cvtColor(arr, cv2.COLOR_GRAY2RGB)
    if arr.shape[2] == 4:
        return arr[:, :, :3].copy()
    return arr.copy()


def suppress_red_stamps(image_input: str | Path | Image.Image | np.ndarray) -> Tuple[np.ndarray, Dict[str, Any]]:
    """抑制亮红印章/手写红批注墨水，保留黑色打印文字（含印章下压黑字）。"""
    rgb = _to_rgb_array(image_input)
    h, w = rgb.shape[:2]
    total_px = max(1, h * w)

    r = rgb[:, :, 0].astype(np.int16)
    g = rgb[:, :, 1].astype(np.int16)
    b = rgb[:, :, 2].astype(np.int16)
    luma = (r + g + b) // 3
    red_excess = r - ((g + b) // 2)

    red_mask = (red_excess > 26) & (r > 105)
    pure_stamp = red_mask & (luma > 78)
    red_px = int(np.count_nonzero(red_mask))
    red_ratio = red_px / total_px

    if red_px == 0:
        return rgb, {
            "red_pixel_count": 0,
            "red_area_ratio": 0.0,
            "stamp_detected": False,
        }

    out = rgb.copy()
    non_red = rgb[~red_mask]
    if non_red.size > 0:
        bg_color = np.clip(np.percentile(non_red, 75, axis=0), 225, 255).astype(np.uint8)
    else:
        bg_color = np.array([250, 250, 250], dtype=np.uint8)

    out[pure_stamp] = bg_color
    # 印章与深色黑字交叠区域去饱和转为中性灰黑，避免红通道偏色干扰二值化
    overlap_dark = red_mask & (~pure_stamp)
    if np.any(overlap_dark):
        dark_gray = np.clip((g[overlap_dark] + b[overlap_dark]) // 2, 0, 120).astype(np.uint8)
        out[overlap_dark, 0] = dark_gray
        out[overlap_dark, 1] = dark_gray
        out[overlap_dark, 2] = dark_gray

    return out, {
        "red_pixel_count": red_px,
        "red_area_ratio": round(red_ratio, 5),
        "stamp_detected": red_ratio >= 0.0018,
    }


def enhance_for_ocr(image_input: str | Path | Image.Image | np.ndarray, *, clip_limit: float = 1.8) -> np.ndarray:
    """使用 LAB 空间 CLAHE 局部增强扫描件文字与背景对比度。"""
    rgb = _to_rgb_array(image_input)
    lab = cv2.cvtColor(rgb, cv2.COLOR_RGB2LAB)
    l_ch, a_ch, b_ch = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=clip_limit, tileGridSize=(8, 8))
    l_eq = clahe.apply(l_ch)
    merged = cv2.merge([l_eq, a_ch, b_ch])
    return cv2.cvtColor(merged, cv2.COLOR_LAB2RGB)


def compute_image_quality(
    image_input: str | Path | Image.Image | np.ndarray,
    *,
    red_area_ratio: Optional[float] = None,
) -> Dict[str, Any]:
    """评估裁剪区域或页面图像的清晰度、对比度与低质量阻断标志。"""
    rgb = _to_rgb_array(image_input)
    if red_area_ratio is None:
        _, stamp_info = suppress_red_stamps(rgb)
        red_area_ratio = float(stamp_info["red_area_ratio"])

    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
    lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
    contrast_std = float(np.std(gray))
    dyn_range = float(np.percentile(gray, 95) - np.percentile(gray, 5))
    h, w = gray.shape

    reasons: List[str] = []
    if lap_var < 65.0:
        reasons.append("severe_blur")
    if contrast_std < 18.0 or dyn_range < 45.0:
        reasons.append("low_contrast")
    if min(w, h) < 70:
        reasons.append("tiny_resolution")

    is_low_quality = len(reasons) > 0
    return {
        "width": int(w),
        "height": int(h),
        "laplacian_var": round(lap_var, 2),
        "contrast_std": round(contrast_std, 2),
        "dynamic_range": round(dyn_range, 2),
        "red_area_ratio": round(float(red_area_ratio), 5),
        "stamp_detected": float(red_area_ratio) >= 0.0018,
        "is_low_quality": is_low_quality,
        "quality_reasons": reasons,
    }


def map_polygon_from_rot90(polygon, rotation, width, height):
    """Return OCR quadrilateral points in the unrotated image."""
    if not polygon:
        return None
    degree = rotation % 360
    if degree == 90:
        return [[width-y, x] for x, y in polygon]
    if degree == 180:
        return [[width-x, height-y] for x, y in polygon]
    if degree == 270:
        return [[y, height-x] for x, y in polygon]
    return [list(point) for point in polygon]


def map_bbox_from_rot90(
    bbox: List[float],
    rot_ccw_deg: int,
    orig_w: float,
    orig_h: float,
) -> List[float]:
    """将经过 `np.rot90(img, k=rot_ccw_deg//90)` 旋转图中的边界框精确反映射回原裁剪图像素坐标。"""
    deg = rot_ccw_deg % 360
    x1, y1, x2, y2 = float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])
    if deg == 0:
        return [x1, y1, x2, y2]
    if deg == 90:
        # 逆向公式 (k=1 CCW): x = W - y', y = x'
        nx1 = max(0.0, orig_w - y2)
        nx2 = min(orig_w, orig_w - y1)
        ny1 = max(0.0, x1)
        ny2 = min(orig_h, x2)
        return [min(nx1, nx2), min(ny1, ny2), max(nx1, nx2), max(ny1, ny2)]
    if deg == 180:
        nx1 = max(0.0, orig_w - x2)
        nx2 = min(orig_w, orig_w - x1)
        ny1 = max(0.0, orig_h - y2)
        ny2 = min(orig_h, orig_h - y1)
        return [min(nx1, nx2), min(ny1, ny2), max(nx1, nx2), max(ny1, ny2)]
    # deg == 270 (k=3 CCW = 90 CW): 逆向公式 x = y', y = H - x'
    nx1 = max(0.0, y1)
    nx2 = min(orig_w, y2)
    ny1 = max(0.0, orig_h - x2)
    ny2 = min(orig_h, orig_h - x1)
    return [min(nx1, nx2), min(ny1, ny2), max(nx1, nx2), max(ny1, ny2)]


def _score_orientation_pass(
    lines: List[OcrLine],
    *,
    rot_deg: int,
    prefer_rotation: int,
) -> Dict[str, Any]:
    if not lines:
        return {
            "score": -100.0,
            "code_hits": 0,
            "kw_hits": 0,
            "avg_conf": 0.0,
            "horiz_ratio": 0.0,
        }

    code_hits = 0
    kw_hits = 0
    horiz_cnt = 0
    multi_cnt = 0
    confs: List[float] = []
    seen_codes: set[str] = set()

    for ln in lines:
        txt = ln.text.strip()
        up = txt.upper()
        confs.append(float(ln.confidence))
        if any(kw in txt or kw in up for kw in TITLE_ORIENTATION_KEYWORDS):
            kw_hits += 1
        for m in _STRUCTURED_CODE_HINT_RE.finditer(up):
            tok = m.group(1)
            if _ALLOY_EXCLUDE_RE.match(tok):
                continue
            if ("-" in tok or "_" in tok) and any(c.isdigit() for c in tok) and len(tok) >= 4:
                if tok not in seen_codes:
                    seen_codes.add(tok)
                    code_hits += 1
        bx = ln.bbox
        bw = max(1.0, float(bx[2] - bx[0]))
        bh = max(1.0, float(bx[3] - bx[1]))
        if len(txt) >= 2:
            multi_cnt += 1
            if bw >= bh * 0.92:
                horiz_cnt += 1

    avg_conf = sum(confs) / max(1, len(confs))
    horiz_ratio = horiz_cnt / max(1, multi_cnt)
    raw_score = (
        code_hits * 4.5
        + kw_hits * 2.2
        + avg_conf * 3.5
        + min(1.5, len(lines) * 0.08)
    )
    # 扫描件标题栏里，竖排文字也可能被 OCR 误读成高置信单行。
    # 若绝大多数识别框是竖的，不能只因图号/关键字命中就选这个方向；
    # 否则 AP-DJ2408-02 会把 0° 误判为最佳方向，整页不再旋正。
    # 正向文本的 horiz_ratio≈1，不受影响；仅压低明显竖排的候选。
    layout_factor = 0.35 + 0.65 * horiz_ratio
    score = raw_score * layout_factor + horiz_ratio * 2.0
    return {
        "score": round(score, 4),
        "code_hits": code_hits,
        "kw_hits": kw_hits,
        "avg_conf": round(avg_conf, 4),
        "horiz_ratio": round(horiz_ratio, 4),
    }


class LocalOcrEngine:
    """线程安全的懒加载 RapidOCR 识别器。"""

    _shared_ocr = None

    @classmethod
    def _get_engine(cls):
        if cls._shared_ocr is None:
            with _OCR_ENGINE_LOCK:
                if cls._shared_ocr is None:
                    from rapidocr_onnxruntime import RapidOCR

                    cls._shared_ocr = RapidOCR()
        return cls._shared_ocr

    @staticmethod
    def _cache_key(
        img: Image.Image,
        *,
        upscale_if_small: bool,
        rotation: int,
        use_angle_cls: bool,
    ) -> Tuple[Any, ...]:
        """由运行环境隔离键、图像尺寸/内容哈希与识别参数构成缓存键，防止跨环境缓存串扰。"""
        import os

        env_scope = (
            os.environ.get("GDL_RUNTIME_MODE", ""),
            os.environ.get("GDL_DATA_ROOT", ""),
            os.environ.get("GDL_DB_PATH", ""),
        )
        digest = sha256(img.tobytes()).digest()
        return (_ocr_runtime_version(), _OCR_PREPROCESS_VERSION, env_scope, img.width, img.height, digest, bool(upscale_if_small),
                int(rotation) % 360, bool(use_angle_cls))

    def recognize_image(
        self,
        image_input: str | Path | Image.Image | np.ndarray,
        *,
        upscale_if_small: bool = True,
        rotation: int = 0,
        use_angle_cls: bool = True,
    ) -> List[OcrLine]:
        """识别本地图片或内存图像中的文本行与边界框（同图同参数命中进程级缓存）。"""
        if isinstance(image_input, (str, Path)):
            img = Image.open(image_input).convert("RGB")
        elif isinstance(image_input, Image.Image):
            img = image_input.convert("RGB")
        else:
            img = Image.fromarray(image_input).convert("RGB")

        engine = self._get_engine()
        cacheable = img.width * img.height <= _OCR_CACHE_MAX_PIXELS
        key = (
            (engine, *self._cache_key(
                img,
                upscale_if_small=upscale_if_small,
                rotation=rotation,
                use_angle_cls=use_angle_cls,
            ))
            if cacheable and type(engine).__hash__ is not None else None
        )
        if key is not None:
            with _OCR_CACHE_LOCK:
                generation = _OCR_CACHE_GENERATION
                cached = _OCR_RESULT_CACHE.get(key)
                if cached is not None:
                    _OCR_RESULT_CACHE.move_to_end(key)
                    return deepcopy(cached)

        scale = 1.0
        infer_img = img
        if upscale_if_small and (infer_img.width < 900 or infer_img.height < 400):
            scale = 2.0
            infer_img = infer_img.resize(
                (int(infer_img.width * scale), int(infer_img.height * scale)),
                Image.Resampling.LANCZOS,
            )

        arr = np.array(infer_img)
        raw_res, _elapse = engine(arr, use_cls=use_angle_cls)
        if not raw_res:
            lines: List[OcrLine] = []
        else:
            lines = []
            for item in raw_res:
                box_pts, text, score = item[0], str(item[1]).strip(), float(item[2])
                xs = [float(pt[0]) / scale for pt in box_pts]
                ys = [float(pt[1]) / scale for pt in box_pts]
                lines.append(
                    OcrLine(
                        text=text,
                        confidence=score,
                        bbox=[min(xs), min(ys), max(xs), max(ys)],
                        rotation=rotation % 360,
                        polygon=[[x,y] for x,y in zip(xs,ys)],
                    )
                )

        if key is not None:
            with _OCR_CACHE_LOCK:
                if generation == _OCR_CACHE_GENERATION:
                    _OCR_RESULT_CACHE[key] = deepcopy(lines)
                    _OCR_RESULT_CACHE.move_to_end(key)
                    while len(_OCR_RESULT_CACHE) > _OCR_CACHE_MAX_ENTRIES:
                        _OCR_RESULT_CACHE.popitem(last=False)
        return lines

    def recognize_crop_multiorientation(
        self,
        crop_input: str | Path | Image.Image | np.ndarray,
        *,
        prefer_rotation: int = 0,
        candidate_rotations: Iterable[int] = (0, 90, 180, 270),
        early_exit: bool = True,
        suppress_red: bool = True,
        enhance_contrast: bool = True,
    ) -> Tuple[List[OcrLine], Dict[str, Any]]:
        """对标题栏局部裁剪图像执行红章抑制 + 清晰度评估 + 多方向旋转 OCR 识别，并映射回原裁剪坐标。"""
        raw_rgb = _to_rgb_array(crop_input)
        orig_h, orig_w = raw_rgb.shape[:2]

        stamp_info: Dict[str, Any] = {"red_pixel_count": 0, "red_area_ratio": 0.0, "stamp_detected": False}
        work_rgb = raw_rgb
        if suppress_red:
            work_rgb, stamp_info = suppress_red_stamps(raw_rgb)
        quality = compute_image_quality(raw_rgb, red_area_ratio=stamp_info["red_area_ratio"])

        if enhance_contrast:
            work_rgb = enhance_for_ocr(work_rgb)

        pref = prefer_rotation % 360
        ordered_rots: List[int] = [pref, (pref+180)%360]
        for r in candidate_rotations:
            nr = int(r) % 360
            if nr not in ordered_rots:
                ordered_rots.append(nr)

        best_rot = pref
        best_lines: List[OcrLine] = []
        best_stats = {"score": -100.0, "code_hits": 0, "kw_hits": 0, "avg_conf": 0.0, "horiz_ratio": 0.0}
        rotations_tried: List[int] = []

        for rot_deg in ordered_rots:
            rotations_tried.append(rot_deg)
            k = (rot_deg // 90) % 4
            rot_arr = np.rot90(work_rgb, k=k) if k else work_rgb
            raw_lines = self.recognize_image(rot_arr, upscale_if_small=True, rotation=rot_deg, use_angle_cls=False)
            stats = _score_orientation_pass(raw_lines, rot_deg=rot_deg, prefer_rotation=pref)
            if stats["score"] > best_stats["score"]:
                best_stats = stats
                best_rot = rot_deg
                best_lines = raw_lines

            if (
                early_exit
                and (best_rot+180)%360 in rotations_tried
                and stats["code_hits"] >= 1
                and stats["kw_hits"] >= 2
                and stats["avg_conf"] >= 0.93
                and stats["horiz_ratio"] >= 0.60
            ):
                break

        # 兜底：若抑制红章后仍完全未提取到结构化编号，且原图有大面积印章，再用原始彩色尝试一次最佳方向
        if suppress_red and best_stats["code_hits"] == 0 and stamp_info["stamp_detected"]:
            k = (best_rot // 90) % 4
            fb_arr = np.rot90(raw_rgb, k=k) if k else raw_rgb
            fb_lines = self.recognize_image(fb_arr, upscale_if_small=True, rotation=best_rot, use_angle_cls=False)
            fb_stats = _score_orientation_pass(fb_lines, rot_deg=best_rot, prefer_rotation=pref)
            if fb_stats["score"] > best_stats["score"]:
                best_stats = fb_stats
                best_lines = fb_lines

        mapped_lines: List[OcrLine] = []
        for ln in best_lines:
            mapped_lines.append(
                OcrLine(
                    text=ln.text,
                    confidence=ln.confidence,
                    bbox=map_bbox_from_rot90(ln.bbox, best_rot, float(orig_w), float(orig_h)),
                    rotation=best_rot,
                    polygon=map_polygon_from_rot90(ln.polygon, best_rot, orig_w, orig_h),
                )
            )

        meta = {
            "chosen_rotation": best_rot,
            "rotations_tried": rotations_tried,
            "orientation_stats": best_stats,
            "stamp_info": stamp_info,
            "image_quality": quality,
            "angle_classifier_disabled": True,
        }
        return mapped_lines, meta
