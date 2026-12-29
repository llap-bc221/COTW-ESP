"""Per-pixel transparent game overlay rendered with Pillow and hosted by Win32."""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import colorsys
import math
import os
from types import SimpleNamespace
import sys
import threading
import time
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .config import ALPHA_STEP, OPACITY_FLOOR, Config
from .fur_data import FurTableError, FurVariant, active_fur_table
from .project import project
from .scoring_data import ScoringDataError, active_scoring_table
from .trophy import GRADE_COLORS, GRADE_DEFAULT, GRADES

_WM_APP_UPDATE = 0x8001
_WM_APP_HIDE = 0x8002
_INDIRECT_UPDATE_RETRY_SECONDS = 5.0
_GROUP_MERGE_PX_BASE = 64.0
_GROUP_MERGE_WORLD_M_BASE = 80.0
_GROUP_MERGE_PX_STEP = 16.0
_GROUP_MERGE_WORLD_M_STEP = 20.0
_GROUP_MERGE_LEVEL_MAX = 5
_GROUP_SPLIT_FACTOR = 1.25
_GROUP_SPLIT_DELAY_SECONDS = 0.2
_GROUP_REFRESH_SECONDS = 0.2
_LABEL_ORDER_DELAY_SECONDS = 1.0
_RARE_FUR_COLORS = {
    2: (0, 229, 208),
    3: (185, 80, 255),
}
_RARE_FUR_STAR_STYLES = {
    2: "rare_star",
    3: "rare_star_full",
}

user32 = ctypes.WinDLL("user32", use_last_error=True)
gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

_FONT_CANDIDATES = (
    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "msyhbd.ttc"),
    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "msyh.ttc"),
    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "simhei.ttf"),
    os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", "seguisb.ttf"),
)
_MARKER_ASSET_DIR = Path(__file__).resolve().parent / "assets" / "markers"
_MARKER_ASSETS = {
    "corners": "corners-arc.png",
    "box": "box-rounded.png",
    "triangle": "triangle-inverted-golden.png",
    "diamond": "diamond.png",
    "dot": "dot.png",
    "rare_star": "rare-fur-star.png",
    "rare_star_full": "rare-fur-star-full.png",
}


@dataclass(frozen=True)
class _Target:
    animal: object
    left: float
    top: float
    right: float
    bottom: float
    direction: tuple[float, float, float] | None = None

    @property
    def cx(self) -> float:
        return (self.left + self.right) * 0.5

    @property
    def cy(self) -> float:
        return (self.top + self.bottom) * 0.5

    @property
    def width(self) -> float:
        return self.right - self.left

    @property
    def height(self) -> float:
        return self.bottom - self.top


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _merge_thresholds(level: int) -> tuple[float, float, float, float]:
    step = max(0, min(_GROUP_MERGE_LEVEL_MAX - 1, int(level) - 1))
    merge_px = _GROUP_MERGE_PX_BASE + _GROUP_MERGE_PX_STEP * step
    merge_world = _GROUP_MERGE_WORLD_M_BASE + _GROUP_MERGE_WORLD_M_STEP * step
    return (
        merge_px,
        merge_world,
        merge_px * _GROUP_SPLIT_FACTOR,
        merge_world * _GROUP_SPLIT_FACTOR,
    )


def _mode_opacity(config: Config, scoped: bool) -> float:
    selected = config.alpha_scoped if scoped else config.alpha_unscoped
    return _clamp(float(selected), OPACITY_FLOOR, 1.0)


def _distance_progress(distance: float, config: Config) -> float:
    return _clamp(float(distance) / max(1.0, float(config.max_distance)), 0.0, 1.0)


def _target_scale(distance: float, config: Config) -> float:
    progress = _distance_progress(distance, config)
    return (
        float(config.scale_max)
        + (float(config.scale_min) - float(config.scale_max)) * progress
    )


def _target_opacity(distance: float, config: Config, scoped: bool) -> float:
    progress = _distance_progress(distance, config)
    base = _mode_opacity(config, scoped)
    minimum = min(base, _clamp(float(config.alpha_min_distance), OPACITY_FLOOR, 1.0))
    return _clamp(base - (base - minimum) * progress, OPACITY_FLOOR, 1.0)


def _rainbow_color(timestamp: float | None) -> tuple[int, int, int]:
    fallback = GRADE_COLORS["珍禽异兽"]
    if timestamp is None or not math.isfinite(timestamp):
        return fallback
    hue = (int(timestamp * 8) % 60) / 60.0
    red, green, blue = colorsys.hsv_to_rgb(hue, 0.9, 1.0)
    return int(red * 255), int(green * 255), int(blue * 255)


def _animal_color(
    animal, config: Config, timestamp: float | None = None
) -> tuple[int, int, int]:
    if not config.show_grade:
        return GRADE_DEFAULT
    if animal.grade == "珍禽异兽":
        return _rainbow_color(timestamp)
    return GRADE_COLORS.get(animal.grade, GRADE_DEFAULT)


_FUR_TABLE_WARNING_SHOWN = False
_SCORING_TABLE_WARNING_SHOWN = False


def _fur_annotation(animal, config: Config) -> FurVariant | None:
    global _FUR_TABLE_WARNING_SHOWN
    if not (config.show_rare_fur or config.show_rare_fur_name):
        return None
    seed = getattr(animal, "visual_seed", None)
    gender = {"♂": "male", "♀": "female"}.get(animal.sex)
    if seed is None or gender is None or not animal.species_key:
        return None
    try:
        table = active_fur_table()
    except (FurTableError, OSError) as exc:
        if not _FUR_TABLE_WARNING_SHOWN:
            print(f"读取毛皮数据失败：{exc}", file=sys.stderr)
            _FUR_TABLE_WARNING_SHOWN = True
        return None
    variant = table.decode(
        animal.species_key,
        gender,
        int(seed),
        great_one=animal.grade == "珍禽异兽",
    )
    if variant is None or variant.rarity not in _RARE_FUR_COLORS:
        return None
    return variant


def _select_group_fur(annotations: list[FurVariant | None]) -> FurVariant | None:
    return max(
        (annotation for annotation in annotations if annotation is not None),
        key=lambda annotation: (annotation.rarity, -annotation.fur_order),
        default=None,
    )


def _percentage_parts(animal, config: Config) -> tuple[int, list[str]]:
    global _SCORING_TABLE_WARNING_SHOWN
    checked = sum(
        bool(value)
        for value in (
            config.show_score_percent,
            config.show_weight_percent,
        )
    )
    if checked == 0:
        return 0, []
    if config.show_numeric_values:
        parts: list[str] = []
        if config.show_score_percent and animal.trophy_score is not None:
            parts.append(f"{animal.trophy_score:.2f}")
        if config.show_weight_percent and animal.weight_kg is not None:
            parts.append(f"{animal.weight_kg:.2f}")
        return checked, parts
    gender = {"♂": "male", "♀": "female"}.get(animal.sex)
    if (
        gender is None
        or not animal.species_key
        or animal.weight_kg is None
        or animal.trophy_score is None
    ):
        return checked, []
    try:
        table = active_scoring_table()
    except (ScoringDataError, OSError) as exc:
        if not _SCORING_TABLE_WARNING_SHOWN:
            print(f"读取评分范围失败：{exc}", file=sys.stderr)
            _SCORING_TABLE_WARNING_SHOWN = True
        return checked, []
    values = table.percentages(
        animal.species_key,
        gender,
        animal.weight_kg,
        animal.trophy_score,
        great_one=animal.grade == "珍禽异兽",
    )
    if values is None:
        return checked, []
    parts: list[str] = []
    if config.show_score_percent and values.score is not None:
        parts.append(f"{values.score}%")
    if config.show_weight_percent and values.weight is not None:
        parts.append(f"{values.weight}%")
    return checked, parts


