"""奖杯等级根据当前体重与评分数据计算。"""
from __future__ import annotations

import math

from .scoring_data import (
    ScoringDataError,
    ScoringRange,
    ScoringTable,
    active_scoring_table,
)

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


def _table() -> ScoringTable | None:
    try:
        return active_scoring_table()
    except ScoringDataError:
        return None


def _sex_gender(sex: str | None) -> str | None:
    if sex == "♂":
        return "male"
    if sex == "♀":
        return "female"
    return None


def _scored_rows(
    species_key: str,
    sex: str | None,
    table: ScoringTable | None = None,
) -> list[ScoringRange]:
    table = table or _table()
    if table is None:
        return []
    gender = _sex_gender(sex)
    if gender is None:
        return []
    return [
        row
        for row in table.ranges_for(species_key, gender)
        if row.score_high > row.score_low and row.score_high > 0.0
    ]


def _distribution(
    species_key: str,
    sex: str | None,
    weight_kg: float | None,
    table: ScoringTable | None = None,
) -> ScoringRange | None:
    rows = _scored_rows(species_key, sex, table)
    if not rows:
        return None
    if weight_kg is not None and math.isfinite(weight_kg):
        matching = [
            row for row in rows if row.weight_low <= weight_kg <= row.weight_high
        ]
        if matching:
            return min(matching, key=lambda row: row.weight_high - row.weight_low)
        return min(
            rows,
            key=lambda row: abs((row.weight_low + row.weight_high) * 0.5 - weight_kg),
        )
    normal = [row for row in rows if not row.great_one]
    return max(normal or rows, key=lambda row: row.score_high)


def _species_normal_range(
    species_key: str,
    table: ScoringTable | None = None,
) -> tuple[float, float] | None:
    table = table or _table()
    if table is None:
        return None
    return table.normal_score_range(species_key)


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

    def matches(row) -> bool:
        return (
            row.weight_low <= weight_kg <= row.weight_high
            and row.score_low <= trophy_score <= row.score_high
        )

    great = any(row.great_one and matches(row) for row in rows)
    if not great:
        return False
    return not any(not row.great_one and matches(row) for row in rows)


def thresholds(
    species_key: str,
    sex: str | None,
    weight_kg: float | None,
) -> tuple[float, float, float] | None:
    """Return the silver, gold and diamond thresholds derived from RTPC min/max scores."""
    row = _distribution(species_key, sex, weight_kg)
    if row is None:
        return None
    if row.great_one:
        low, high = float(row.score_low), float(row.score_high)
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
    if not _scored_rows(species_key, sex):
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
