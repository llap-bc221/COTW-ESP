"""Generate 64x64 marker PNG assets and a review preview."""
from __future__ import annotations

import math
import os
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parent.parent
ASSET_DIR = ROOT / "cotw" / "assets" / "markers"
PREVIEW_PATH = ROOT / "docs" / "project2-markers" / "preview-sheet.png"
DESIGN_SIZE = 512
SIZE = 64
SUPERSAMPLE = 8
CANVAS = SIZE * SUPERSAMPLE
STROKE = 26
MARGIN = 28
PHI = (1.0 + math.sqrt(5.0)) / 2.0


def _px(value: float) -> int:
    return int(round(value * CANVAS / DESIGN_SIZE))


def _new_mask() -> tuple[Image.Image, ImageDraw.ImageDraw]:
    mask = Image.new("L", (CANVAS, CANVAS), 0)
    return mask, ImageDraw.Draw(mask)


def _finish(mask: Image.Image) -> Image.Image:
    alpha = mask.resize((SIZE, SIZE), Image.Resampling.LANCZOS)
    image = Image.new("RGBA", (SIZE, SIZE), (255, 255, 255, 0))
    image.putalpha(alpha)
    return image


def _draw_corners() -> Image.Image:
    mask, draw = _new_mask()
    radius = 80
    arm = 150
    box = (_px(MARGIN), _px(MARGIN), _px(DESIGN_SIZE - MARGIN), _px(DESIGN_SIZE - MARGIN))
    draw.rounded_rectangle(box, radius=_px(radius), outline=255, width=_px(STROKE))
    inset = _px(STROKE + 8)
    x0, x1 = _px(MARGIN + arm), _px(DESIGN_SIZE - MARGIN - arm)
    draw.rectangle((x0, _px(MARGIN - 2), x1, _px(MARGIN) + inset), fill=0)
    draw.rectangle(
        (x0, _px(DESIGN_SIZE - MARGIN) - inset, x1, _px(DESIGN_SIZE - MARGIN + 2)),
        fill=0,
    )
    draw.rectangle((_px(MARGIN - 2), x0, _px(MARGIN) + inset, x1), fill=0)
    draw.rectangle(
        (_px(DESIGN_SIZE - MARGIN) - inset, x0, _px(DESIGN_SIZE - MARGIN + 2), x1),
        fill=0,
    )
    return _finish(mask)


def _draw_rounded_box() -> Image.Image:
    mask, draw = _new_mask()
    draw.rounded_rectangle(
        (
            _px(MARGIN),
            _px(MARGIN),
            _px(DESIGN_SIZE - MARGIN),
            _px(DESIGN_SIZE - MARGIN),
        ),
        radius=_px(80),
        outline=255,
        width=_px(STROKE),
    )
    return _finish(mask)


def _draw_inverted_triangle() -> Image.Image:
    mask, draw = _new_mask()
    width = 456.0
    height = width / PHI
    left = (DESIGN_SIZE - width) / 2.0
    right = left + width
    top = (DESIGN_SIZE - height) / 2.0
    bottom = top + height
    apex_x = DESIGN_SIZE / 2.0
    half = width / 2.0
    side = math.hypot(half, height)
    inradius = width * height / (width + 2.0 * side)
    incenter_y = top + inradius
    scale = (inradius - STROKE) / inradius
    outer = [(left, top), (right, top), (apex_x, bottom)]
    inner = [
        (
            DESIGN_SIZE / 2.0 + (x - DESIGN_SIZE / 2.0) * scale,
            incenter_y + (y - incenter_y) * scale,
        )
        for x, y in outer
    ]
    draw.polygon([(_px(x), _px(y)) for x, y in outer], fill=255)
    draw.polygon([(_px(x), _px(y)) for x, y in inner], fill=0)
    return _finish(mask)


def _draw_diamond() -> Image.Image:
    mask, draw = _new_mask()
    half = (DESIGN_SIZE - 2 * MARGIN) / 2.0
    cx = cy = DESIGN_SIZE / 2.0
    outer = [(cx, cy - half), (cx + half, cy), (cx, cy + half), (cx - half, cy)]
    scale = 1.0 - STROKE * math.sqrt(2.0) / half
    inner = [(cx + (x - cx) * scale, cy + (y - cy) * scale) for x, y in outer]
    draw.polygon([(_px(x), _px(y)) for x, y in outer], fill=255)
    draw.polygon([(_px(x), _px(y)) for x, y in inner], fill=0)
    return _finish(mask)