@lru_cache(maxsize=64)
def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    size = max(1, int(size))
    for path in _FONT_CANDIDATES:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size, index=0)
            except OSError:
                continue
    try:
        return ImageFont.truetype("msyh.ttc", size)
    except OSError as exc:
        print(f"未找到中文字体，使用默认字体：{exc}", file=sys.stderr)
        return ImageFont.load_default(size=size)


def _marker_box(
    animal, matrix, width: int, height: int, layout: str, scale: float = 1.0
) -> _Target | None:
    center = project(matrix, animal.position, width, height, layout)
    if center is None or not (0.0 <= center.x <= width and 0.0 <= center.y <= height):
        return None
    radius = 8.0 * scale
    return _Target(
        animal,
        center.x - radius,
        center.y - radius,
        center.x + radius,
        center.y + radius,
    )


@lru_cache(maxsize=8)
def _marker_alpha(style: str) -> Image.Image:
    filename = _MARKER_ASSETS.get(style)
    if filename is None:
        raise ValueError(f"未知定位框样式：{style!r}")
    path = _MARKER_ASSET_DIR / filename
    if not path.is_file():
        raise FileNotFoundError(f"缺少定位框素材：{path}")
    with Image.open(path) as source:
        return source.convert("RGBA").getchannel("A").copy()


@lru_cache(maxsize=4096)
def _marker_sprite(
    style: str,
    color: tuple[int, int, int],
    alpha: int,
    size: int,
) -> Image.Image:
    mask = _marker_alpha(style).resize((size, size), Image.Resampling.LANCZOS)
    if alpha < 255:
        mask = mask.point(lambda value, opacity=alpha: (value * opacity + 127) // 255)
    sprite = Image.new("RGBA", (size, size), (*color, 0))
    sprite.putalpha(mask)
    return sprite


@lru_cache(maxsize=2048)
def _text_bbox(font, text: str) -> tuple[int, int, int, int]:
    if "\n" in text:
        probe = ImageDraw.Draw(Image.new("L", (1, 1)))
        return probe.multiline_textbbox((0, 0), text, font=font, spacing=2)
    return font.getbbox(text)


def _text_size(
    draw: ImageDraw.ImageDraw | None, text: str, font
) -> tuple[int, int, tuple[int, int, int, int]]:
    bbox = _text_bbox(font, text)
    return bbox[2] - bbox[0], bbox[3] - bbox[1], bbox


def _quantize_alpha(alpha: int) -> int:
    alpha = max(0, min(255, int(alpha)))
    step = ALPHA_STEP * 255.0
    return max(0, min(255, int(round(alpha / step) * step)))


def _pill_padding(scale: float) -> tuple[int, int]:
    return max(2, int(round(5.0 * scale))), max(1, int(round(2.0 * scale)))


@lru_cache(maxsize=1024)
def _pill_sprite(
    text: str,
    font,
    color: tuple[int, int, int],
    alpha: int,
    pad_x: int = 5,
    pad_y: int = 2,
) -> Image.Image:
    text_w, text_h, bbox = _text_size(None, text, font)
    width, height = text_w + pad_x * 2, text_h + pad_y * 2
    sprite = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    sprite_draw = ImageDraw.Draw(sprite)
    ink = (color[0], color[1], color[2], alpha)
    if "\n" in text:
        sprite_draw.multiline_text(
            (pad_x - bbox[0], pad_y - bbox[1]),
            text,
            font=font,
            fill=ink,
            spacing=2,
            align="center",
        )
    else:
        sprite_draw.text((pad_x - bbox[0], pad_y - bbox[1]), text, font=font, fill=ink)
    return sprite


@lru_cache(maxsize=1024)
def _text_sprite(
    text: str,
    font,
    color: tuple[int, int, int],
    alpha: int,
) -> Image.Image:
    bbox = _text_bbox(font, text)
    width, height = max(1, bbox[2] - bbox[0]), max(1, bbox[3] - bbox[1])
    sprite = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    ImageDraw.Draw(sprite).text(
        (-bbox[0], -bbox[1]),
        text,
        font=font,
        fill=(color[0], color[1], color[2], alpha),
    )
    return sprite


def _draw_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font,
    color: tuple[int, int, int],
    alpha: int = 255,
    canvas: Image.Image | None = None,
    scale: float = 1.0,
) -> tuple[int, int, int, int]:
    text_w, text_h, bbox = _text_size(draw, text, font)
    pad_x, pad_y = _pill_padding(scale)
    width, height = text_w + pad_x * 2, text_h + pad_y * 2
    alpha = _quantize_alpha(alpha)
    if canvas is not None:
        canvas.alpha_composite(
            _pill_sprite(text, font, color, alpha, pad_x, pad_y),
            (x, y),
        )
        return x, y, x + width, y + height
    ink = (color[0], color[1], color[2], alpha)
    if "\n" in text:
        draw.multiline_text(
            (x + pad_x - bbox[0], y + pad_y - bbox[1]),
            text,
            font=font,
            fill=ink,
            spacing=2,
            align="center",
        )
    else:
        draw.text((x + pad_x - bbox[0], y + pad_y - bbox[1]), text, font=font, fill=ink)
    return x, y, x + width, y + height


