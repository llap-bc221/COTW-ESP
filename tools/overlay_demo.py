"""Generate synthetic overlay previews without reading game memory."""
from __future__ import annotations

import argparse
import math
import os
import sys
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cotw.config import Config  # noqa: E402
from cotw.overlay import render_overlay  # noqa: E402
from cotw.reader import Animal, Snapshot  # noqa: E402


def _font(size: int):
    for name in ("msyhbd.ttc", "msyh.ttc", "simhei.ttf", "seguisb.ttf"):
        try:
            return ImageFont.truetype(os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", name), size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def build_snapshot(width: int, height: int, vertical_fov: float = 70.0) -> Snapshot:
    ky = 1.0 / math.tan(math.radians(vertical_fov) * 0.5)
    kx = ky / (width / height)
    matrix = (
        kx, 0.0, 0.0, 0.0,
        0.0, ky, 0.0, 0.0,
        0.0, 0.0, 0.0, 1.0,
        0.0, 0.0, 1.0, 0.0,
    )
    animals = (
        Animal(1, "白尾鹿", "♂", False, (-2.0, 1.0, 20.0), 20.0, 100.0, 100.0, True,
               "whitetail_deer", 70.0, 200.0, "金"),
        Animal(2, "黑尾鹿", "♀", False, (-10.0, 0.9, 35.0), 35.1, 84.0, 100.0, True,
               "blacktail_deer", 48.0, 25.0, "铜"),
        Animal(3, "驼鹿", "♂", False, (12.0, 1.3, 50.0), 50.2, 100.0, 100.0, True,
               "moose", 70.0, 260.0, "钻"),
        Animal(4, "骡鹿", "♀", False, (4.0, 0.9, 36.0), 36.1, 100.0, 100.0, True,
               "mule_deer", 55.0, 150.0, "银"),
        Animal(5, "黑额黑雁", "♀", True, (3.0, 0.7, 12.0), 12.2, 100.0, 100.0, True,
               "canada_goose", 4.5, 0.0, "无"),
    )
    return Snapshot(
        animals=animals,
        camera=(0.0, 0.0, 0.0),
        matrix=matrix,
        layout="row",
        world=0,
        manager=0,
        timestamp=time.time(),
        forward=(0.0, 0.0, 1.0),
        right=(1.0, 0.0, 0.0),
        proj_x=kx,
        proj_y=ky,
        fov_source="live",
    )


def _background(width: int, height: int) -> Image.Image:
    gradient = ImageOps.colorize(
        Image.linear_gradient("L").resize((width, height)),
        black="#081318",
        white="#1b3836",
    ).convert("RGBA")
    draw = ImageDraw.Draw(gradient)
    horizon = int(height * 0.68)
    draw.rectangle((0, horizon, width, height), fill=(15, 34, 32, 255))
    draw.polygon(
        ((0, horizon), (width * 0.18, horizon - 92), (width * 0.36, horizon - 28),
         (width * 0.58, horizon - 118), (width * 0.80, horizon - 34), (width, horizon - 74),
         (width, horizon), (width, height), (0, height)),
        fill=(24, 54, 51, 255),
    )
    draw.line((0, horizon, width, horizon), fill=(72, 106, 96, 255), width=2)
    draw.text((36, 110), "COTW ESP 界面预览", font=_font(38), fill=(224, 238, 229, 255))
    draw.text(
        (39, 166),
        "合成数据，不是游戏画面 · 用于检查中文标签与奖杯颜色",
        font=_font(18),
        fill=(147, 179, 167, 255),
    )
    for offset in range(-4, 5):
        x = int(width * 0.5 + offset * width * 0.18)
        draw.line((x, horizon, x + (x - width // 2) * 0.22, height), fill=(32, 68, 62, 255), width=1)
    return gradient


def make_preview(config: Config, width: int = 1280, height: int = 720) -> Image.Image:
    snapshot = build_snapshot(width, height)
    overlay = render_overlay(snapshot, config, width, height)
    return Image.alpha_composite(_background(width, height), overlay).convert("RGB")


def main() -> int:
    parser = argparse.ArgumentParser(description="生成 COTW ESP 提示层合成预览（不读取游戏内存）")
    parser.add_argument("--output", default="overlay_preview.png", help="输出 PNG 路径")
    parser.add_argument("--alpha", type=float, default=100.0, help="未开镜不透明度百分比 10–100")
    parser.add_argument("--scoped-alpha", type=float, default=50.0, help="开镜后不透明度百分比 10–100")
    args = parser.parse_args()

    config = Config()
    config.alpha_unscoped = args.alpha / 100.0
    config.alpha_scoped = args.scoped_alpha / 100.0
    config.clamp()
    image = make_preview(config)
    output = Path(args.output).expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    image.save(output)
    print(f"已生成预览：{output}（{image.width}×{image.height}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
