"""Trophy grade from the local game catalogue and live animal statistics."""
from __future__ import annotations

import math

from .catalog import CATALOG

GRADES = ("无", "铜", "银", "金", "钻", "珍禽异兽")
GRADE_COLORS: dict[str, tuple[int, int, int]] = {
    "无": (154, 164, 178),
    "铜": (205, 137, 92),
    "银": (240, 247, 255),
    "金": (255, 209, 92),
    "钻": (86, 214, 255),
    "珍禽异兽": (190, 255, 64),
}
GRADE_DEFAULT = GRADE_COLORS["无"]


def _sex_value(sex: str | None) -> int | None:
    if sex == "♂":
        return 0
    if sex == "♀":
        return 1
    return None


def _scored_rows(species_key: str, sex: str | None) -> list[tuple]:
    entry = CATALOG.get(species_key)
    if not entry:
        return []
    wanted = _sex_value(sex)
    if wanted is None:
        return []
    return [
        row
        for row in entry["scoring"]
        if (wanted is None or row[0] == wanted)
        and row[3] is not None
        and row[4] is not None
        and row[4] > row[3]
        and row[4] > 0
    ]


def _distribution(species_key: str, sex: str | None, weight_kg: float | None) -> tuple | None:
    rows = _scored_rows(species_key, sex)
    if not rows:
        return None
    if weight_kg is not None and math.isfinite(weight_kg):
        matching = [row for row in rows if row[1] <= weight_kg <= row[2]]
        if matching:
            return min(matching, key=lambda row: row[2] - row[1])
        return min(rows, key=lambda row: abs((row[1] + row[2]) * 0.5 - weight_kg))
    normal = [row for row in rows if not row[5]]
    return max(normal or rows, key=lambda row: row[4])


def _species_normal_range(species_key: str) -> tuple[float, float] | None:
    entry = CATALOG.get(species_key)
    if not entry:
        return None
    rows = [
        row
        for row in entry["scoring"]
        if not row[5]
        and row[3] is not None
        and row[4] is not None
        and row[4] > row[3]
        and row[4] > 0
    ]
    if not rows:
        return None
    return min(float(row[3]) for row in rows), max(float(row[4]) for row in rows)


def is_great_one(
    species_key: str,
    sex: str | None,
    weight_kg: float | None,
    trophy_score: float | None,
) -> bool:
    if weight_kg is None or trophy_score is None:
        return False
    if not (
        math.isfinite(weight_kg)
        and math.isfinite(trophy_score)
        and weight_kg > 0.0
        and trophy_score > 0.0
    ):
        return False
    rows = _scored_rows(species_key, sex)
    if not rows:
        return False

    def matches(row: tuple) -> bool:
        return (
            row[1] <= weight_kg <= row[2]
            and row[3] <= trophy_score <= row[4]
        )

    great = any(row[5] and matches(row) for row in rows)
    if not great:
        return False
    return not any(not row[5] and matches(row) for row in rows)


def thresholds(
    species_key: str, sex: str | None, weight_kg: float | None
) -> tuple[float, float, float] | None:
    """Return the silver, gold and diamond thresholds derived from RTPC min/max scores."""
    row = _distribution(species_key, sex, weight_kg)
    if row is None:
        return None
    if row[5]:
        low, high = float(row[3]), float(row[4])
    else:
        normal_range = _species_normal_range(species_key)
        if normal_range is None:
            return None
        low, high = normal_range
    span = high - low
    return low + 0.20 * span, low + 0.60 * span, low + 0.90 * span


def grade_for(
    species_key: str,
    sex: str | None,
    weight_kg: float | None,
    trophy_score: float | None,
) -> str:
    if trophy_score is None or not math.isfinite(trophy_score) or trophy_score <= 0.0:
        return "无"
    if _sex_value(sex) is None or not _scored_rows(species_key, sex):
        return "无"
    if is_great_one(species_key, sex, weight_kg, trophy_score):
        return "珍禽异兽"
    normal_range = _species_normal_range(species_key)
    if normal_range is None:
        return "无"
    low, high = normal_range
    span = high - low
    silver, gold, diamond = low + 0.20 * span, low + 0.60 * span, low + 0.90 * span
    if trophy_score >= diamond:
        return "钻"
    if trophy_score >= gold:
        return "金"
    if trophy_score >= silver:
        return "银"
    return "铜"