@lru_cache(maxsize=2048)
def _fur_label_sprite(
    text: str,
    font,
    color: tuple[int, int, int],
    rarity: int,
    fur_name: str,
    alpha: int,
    scale: float,
    show_icon: bool,
    show_name: bool,
) -> Image.Image:
    pad_x, pad_y = _pill_padding(scale)
    lines = text.split("\n") if text else [""]
    metrics = []
    for line in lines:
        bbox = _text_bbox(font, line) if line else (0, 0, 0, 0)
        width = bbox[2] - bbox[0]
        height = bbox[3] - bbox[1]
        metrics.append((line, bbox, max(0, width), max(0, height)))

    first_line, first_bbox, first_width, first_height = metrics[0]
    base_width = max((item[2] for item in metrics), default=0)
    icon_size = max(10, int(round(getattr(font, "size", 12) * 1.4))) if show_icon else 0
    name_bbox = _text_bbox(font, fur_name) if show_name and fur_name else (0, 0, 0, 0)
    name_width = max(0, name_bbox[2] - name_bbox[0])
    name_height = max(0, name_bbox[3] - name_bbox[1])
    gap = max(2, int(round(3.0 * scale)))
    first_extra = (gap + icon_size if show_icon else 0) + (
        gap + name_width if show_name and fur_name else 0
    )
    combined_first = first_width + first_extra
    label_width = max(base_width, combined_first)
    first_box_height = max(first_height, icon_size if show_icon else 0, name_height)
    line_gap = 2
    total_height = first_box_height
    if len(metrics) > 1:
        total_height += line_gap + sum(item[3] for item in metrics[1:])
        total_height += line_gap * (len(metrics) - 2)

    sprite = Image.new(
        "RGBA",
        (label_width + pad_x * 2, total_height + pad_y * 2),
        (0, 0, 0, 0),
    )
    sprite_draw = ImageDraw.Draw(sprite)
    ink = (color[0], color[1], color[2], alpha)
    fur_color = _RARE_FUR_COLORS.get(rarity, GRADE_DEFAULT)
    fur_ink = (fur_color[0], fur_color[1], fur_color[2], alpha)

    cursor_x = (label_width - combined_first) / 2
    if first_line:
        first_y = pad_y + (first_box_height - first_height) / 2
        sprite_draw.text(
            (
                pad_x + cursor_x - first_bbox[0],
                first_y - first_bbox[1],
            ),
            first_line,
            font=font,
            fill=ink,
        )
    cursor_x += first_width
    if show_icon:
        cursor_x += gap
        icon = _marker_sprite(
            _RARE_FUR_STAR_STYLES[rarity],
            fur_color,
            alpha,
            icon_size,
        )
        icon_y = pad_y + (first_box_height - icon_size) / 2
        sprite.alpha_composite(
            icon,
            (int(round(pad_x + cursor_x)), int(round(icon_y))),
        )
        cursor_x += icon_size
    if show_name and fur_name:
        if show_icon:
            cursor_x += gap
        name_y = pad_y + (first_box_height - name_height) / 2
        sprite_draw.text(
            (
                pad_x + cursor_x - name_bbox[0],
                name_y - name_bbox[1],
            ),
            fur_name,
            font=font,
            fill=fur_ink,
        )

    line_y = pad_y + first_box_height + line_gap
    for line, bbox, width, height in metrics[1:]:
        if line:
            line_x = (label_width - width) / 2
            sprite_draw.text(
                (
                    pad_x + line_x - bbox[0],
                    line_y - bbox[1],
                ),
                line,
                font=font,
                fill=ink,
            )
        line_y += height + line_gap
    return sprite


def _draw_fur_label(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font,
    color: tuple[int, int, int],
    fur: FurVariant,
    alpha: int,
    canvas: Image.Image,
    scale: float,
    show_icon: bool,
    show_name: bool,
) -> tuple[int, int, int, int]:
    sprite = _fur_label_sprite(
        text,
        font,
        color,
        fur.rarity,
        fur.name,
        _quantize_alpha(alpha),
        scale,
        show_icon,
        show_name,
    )
    canvas.alpha_composite(sprite, (x, y))
    return x, y, x + sprite.width, y + sprite.height


_CIRCLED_CLASS = "①②③④⑤⑥⑦⑧⑨"


def _class_marker(level: int | None) -> str:
    if isinstance(level, int) and 1 <= level <= 9:
        return _CIRCLED_CLASS[level - 1]
    return ""


def _label_text(animal, config: Config) -> str:
    return _label_text_cached(
        animal,
        config.show_names,
        config.show_class,
        config.show_distance,
        config.show_health,
        config.show_numeric_values,
        config.show_score_percent,
        config.show_weight_percent,
    )


@lru_cache(maxsize=4096)
def _label_text_cached(
    animal,
    show_names: bool,
    show_class: bool,
    show_distance: bool,
    show_health: bool,
    show_numeric_values: bool,
    show_score_percent: bool,
    show_weight_percent: bool,
) -> str:
    config = SimpleNamespace(
        show_names=show_names,
        show_class=show_class,
        show_distance=show_distance,
        show_health=show_health,
        show_numeric_values=show_numeric_values,
        show_score_percent=show_score_percent,
        show_weight_percent=show_weight_percent,
    )
    lines: list[str] = []
    checked_percentages, percentage_parts = _percentage_parts(animal, config)
    inline_percentage = (
        percentage_parts[0]
        if checked_percentages == 1 and percentage_parts
        else ""
    )
    percentage_line = (
        " ".join(percentage_parts)
        if checked_percentages >= 2 and percentage_parts
        else ""
    )
    name_line = animal.label if config.show_names else ""
    marker = _class_marker(animal.hunt_class) if config.show_class else ""
    if marker:
        lines.append(f"{marker} {name_line}" if name_line else marker)
    elif name_line:
        lines.append(name_line)
    if inline_percentage:
        if lines:
            lines[-1] = f"{lines[-1]} {inline_percentage}"
        else:
            lines.append(inline_percentage)
    if percentage_line:
        lines.append(percentage_line)
    details: list[str] = []
    if config.show_distance:
        details.append(f"{animal.distance:.0f}m")
    health = animal.health_percent
    if config.show_health:
        if not animal.alive:
            details.append("0%")
        elif health is not None and health < 99.5:
            details.append(f"{health:.0f}%")
    if details:
        lines.append("  ".join(details))
    return "\n".join(lines)


def _label_top(animal, matrix, width: int, height: int, layout: str, box: _Target) -> float:
    center = project(matrix, animal.position, width, height, layout)
    if center is None:
        return box.top
    return center.y - 24.0


def _group_identity(animal) -> str:
    return animal.species_key or animal.name


def _direction_angle(
    first: tuple[float, float, float],
    second: tuple[float, float, float],
) -> float:
    ax, ay, az = first
    bx, by, bz = second
    cx = ay * bz - az * by
    cy = az * bx - ax * bz
    cz = ax * by - ay * bx
    return math.atan2(
        math.sqrt(cx * cx + cy * cy + cz * cz),
        ax * bx + ay * by + az * bz,
    )


def _groups_from_membership(targets, membership) -> list[list[_Target]]:
    by_address = {item.animal.address: item for item in targets}
    groups: list[list[_Target]] = []
    for addresses in membership:
        members = [
            by_address[address] for address in addresses if address in by_address
        ]
        if not members:
            continue
        groups.append(members)
    return groups


def _group_cache_due(state: dict, now: float) -> bool:
    for key in ("group_split_since", "group_oversize_since"):
        timers = state.get(key)
        if not isinstance(timers, dict):
            continue
        if any(
            now - float(since) >= _GROUP_SPLIT_DELAY_SECONDS
            for since in timers.values()
        ):
            return True
    return False


