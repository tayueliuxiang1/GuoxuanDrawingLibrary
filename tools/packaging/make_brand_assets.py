r"""从品牌原图生成安装包所需的图标与启动画面。

产物（直接写入 apps/desktop/assets/，随 spec 打包）：
    app.ico     16/24/32/48/64/128/256 多尺寸，取自 logo 里的 GX 方形标
    splash.png  启动画面底图：原图等比缩放 + 底部深色文字带（进度文字由程序运行时绘制）

用法：
    .venv/Scripts/python.exe tools/packaging/make_brand_assets.py \
        --logo   <GX 方标所在的原图> \
        --splash <星空工厂启动图>

说明：
- 只做几何裁切/缩放，不改色、不加滤镜，保证与品牌原图一致。
- 图标裁切用"非白像素包围盒"自动定位，只取原图左侧 45% 区域，避免带上右侧文字。
"""

from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image

REPO_ROOT = Path(__file__).resolve().parents[2]
ASSET_DIR = REPO_ROOT / "apps" / "desktop" / "assets"

ICON_SIZES = (16, 24, 32, 48, 64, 128, 256)
SPLASH_TARGET_W = 960
STRIP_HEIGHT_RATIO = 0.105  # 底部页脚高度占画面高度的比例

# 页脚配色：与星空画面同色系，白色进度文字在上面对比度足够
FOOTER_FILL = (11, 27, 43)      # #0B1B2B 深海军蓝
FOOTER_RULE = (46, 92, 138)     # #2E5C8A 上沿亮线
FOOTER_RULE_DIM = (23, 48, 72)  # #173048 亮线下的过渡色


def _content_bbox(img: Image.Image) -> tuple[int, int, int, int]:
    """裁出左侧那个方形标志。

    做法：先按列判断"这一列有没有非白像素"，把图切成若干内容段；
    取最左侧一段就是方标，右边的中文/英文字标被自然排除。
    比写死"左侧 45% 宽度"稳，换了排版也不会裁歪。
    """
    rgb = img.convert("RGB")
    w, h = rgb.size
    pixels = rgb.load()

    def is_content(x: int, y: int) -> bool:
        r, g, b = pixels[x, y]
        # 白底 (255,255,255)；允许轻微 JPEG 噪声
        return not (r > 242 and g > 242 and b > 242)

    # 列方向投影（步长 2px 足够）
    col_hit = [False] * w
    for x in range(0, w, 2):
        for y in range(0, h, 2):
            if is_content(x, y):
                col_hit[x] = True
                break

    # 找最左侧的内容段；容忍 <=6px 的空列，避免笔画间隙把标志切碎
    gap_tol = 6
    start = None
    end = None
    blank_run = 0
    for x in range(0, w, 2):
        if col_hit[x]:
            if start is None:
                start = x
            end = x
            blank_run = 0
        elif start is not None:
            blank_run += 2
            if blank_run > gap_tol:
                break

    if start is None or end is None:
        raise ValueError("未在图中找到图形内容，请检查 --logo 原图")

    # 在该列区间内求行方向包围盒
    min_y, max_y = h, -1
    for y in range(0, h, 2):
        for x in range(start, end + 1, 2):
            if is_content(x, y):
                if y < min_y:
                    min_y = y
                if y > max_y:
                    max_y = y
                break

    if max_y < 0:
        raise ValueError("标志区域为空，请检查 --logo 原图")

    # 步长 2 会让边界内缩，外扩 2px 补偿
    return (max(0, start - 2), max(0, min_y - 2), min(w, end + 3), min(h, max_y + 3))


def _square_pad(img: Image.Image) -> Image.Image:
    """补成正方形（居中，用图像四角的中位色填充），避免缩放时变形。"""
    w, h = img.size
    side = max(w, h)
    if w == h:
        return img
    # 取四角颜色的中位数作为填充色，兼容白底与浅灰底
    corners = [img.getpixel(p) for p in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1))]
    fill = tuple(sorted(c[i] for c in corners)[len(corners) // 2] for i in range(3))
    canvas = Image.new("RGB", (side, side), fill)
    canvas.paste(img, ((side - w) // 2, (side - h) // 2))
    return canvas


def build_icon(logo_path: Path, out_path: Path) -> tuple[int, int]:
    src = Image.open(logo_path)
    bbox = _content_bbox(src)
    crop = src.crop(bbox)
    square = _square_pad(crop.convert("RGB"))

    # 先缩到最大尺寸，再由 PIL 统一生成各尺寸，保证小尺寸也清晰
    master = square.resize((256, 256), Image.LANCZOS)
    master.save(out_path, format="ICO", sizes=[(s, s) for s in ICON_SIZES])
    return crop.size


def build_splash(splash_path: Path, out_path: Path) -> tuple[int, int]:
    """原图等比缩放，并在下方追加一条页脚作为进度文字区。

    页脚不用"底边中位色"：那张图底边是道路/树木，取出来是灰绿色，接在星空图上
    像贴了块补丁。改用与画面上半部分（星空）同色系的深海军蓝，并加一条细亮线，
    观感上是一个刻意设计的品牌信息栏。
    """
    src = Image.open(splash_path).convert("RGB")
    w, h = src.size
    target_h = round(SPLASH_TARGET_W * h / w)
    base = src.resize((SPLASH_TARGET_W, target_h), Image.LANCZOS)

    strip_h = max(44, round(target_h * STRIP_HEIGHT_RATIO))

    canvas = Image.new("RGB", (SPLASH_TARGET_W, target_h + strip_h), FOOTER_FILL)
    canvas.paste(base, (0, 0))

    # 页脚上沿：1px 亮线 + 2px 渐深，做出层次，避免与画面生硬拼接
    for x in range(SPLASH_TARGET_W):
        canvas.putpixel((x, target_h), FOOTER_RULE)
        canvas.putpixel((x, target_h + 1), FOOTER_RULE_DIM)

    canvas.save(out_path, format="PNG", optimize=True)
    return canvas.size


def main() -> int:
    ap = argparse.ArgumentParser(description="生成 app.ico 与 splash.png")
    ap.add_argument("--logo", required=True, help="含 GX 方形标的原图路径")
    ap.add_argument("--splash", required=True, help="启动画面原图路径")
    args = ap.parse_args()

    ASSET_DIR.mkdir(parents=True, exist_ok=True)

    logo = Path(args.logo)
    splash = Path(args.splash)
    for p in (logo, splash):
        if not p.is_file():
            raise SystemExit(f"文件不存在：{p}")

    crop_size = build_icon(logo, ASSET_DIR / "app.ico")
    splash_size = build_splash(splash, ASSET_DIR / "splash.png")

    print(f"app.ico     <- {logo.name}  裁切 {crop_size[0]}x{crop_size[1]}  -> 256x256 多尺寸")
    print(f"splash.png  <- {splash.name}  {splash_size[0]}x{splash_size[1]}")
    print(f"输出目录    {ASSET_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