def _draw_dot() -> Image.Image:
    mask, draw = _new_mask()
    diameter = 168.0
    half = diameter / 2.0
    cx = cy = DESIGN_SIZE / 2.0
    draw.ellipse(
        (_px(cx - half), _px(cy - half), _px(cx + half), _px(cy + half)),
        fill=255,
    )
    return _finish(mask)


def _font(size: int, bold: bool = False):
    candidates = (
        os.path.join(
            os.environ.get("WINDIR", r"C:\Windows"),
            "Fonts",
            "msyhbd.ttc" if bold else "msyh.ttc",
        ),
        os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "simhei.ttf"),
    )
    for path in candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default(size=size)


def _paste_marker(panel: Image.Image, marker: Image.Image, position: tuple[int, int], color, size: int):
    preview = marker.resize((size, size), Image.Resampling.LANCZOS)
    tinted = Image.new("RGBA", preview.size, (*color, 0))
    tinted.putalpha(preview.getchannel("A"))
    panel.paste(tinted, position, tinted)


def _make_preview(markers: list[tuple[str, Image.Image]]) -> Image.Image:
    marker_size = 192
    row_width = 232
    margin_x = 36
    width = margin_x * 2 + row_width * len(markers)
    height = 760
    image = Image.new("RGB", (width, height), "#0e1116")
    draw = ImageDraw.Draw(image)
    title_font = _font(28, bold=True)
    label_font = _font(19)
    note_font = _font(15)
    draw.text((margin_x, 24), "项目2 定位框 PNG 素材（64×64）", font=title_font, fill="#f2f4f7")
    draw.text(
        (margin_x, 62),
        "白色透明基准，运行时按等级着色；下排为浅色背景对照",
        font=note_font,
        fill="#98a2b3",
    )
    for index, (label, marker) in enumerate(markers):
        x = margin_x + index * row_width
        _paste_marker(image, marker, (x, 108), (255, 255, 255), marker_size)
        draw.text((x, 312), label, font=label_font, fill="#e4e7ec")
    light = Image.new("RGB", (width, 370), "#f2f4f7")
    light_draw = ImageDraw.Draw(light)
    light_draw.text((margin_x, 20), "浅色背景对照", font=title_font, fill="#101828")
    for index, (label, marker) in enumerate(markers):
        x = margin_x + index * row_width
        _paste_marker(light, marker, (x, 66), (16, 24, 40), marker_size)
        light_draw.text((x, 278), label, font=label_font, fill="#344054")
    image.paste(light, (0, 390))
    draw = ImageDraw.Draw(image)
    notes = (
        "四角：圆角支架，四角带圆弧",
        "方框：四角圆弧倒角",
        "倒三角：宽:高 = 1.618:1",
        "棱形：上下左右四角完整",
        "圆点：实心防抖点",
    )
    draw.text((margin_x, 724), " | ".join(notes), font=note_font, fill="#98a2b3")
    return image


def main() -> int:
    ASSET_DIR.mkdir(parents=True, exist_ok=True)
    markers = [
        ("四角 + 圆弧", _draw_corners()),
        ("方框 + 圆角", _draw_rounded_box()),
        ("倒三角 · 黄金比", _draw_inverted_triangle()),
        ("棱形 · 四角完整", _draw_diamond()),
        ("圆点", _draw_dot()),
    ]
    filenames = [
        "corners-arc.png",
        "box-rounded.png",
        "triangle-inverted-golden.png",
        "diamond.png",
        "dot.png",
    ]
    for (_, marker), filename in zip(markers, filenames):
        marker.save(ASSET_DIR / filename)
    PREVIEW_PATH.parent.mkdir(parents=True, exist_ok=True)
    _make_preview(markers).save(PREVIEW_PATH)
    print(f"已生成 {len(markers)} 个 64×64 定位框资产：{ASSET_DIR}")
    print(f"审查预览：{PREVIEW_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