def _cluster_targets(
    targets,
    config: Config,
    state: dict | None = None,
    *,
    now: float | None = None,
    angular_thresholds: tuple[float, float] | None = None,
):
    if now is None:
        now = time.monotonic()
    items = list(targets)
    merge_px, merge_world, split_px, split_world = _merge_thresholds(
        config.merge_threshold_level
    )
    use_angular = angular_thresholds is not None and all(
        item.direction is not None for item in items
    )
    if use_angular:
        merge_limit, split_limit = angular_thresholds

        def closeness(first, second) -> float:
            return _direction_angle(first.direction, second.direction)

    else:
        merge_limit = merge_px
        split_limit = split_px

        def closeness(first, second) -> float:
            return math.hypot(
                first.cx - second.cx,
                first.cy - second.cy,
            )

    if not config.group_targets:
        if state is not None:
            state["target_pairs"] = set()
            state["group_split_since"] = {}
            state["group_oversize_since"] = {}
            state.pop("group_members", None)
            state.pop("group_signature", None)
            state.pop("group_time", None)
            for legacy in ("group_merge_wait", "group_split_wait", "group_oversize_wait"):
                state.pop(legacy, None)
        return [
            [item]
            for item in sorted(items, key=lambda item: item.animal.distance)
        ]
    identities = []
    for item in items:
        key = (_group_identity(item.animal), bool(item.animal.alive))
        identities.append((item.animal.address, key))
    signature = (
        frozenset(identities),
        use_angular,
        angular_thresholds if use_angular else None,
        float(config.label_merge_distance),
        int(config.merge_threshold_level),
    )
    if state is not None:
        cached_membership = state.get("group_members")
        if (
            cached_membership is not None
            and state.get("group_signature") == signature
            and now - float(state.get("group_time", -math.inf))
            < _GROUP_REFRESH_SECONDS
            and not _group_cache_due(state, now)
        ):
            return _groups_from_membership(items, cached_membership)
    ordered = sorted(items, key=lambda item: item.animal.distance)
    keys_by_address = dict(identities)
    identity_groups: dict[tuple[str, bool], list[int]] = {}
    for index, item in enumerate(ordered):
        key = keys_by_address[item.animal.address]
        identity_groups.setdefault(key, []).append(index)
    parents = list(range(len(ordered)))

    def find(index: int) -> int:
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    previous_pairs = set(state.get("target_pairs", ())) if state is not None else set()
    present_addresses = {item.animal.address for item in ordered}
    split_since = dict(state.get("group_split_since", {})) if state is not None else {}
    next_split_since: dict[tuple[int, int], float] = {}
    index_by_address = {
        item.animal.address: index for index, item in enumerate(ordered)
    }
    group_of_index: dict[int, int] = {}
    for group_index, indices in enumerate(identity_groups.values()):
        for index in indices:
            group_of_index[index] = group_index
    candidate_js: dict[int, set[int]] = {}
    cell = max(float(merge_limit), 1e-6)
    bucket_keys: dict[int, tuple[int, ...]] = {}
    if use_angular:
        for index, item in enumerate(ordered):
            dx, dy, dz = item.direction
            length = math.sqrt(dx * dx + dy * dy + dz * dz)
            if length <= 1e-9:
                key = (0, 0, 0)
            else:
                key = (
                    math.floor(dx / length / cell),
                    math.floor(dy / length / cell),
                    math.floor(dz / length / cell),
                )
            bucket_keys[index] = key
    else:
        for index, item in enumerate(ordered):
            bucket_keys[index] = (
                math.floor(item.cx / cell),
                math.floor(item.cy / cell),
            )
    neighbor_steps = (
        tuple(
            (dx, dy, dz)
            for dx in (-1, 0, 1)
            for dy in (-1, 0, 1)
            for dz in (-1, 0, 1)
        )
        if use_angular
        else tuple((dx, dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1))
    )
    for indices in identity_groups.values():
        buckets: dict[tuple[int, ...], list[int]] = {}
        for index in indices:
            buckets.setdefault(bucket_keys[index], []).append(index)
        for index in indices:
            key = bucket_keys[index]
            for delta in neighbor_steps:
                neighbor = tuple(
                    key[axis] + delta[axis] for axis in range(len(key))
                )
                for other in buckets.get(neighbor, ()):
                    if other > index:
                        candidate_js.setdefault(index, set()).add(other)
    for first, second in previous_pairs:
        i = index_by_address.get(first)
        j = index_by_address.get(second)
        if i is None or j is None or group_of_index[i] != group_of_index[j]:
            continue
        if i > j:
            i, j = j, i
        candidate_js.setdefault(i, set()).add(j)
    for indices in identity_groups.values():
        for i in indices:
            for j in sorted(candidate_js.get(i, ())):
                if (
                    ordered[i].animal.distance < float(config.label_merge_distance)
                    or ordered[j].animal.distance < float(config.label_merge_distance)
                ):
                    continue
                pair = tuple(sorted((ordered[i].animal.address, ordered[j].animal.address)))
                distance = closeness(ordered[i], ordered[j])
                world_distance = math.dist(
                    ordered[i].animal.position,
                    ordered[j].animal.position,
                )
                grouped = False
                if state is None:
                    grouped = (
                        distance <= merge_limit
                        and world_distance <= merge_world
                    )
                elif pair in previous_pairs:
                    if (
                        distance <= split_limit
                        and world_distance <= split_world
                    ):
                        grouped = True
                    else:
                        since = split_since.get(pair, now)
                        if now - since < _GROUP_SPLIT_DELAY_SECONDS:
                            grouped = True
                            next_split_since[pair] = since
                elif (
                    distance <= merge_limit
                    and world_distance <= merge_world
                ):
                    grouped = True
                if grouped:
                    root_i, root_j = find(i), find(j)
                    if root_i != root_j:
                        if state is not None and pair in previous_pairs:
                            parents[root_j] = root_i
                        else:
                            left = [k for k in range(len(ordered)) if find(k) == root_i]
                            right = [k for k in range(len(ordered)) if find(k) == root_j]
                            if all(
                                closeness(ordered[a], ordered[b]) <= split_limit
                                and math.dist(
                                    ordered[a].animal.position,
                                    ordered[b].animal.position,
                                )
                                <= split_world
                                for a in left
                                for b in right
                            ):
                                parents[root_j] = root_i
    clusters: dict[int, list[int]] = {}
    for index in range(len(ordered)):
        clusters.setdefault(find(index), []).append(index)
    groups = []
    for indices in clusters.values():
        groups.append([ordered[i] for i in indices])
    oversize_since = dict(state.get("group_oversize_since", {})) if state is not None else {}
    next_oversize_since: dict[tuple[int, ...], float] = {}
    final_groups: list[list[_Target]] = []
    for members in groups:
        if len(members) < 2:
            final_groups.append(members)
            continue
        max_span = max(
            closeness(a, b)
            for index, a in enumerate(members)
            for b in members[index + 1:]
        )
        max_world_span = max(
            math.dist(a.animal.position, b.animal.position)
            for index, a in enumerate(members)
            for b in members[index + 1:]
        )
        if (
            max_span <= split_limit
            and max_world_span <= split_world
        ):
            final_groups.append(members)
            continue
        cluster_key = tuple(sorted(item.animal.address for item in members))
        if state is not None:
            since = oversize_since.get(cluster_key, now)
            if now - since < _GROUP_SPLIT_DELAY_SECONDS:
                next_oversize_since[cluster_key] = since
                final_groups.append(members)
                continue
        compact: list[list[_Target]] = []
        for item in members:
            for subgroup in compact:
                if all(
                    closeness(item, other) <= split_limit
                    and math.dist(item.animal.position, other.animal.position)
                    <= split_world
                    for other in subgroup
                ):
                    subgroup.append(item)
                    break
            else:
                compact.append([item])
        final_groups.extend(compact)
    groups = final_groups
    groups.sort(key=lambda members: min(item.animal.distance for item in members))
    if state is not None:
        active_previous = {
            pair
            for pair in previous_pairs
            if pair[0] in present_addresses and pair[1] in present_addresses
        }
        new_pairs = set()
        for members in groups:
            addresses = sorted(item.animal.address for item in members)
            for x in range(len(addresses)):
                for y in range(x + 1, len(addresses)):
                    new_pairs.add((addresses[x], addresses[y]))
        state["target_pairs"] = new_pairs | (previous_pairs - active_previous)
        state["group_split_since"] = next_split_since
        state["group_oversize_since"] = next_oversize_since
        state["group_members"] = tuple(
            tuple(item.animal.address for item in members) for members in groups
        )
        state["group_signature"] = signature
        state["group_time"] = now
        for legacy in ("group_merge_wait", "group_split_wait", "group_oversize_wait"):
            state.pop(legacy, None)
    return groups


def _stable_label_order(
    groups,
    state: dict | None,
    now: float,
):
    if state is None:
        return groups
    current = [group[5] for group in groups]
    current_set = set(current)
    previous = [key for key in state.get("label_order", ()) if key in current_set]
    if not previous:
        state["label_order"] = current
        state["label_reorder_since"] = None
        return groups
    new_keys = [key for key in current if key not in set(previous)]
    stable = previous + new_keys
    if stable == current:
        state["label_order"] = current
        state["label_reorder_since"] = None
        return groups
    pending_since = state.get("label_reorder_since")
    if not isinstance(pending_since, (int, float)):
        pending_since = now
        state["label_reorder_since"] = now
    if now - pending_since < _LABEL_ORDER_DELAY_SECONDS:
        state["label_order"] = stable
        by_key = {group[5]: group for group in groups}
        return [by_key[key] for key in stable]
    state["label_order"] = current
    state["label_reorder_since"] = None
    return groups


def _label_groups(
    targets,
    tops: dict[int, float],
    config: Config,
    draw,
    font,
    width: int,
    height: int,
    state: dict | None = None,
    timestamp: float | None = None,
    *,
    now: float | None = None,
    angular_thresholds: tuple[float, float] | None = None,
    force_single: bool = False,
):
    """按世界距离把同物种且同存活状态的动物合成一个定位框和计数标签。"""
    if now is None:
        now = time.monotonic()
    if force_single and state is not None:
        state.pop("group_members", None)
        state.pop("group_signature", None)
        state.pop("group_time", None)
    groups = []
    clusters = (
        [[target] for target in targets]
        if force_single
        else _cluster_targets(
            targets,
            config,
            state,
            now=now,
            angular_thresholds=angular_thresholds,
        )
    )
    for cluster in clusters:
        members = [item.animal for item in cluster]
        if len(members) == 1:
            animal = members[0]
            box = cluster[0]
            groups.append((
                animal.distance,
                _label_text(animal, config),
                _animal_color(animal, config, timestamp),
                box.cx,
                tops[animal.address],
                animal.address,
                _fur_annotation(animal, config),
            ))
            continue
        closest = min(members, key=lambda animal: (animal.distance, animal.address))
        if config.show_grade:
            top = max(
                members,
                key=lambda animal: (
                    GRADES.index(animal.grade) if animal.grade in GRADES else 0,
                    -animal.address,
                ),
            )
        else:
            top = closest
        closest_box = next(item for item in cluster if item.animal.address == closest.address)
        top_y = tops[closest.address]
        center_x = closest_box.cx
        distance = closest.distance
        group_line = f"{top.name if config.show_names else ''}*{len(members)}"
        if config.show_class and top.hunt_class:
            marker = _class_marker(top.hunt_class)
            if marker:
                group_line = f"{marker} {group_line}"
        group_lines = [group_line]
        details: list[str] = []
        if config.show_distance:
            details.append(f"{distance:.0f}m")
        if config.show_health and not top.alive:
            details.append("0%")
        if details:
            group_lines.append("  ".join(details))
        group_text = "\n".join(group_lines)
        fur = _select_group_fur(
            [_fur_annotation(animal, config) for animal in members]
        )
        groups.append((
            distance,
            group_text,
            _animal_color(top, config, timestamp),
            center_x,
            top_y,
            closest.address,
            fur,
        ))
    if force_single:
        groups.sort(key=lambda item: item[0])
    return _stable_label_order(groups, state, now)


def _opacity_byte(opacity: float) -> int:
    return max(0, min(255, int(round(opacity * 255.0))))


def _clip_rect(
    bounds: tuple[float, float, float, float], width: int, height: int
) -> tuple[int, int, int, int] | None:
    x0 = max(0, math.floor(bounds[0]))
    y0 = max(0, math.floor(bounds[1]))
    x1 = min(width, math.ceil(bounds[2]))
    y1 = min(height, math.ceil(bounds[3]))
    if x1 <= x0 or y1 <= y0:
        return None
    return x0, y0, x1, y1


def render_overlay_with_rects(
    snapshot,
    config: Config,
    width: int,
    height: int,
    *,
    canvas: Image.Image | None = None,
    previous_dirty: list[tuple[int, int, int, int]] | None = None,
    layout_state: dict | None = None,
) -> tuple[Image.Image, list[tuple[int, int, int, int]]]:
    """Render one RGBA frame and return the rectangles that contain its pixels."""
    width, height = max(1, int(width)), max(1, int(height))
    if canvas is not None and canvas.mode == "RGBA" and canvas.size == (width, height):
        layer = canvas
        for rect in previous_dirty or ():
            x0, y0, x1, y1 = rect
            x0, y0 = max(0, x0), max(0, y0)
            x1, y1 = min(width, x1), min(height, y1)
            if x1 > x0 and y1 > y0:
                layer.paste((0, 0, 0, 0), (x0, y0, x1, y1))
    else:
        layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    if width < 64 or height < 64:
        return layer, []
    draw = ImageDraw.Draw(layer)
    scoped = bool(getattr(snapshot, "scoped", False))
    dirty: list[tuple[int, int, int, int]] = []

    targets: list[_Target] = []
    for animal in snapshot.animals:
        if animal.distance < config.min_distance:
            continue
        if animal.distance > config.max_distance:
            continue
        if animal.alive:
            if not config.show_alive:
                continue
        elif not config.show_corpses:
            continue
        if not config.show_birds and animal.is_bird:
            continue
        box = _marker_box(
            animal,
            snapshot.matrix,
            width,
            height,
            snapshot.layout,
            _target_scale(animal.distance, config),
        )
        if box is not None:
            direction = tuple(
                animal.position[index] - snapshot.camera[index]
                for index in range(3)
            )
            targets.append(
                replace(box, direction=direction if any(direction) else None)
            )
    timestamp = float(getattr(snapshot, "timestamp", 0.0))
    now = time.monotonic()
    if config.show_markers:
        for box in sorted(targets, key=lambda item: item.animal.distance, reverse=True):
            scale = _target_scale(box.animal.distance, config)
            alpha = _quantize_alpha(
                _opacity_byte(_target_opacity(box.animal.distance, config, scoped))
            )
            size = max(1, min(64, int(round(box.width))))
            sprite = _marker_sprite(
                config.marker_style,
                _animal_color(box.animal, config, timestamp),
                alpha,
                size,
            )
            layer.alpha_composite(
                sprite,
                (int(round(box.cx - size * 0.5)), int(round(box.cy - size * 0.5))),
            )
            margin = max(3.0, 2.0 * scale)
            rect = _clip_rect(
                (box.left - margin, box.top - margin, box.right + margin, box.bottom + margin),
                width,
                height,
            )
            if rect is not None:
                dirty.append(rect)

    base_font = _font(config.label_size)
    if not config.show_labels:
        return layer, dirty
    tops = {
        box.animal.address: _label_top(box.animal, snapshot.matrix, width, height, snapshot.layout, box)
        for box in targets
    }
    angular_thresholds = None
    if (
        targets
        and snapshot.proj_y > 0.0
        and math.isfinite(snapshot.proj_y)
        and all(box.direction is not None for box in targets)
    ):
        focal = height * snapshot.proj_y
        merge_px, _merge_world, split_px, _split_world = _merge_thresholds(
            config.merge_threshold_level
        )
        angular_thresholds = (
            2.0 * math.atan(merge_px / focal),
            2.0 * math.atan(split_px / focal),
        )
    force_single = False
    if snapshot.proj_x > 0.0 and math.isfinite(snapshot.proj_x):
        horizontal_fov = 2.0 * math.degrees(math.atan(1.0 / snapshot.proj_x))
        force_single = horizontal_fov < 20.0
    groups = _label_groups(
        targets,
        tops,
        config,
        draw,
        base_font,
        width,
        height,
        layout_state,
        timestamp,
        now=now,
        angular_thresholds=angular_thresholds,
        force_single=force_single,
    )
    for distance, text, color, center_x, anchor_top, key, fur in groups:
        if not text and fur is None:
            continue
        scale = _target_scale(distance, config)
        label_font = _font(max(1, int(round(config.label_size * scale))))
        alpha = _opacity_byte(_target_opacity(distance, config, scoped))
        if fur is not None:
            label_w, label_h = _fur_label_sprite(
                text,
                label_font,
                color,
                fur.rarity,
                fur.name,
                _quantize_alpha(alpha),
                scale,
                config.show_rare_fur,
                config.show_rare_fur_name,
            ).size
        else:
            text_w, text_h, _bbox = _text_size(draw, text, label_font)
            pad_x, pad_y = _pill_padding(scale)
            label_w, label_h = text_w + pad_x * 2, text_h + pad_y * 2
        pill_w, pill_h = label_w, label_h
        x = int(round(_clamp(center_x - pill_w * 0.5, 4, max(4, width - pill_w - 4))))
        label_gap = max(2, int(round(5.0 * scale)))
        base_y = int(round(anchor_top - label_gap - pill_h))
        final_x, final_y = x, base_y
        if fur is None:
            _draw_pill(
                draw,
                final_x,
                final_y,
                text,
                label_font,
                color,
                alpha=alpha,
                canvas=layer,
                scale=scale,
            )
        else:
            _draw_fur_label(
                draw,
                final_x,
                final_y,
                text,
                label_font,
                color,
                fur,
                alpha,
                layer,
                scale,
                config.show_rare_fur,
                config.show_rare_fur_name,
            )
        rect = _clip_rect((final_x, final_y, final_x + pill_w, final_y + pill_h), width, height)
        if rect is not None:
            dirty.append(rect)
    return layer, dirty


def render_overlay(snapshot, config: Config, width: int, height: int) -> Image.Image:
    """Render one RGBA frame with per-pixel, per-target opacity applied."""
    return render_overlay_with_rects(snapshot, config, width, height)[0]


def premultiplied_bgra(image: Image.Image) -> bytes:
    """Convert RGBA to the premultiplied BGRA bytes expected by UpdateLayeredWindow."""
    return image.convert("RGBa").tobytes("raw", "BGRa")


def _normalized_dirty_rects(
    rects: list[tuple[int, int, int, int]],
    width: int,
    height: int,
) -> list[tuple[int, int, int, int]]:
    """Clip and deduplicate dirty rectangles without pairwise merging."""
    boxes: list[tuple[int, int, int, int]] = []
    seen: set[tuple[int, int, int, int]] = set()
    for x0, y0, x1, y1 in rects:
        rect = (max(0, x0), max(0, y0), min(width, x1), min(height, y1))
        if rect[2] <= rect[0] or rect[3] <= rect[1] or rect in seen:
            continue
        seen.add(rect)
        boxes.append(rect)
    merged: list[tuple[int, int, int, int]] = []
    for rect in boxes:
        for index, other in enumerate(merged):
            if (
                rect[0] <= other[2]
                and other[0] <= rect[2]
                and rect[1] <= other[3]
                and other[1] <= rect[3]
            ):
                merged[index] = (
                    min(rect[0], other[0]),
                    min(rect[1], other[1]),
                    max(rect[2], other[2]),
                    max(rect[3], other[3]),
                )
                break
        else:
            merged.append(rect)
    return merged


def _union_dirty_rect(
    rects: list[tuple[int, int, int, int]],
) -> tuple[int, int, int, int] | None:
    if not rects:
        return None
    return (
        min(rect[0] for rect in rects),
        min(rect[1] for rect in rects),
        max(rect[2] for rect in rects),
        max(rect[3] for rect in rects),
    )


def _copy_premultiplied_rects(
    image: Image.Image,
    rects: list[tuple[int, int, int, int]],
    destination: int,
    width: int,
    height: int,
) -> None:
    """Premultiply only drawn rectangles into a zeroed top-down BGRA DIB buffer."""
    stride = width * 4
    normalized = _normalized_dirty_rects(rects, width, height)
    if len(normalized) >= 40:
        whole = image.convert("RGBa").tobytes("raw", "BGRa")
        for x0, y0, x1, y1 in normalized:
            row_bytes = (x1 - x0) * 4
            if row_bytes == stride:
                ctypes.memmove(
                    destination + y0 * stride,
                    whole[y0 * stride:y1 * stride],
                    (y1 - y0) * stride,
                )
                continue
            for y in range(y0, y1):
                source_offset = y * stride + x0 * 4
                ctypes.memmove(
                    destination + y * stride + x0 * 4,
                    whole[source_offset:source_offset + row_bytes],
                    row_bytes,
                )
        return
    for x0, y0, x1, y1 in normalized:
        raw = image.crop((x0, y0, x1, y1)).convert("RGBa").tobytes("raw", "BGRa")
        row_bytes = (x1 - x0) * 4
        if row_bytes == stride:
            ctypes.memmove(destination + y0 * stride, raw, len(raw))
            continue
        source_offset = 0
        for y in range(y0, y1):
            ctypes.memmove(
                destination + y * stride + x0 * 4,
                raw[source_offset:source_offset + row_bytes],
                row_bytes,
            )
            source_offset += row_bytes


def _clear_dib_rects(
    destination: int,
    rects: list[tuple[int, int, int, int]],
    width: int,
    height: int,
) -> None:
    """Clear the rows occupied by the previous frame's dirty rectangles."""
    stride = width * 4
    spans: list[tuple[int, int]] = []
    for x0, y0, x1, y1 in rects:
        x0, x1 = max(0, x0), min(width, x1)
        y0, y1 = max(0, y0), min(height, y1)
        if x1 <= x0 or y1 <= y0:
            continue
        spans.append((y0, y1))
    spans.sort()
    merged: list[list[int]] = []
    for y0, y1 in spans:
        if merged and y0 <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], y1)
        else:
            merged.append([y0, y1])
    for y0, y1 in merged:
        ctypes.memset(destination + y0 * stride, 0, (y1 - y0) * stride)


# ---- Win32 layered-window host -------------------------------------------------

_WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.UINT),
        ("style", wt.UINT),
        ("lpfnWndProc", ctypes.c_void_p),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wt.HINSTANCE),
        ("hIcon", wt.HICON),
        ("hCursor", wt.HANDLE),
        ("hbrBackground", wt.HBRUSH),
        ("lpszMenuName", wt.LPCWSTR),
        ("lpszClassName", wt.LPCWSTR),
        ("hIconSm", wt.HICON),
    ]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


class _UPDATELAYEREDWINDOWINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wt.DWORD),
        ("hdcDst", wt.HDC),
        ("pptDst", ctypes.POINTER(wt.POINT)),
        ("psize", ctypes.POINTER(wt.SIZE)),
        ("hdcSrc", wt.HDC),
        ("pptSrc", ctypes.POINTER(wt.POINT)),
        ("crKey", wt.COLORREF),
        ("pblend", ctypes.POINTER(_BLENDFUNCTION)),
        ("dwFlags", wt.DWORD),
        ("prcDirty", ctypes.POINTER(wt.RECT)),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wt.DWORD * 3)]


kernel32.GetModuleHandleW.argtypes = [wt.LPCWSTR]
kernel32.GetModuleHandleW.restype = wt.HMODULE
user32.DefWindowProcW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.DefWindowProcW.restype = ctypes.c_ssize_t
user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
user32.RegisterClassExW.restype = wt.ATOM
user32.CreateWindowExW.argtypes = [
    wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD,
    ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID,
]
user32.CreateWindowExW.restype = wt.HWND
user32.DestroyWindow.argtypes = [wt.HWND]
user32.DestroyWindow.restype = wt.BOOL
user32.GetMessageW.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT]
user32.GetMessageW.restype = ctypes.c_int
user32.TranslateMessage.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.argtypes = [ctypes.POINTER(wt.MSG)]
user32.DispatchMessageW.restype = ctypes.c_ssize_t
user32.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
user32.PostMessageW.restype = wt.BOOL
user32.PostQuitMessage.argtypes = [ctypes.c_int]
user32.SetWindowPos.argtypes = [
    wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.UINT,
]
user32.SetWindowPos.restype = wt.BOOL
user32.GetDC.argtypes = [wt.HWND]
user32.GetDC.restype = wt.HDC
user32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
user32.ReleaseDC.restype = ctypes.c_int
user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
user32.ShowWindow.restype = wt.BOOL
user32.UpdateLayeredWindow.argtypes = [
    wt.HWND, wt.HDC, ctypes.POINTER(wt.POINT), ctypes.POINTER(wt.SIZE),
    wt.HDC, ctypes.POINTER(wt.POINT), wt.COLORREF, ctypes.POINTER(_BLENDFUNCTION), wt.DWORD,
]
user32.UpdateLayeredWindow.restype = wt.BOOL
if hasattr(user32, "UpdateLayeredWindowIndirect"):
    user32.UpdateLayeredWindowIndirect.argtypes = [
        wt.HWND,
        ctypes.POINTER(_UPDATELAYEREDWINDOWINFO),
    ]
    user32.UpdateLayeredWindowIndirect.restype = wt.BOOL

gdi32.CreateCompatibleDC.argtypes = [wt.HDC]
gdi32.CreateCompatibleDC.restype = wt.HDC
gdi32.CreateDIBSection.argtypes = [
    wt.HDC, ctypes.POINTER(_BITMAPINFO), wt.UINT, ctypes.POINTER(ctypes.c_void_p), wt.HANDLE, wt.DWORD,
]
gdi32.CreateDIBSection.restype = wt.HBITMAP
gdi32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
gdi32.SelectObject.restype = wt.HGDIOBJ
gdi32.DeleteObject.argtypes = [wt.HGDIOBJ]
gdi32.DeleteObject.restype = wt.BOOL
gdi32.DeleteDC.argtypes = [wt.HDC]
gdi32.DeleteDC.restype = wt.BOOL


class OverlayWindow:
    """A click-through, per-pixel-alpha topmost window with its own message loop."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._latest: tuple[bytes, int, int, int, int] | None = None
        self._pending = False
        self._visible = False
        self._want_visible = False
        self._closed = False
        self._hwnd = 0
        self._hinstance = 0
        self._wndproc_ref = None
        self._class_name = f"COTW_ESP_Overlay_{os.getpid()}_{id(self)}"
        self._mem_dc = 0
        self._bitmap = 0
        self._old_bitmap = 0
        self._bits = None
        self._dib_size = (0, 0)
        self._dib_dirty: list[tuple[int, int, int, int]] = []
        self._geometry: tuple[int, int, int, int] | None = None
        self._indirect_supported = hasattr(user32, "UpdateLayeredWindowIndirect")
        self._indirect_ulw = self._indirect_supported
        self._indirect_retry_at = 0.0
        self._render_canvas: Image.Image | None = None
        self._render_dirty: list[tuple[int, int, int, int]] = []
        self._render_signature = None
        self._last_render_key = None
        self._layout_state: dict = {}
        self._thread = threading.Thread(target=self._run, name="cotw-overlay-window", daemon=True)
        self._thread.start()

    def draw(self, snapshot, config: Config, rect) -> None:
        if self._closed or rect.width <= 0 or rect.height <= 0:
            return
        with self._lock:
            if self._closed:
                return
            self._latest = (
                snapshot,
                replace(config),
                rect.width,
                rect.height,
                rect.x,
                rect.y,
            )
            self._want_visible = True
            if self._pending:
                return
            self._pending = True
            hwnd = self._hwnd
        if hwnd:
            user32.PostMessageW(hwnd, _WM_APP_UPDATE, 0, 0)

    def hide(self) -> None:
        with self._lock:
            if not self._visible and not self._pending and not self._want_visible:
                return
            self._visible = False
            self._want_visible = False
            self._latest = None
            hwnd = self._hwnd
        if hwnd:
            user32.PostMessageW(hwnd, _WM_APP_HIDE, 0, 0)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._want_visible = False
            self._latest = None
            hwnd = self._hwnd
        if hwnd:
            user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
        if self._thread.is_alive():
            self._thread.join(timeout=2.0)
            if self._thread.is_alive():
                print("提示层窗口线程未在超时前退出", file=sys.stderr)

    def _run(self) -> None:
        try:
            hwnd = self._create_window()
            if not hwnd:
                print(f"提示层窗口创建失败，错误码 {ctypes.get_last_error()}", file=sys.stderr)
                return
            with self._lock:
                self._hwnd = int(hwnd)
                pending = self._pending
            if pending:
                user32.PostMessageW(hwnd, _WM_APP_UPDATE, 0, 0)
            msg = wt.MSG()
            while True:
                ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret == -1:
                    print(f"提示层消息循环失败，错误码 {ctypes.get_last_error()}", file=sys.stderr)
                    break
                if ret == 0:
                    break
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._release_dib()

    def _create_window(self) -> int | None:
        self._hinstance = int(kernel32.GetModuleHandleW(None) or 0)
        self._wndproc_ref = _WNDPROC(self._wndproc)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(wc)
        wc.style = 0
        wc.lpfnWndProc = ctypes.cast(self._wndproc_ref, ctypes.c_void_p).value
        wc.hInstance = self._hinstance
        wc.lpszClassName = self._class_name
        atom = user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            return None
        style = 0x80000000  # WS_POPUP
        ex_style = 0x00080000 | 0x00000020 | 0x00000080 | 0x08000000 | 0x00000008
        # WS_EX_LAYERED | TRANSPARENT | TOOLWINDOW | NOACTIVATE | TOPMOST
        hwnd = user32.CreateWindowExW(
            ex_style,
            self._class_name,
            "COTW ESP Overlay",
            style,
            0, 0, 1, 1,
            None, None, self._hinstance, None,
        )
        return int(hwnd) if hwnd else None

    def _wndproc(self, hwnd, msg, wparam, lparam):
        if msg == _WM_APP_UPDATE:
            self._apply_latest(hwnd)
            return 0
        if msg == _WM_APP_HIDE:
            user32.ShowWindow(hwnd, 0)
            return 0
        if msg == 0x0002:  # WM_DESTROY
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _apply_latest(self, hwnd) -> None:
        with self._lock:
            payload = self._latest
            self._latest = None
            self._pending = False
            wanted = self._want_visible
        if payload is None or not wanted:
            return
        snapshot, config, width, height, x, y = payload
        if width <= 0 or height <= 0:
            return
        geometry = (x, y, width, height)
        has_rainbow = any(getattr(animal, "grade", "") == "珍禽异兽" for animal in snapshot.animals)
        frame_key = (
            geometry,
            snapshot.animals,
            snapshot.camera,
            snapshot.matrix,
            snapshot.layout,
            snapshot.scoped,
            snapshot.proj_x,
            snapshot.proj_y,
            snapshot.zoom_ratio,
            int(float(getattr(snapshot, "timestamp", 0.0)) * 8) if has_rainbow else None,
            config,
        )
        if (
            frame_key == self._last_render_key
            and self._visible
            and self._geometry == geometry
            and self._render_canvas is not None
        ):
            return
        self._last_render_key = frame_key
        if (
            self._indirect_supported
            and not self._indirect_ulw
            and time.monotonic() >= self._indirect_retry_at
        ):
            self._indirect_ulw = True
        render_signature = (
            width,
            height,
            config.marker_style,
            config.label_size,
            config.show_labels,
            config.show_markers,
            config.show_names,
            config.show_class,
            config.show_grade,
            config.show_distance,
            config.show_health,
            config.show_birds,
            config.show_alive,
            config.show_corpses,
            config.group_targets,
        )
        previous_dib_dirty = list(self._dib_dirty)
        full_redraw = render_signature != self._render_signature
        if full_redraw:
            self._render_signature = render_signature
            self._dib_dirty = [(0, 0, width, height)]
        try:
            image, dirty = render_overlay_with_rects(
                snapshot,
                config,
                width,
                height,
                canvas=self._render_canvas,
                previous_dirty=[(0, 0, width, height)] if full_redraw else self._render_dirty,
                layout_state=self._layout_state,
            )
            self._render_canvas = image
            self._render_dirty = dirty
            if not dirty and not self._dib_dirty:
                return
            if not self._ensure_dib(width, height):
                return
            with self._lock:
                if not self._want_visible:
                    return
            destination = self._bits.value
            _clear_dib_rects(destination, self._dib_dirty, width, height)
            _copy_premultiplied_rects(image, dirty, destination, width, height)
            self._dib_dirty = dirty
            geometry = (x, y, width, height)
            geometry_changed = not self._visible or self._geometry != geometry
            partial = None
            if not full_redraw and not geometry_changed:
                partial = _union_dirty_rect(previous_dib_dirty + list(dirty))
            HWND_TOPMOST = wt.HWND(-1)
            SWP_NOACTIVATE = 0x0010
            SWP_SHOWWINDOW = 0x0040
            if geometry_changed:
                if not user32.SetWindowPos(
                    hwnd,
                    HWND_TOPMOST,
                    x,
                    y,
                    width,
                    height,
                    SWP_NOACTIVATE | SWP_SHOWWINDOW,
                ):
                    print(
                        f"SetWindowPos 失败，错误码 {ctypes.get_last_error()}",
                        file=sys.stderr,
                    )
            dst_dc = user32.GetDC(None)
            try:
                dst = wt.POINT(x, y)
                src = wt.POINT(0, 0)
                size = wt.SIZE(width, height)
                blend = _BLENDFUNCTION(0, 0, 255, 1)  # AC_SRC_OVER, AC_SRC_ALPHA
                ok = False
                if self._indirect_ulw:
                    p_dst = ctypes.pointer(dst)
                    p_size = ctypes.pointer(size)
                    p_src = ctypes.pointer(src)
                    p_blend = ctypes.pointer(blend)
                    p_dirty = None
                    dirty_rect = None
                    if partial is not None:
                        dirty_rect = wt.RECT(
                            partial[0], partial[1], partial[2], partial[3]
                        )
                        p_dirty = ctypes.pointer(dirty_rect)
                    info = _UPDATELAYEREDWINDOWINFO()
                    info.cbSize = ctypes.sizeof(_UPDATELAYEREDWINDOWINFO)
                    info.hdcDst = dst_dc
                    info.pptDst = p_dst
                    info.psize = p_size
                    info.hdcSrc = self._mem_dc
                    info.pptSrc = p_src
                    info.crKey = 0
                    info.pblend = p_blend
                    info.dwFlags = 2
                    info.prcDirty = p_dirty
                    ok = bool(
                        user32.UpdateLayeredWindowIndirect(
                            hwnd, ctypes.byref(info)
                        )
                    )
                    if not ok:
                        code = ctypes.get_last_error()
                        print(
                            f"UpdateLayeredWindowIndirect 失败，改用整窗更新：错误码 {code}",
                            file=sys.stderr,
                        )
                        self._indirect_ulw = False
                        self._indirect_retry_at = (
                            time.monotonic() + _INDIRECT_UPDATE_RETRY_SECONDS
                        )
                if not ok:
                    ok = user32.UpdateLayeredWindow(
                        hwnd, dst_dc, ctypes.byref(dst), ctypes.byref(size),
                        self._mem_dc, ctypes.byref(src), 0, ctypes.byref(blend), 2,
                    )
            finally:
                if dst_dc:
                    user32.ReleaseDC(None, dst_dc)
            if not ok:
                print(f"UpdateLayeredWindow 失败，错误码 {ctypes.get_last_error()}", file=sys.stderr)
                return
            with self._lock:
                self._visible = True
            self._geometry = geometry
        except Exception as exc:
            print(f"提示层绘制失败：{exc}", file=sys.stderr)

    def _ensure_dib(self, width: int, height: int) -> bool:
        if self._dib_size == (width, height) and self._mem_dc and self._bits:
            return True
        self._release_dib()
        screen_dc = user32.GetDC(None)
        if not screen_dc:
            return False
        mem_dc = gdi32.CreateCompatibleDC(screen_dc)
        if not mem_dc:
            user32.ReleaseDC(None, screen_dc)
            return False
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = width
        bmi.bmiHeader.biHeight = -height
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0
        bits = ctypes.c_void_p()
        bitmap = gdi32.CreateDIBSection(mem_dc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        user32.ReleaseDC(None, screen_dc)
        if not bitmap or not bits.value:
            gdi32.DeleteDC(mem_dc)
            return False
        old = gdi32.SelectObject(mem_dc, bitmap)
        self._mem_dc = mem_dc
        self._bitmap = bitmap
        self._old_bitmap = old
        self._bits = bits
        self._dib_size = (width, height)
        ctypes.memset(bits.value, 0, width * height * 4)
        self._dib_dirty = []
        return True

    def _release_dib(self) -> None:
        if self._mem_dc:
            if self._old_bitmap:
                gdi32.SelectObject(self._mem_dc, self._old_bitmap)
            gdi32.DeleteDC(self._mem_dc)
            self._mem_dc = 0
        if self._bitmap:
            gdi32.DeleteObject(self._bitmap)
            self._bitmap = 0
        self._old_bitmap = 0
        self._bits = None
        self._dib_size = (0, 0)
        self._dib_dirty = []
