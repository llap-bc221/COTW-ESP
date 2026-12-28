"""用游戏特征数据生成的评分表计算最终角形评分。"""
from __future__ import annotations

import gzip
import json
import math
import struct
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .config import ANTLER_SCORES_PATH
from .scoring_data import ScoringDataError, active_scoring_table

M32 = 0xFFFFFFFF


class MT19937:
    def __init__(self, seed: int) -> None:
        self.mt = [0] * 624
        self.mt[0] = seed & M32
        for index in range(1, 624):
            previous = self.mt[index - 1]
            self.mt[index] = (
                1812433253 * (previous ^ (previous >> 30)) + index
            ) & M32
        self.index = 624

    def next(self) -> int:
        if self.index >= 624:
            mt = self.mt
            for index in range(624):
                value = (mt[index] & 0x80000000) | (
                    mt[(index + 1) % 624] & 0x7FFFFFFF
                )
                mt[index] = (
                    mt[(index + 397) % 624]
                    ^ (value >> 1)
                    ^ (0x9908B0DF if value & 1 else 0)
                ) & M32
            self.index = 0
        value = self.mt[self.index]
        self.index += 1
        value ^= value >> 11
        value ^= (value << 7) & 0x9D2C5680
        value ^= (value << 15) & 0xEFC60000
        value ^= value >> 18
        return value & M32

    def uniform(self) -> float:
        return struct.unpack("<f", struct.pack("<f", self.next() / 4294967296.0))[0]


def _lcg(state: int) -> int:
    return (0x343FD * state + 0x269EC3) & M32


def _normal_50_15(state: int) -> tuple[float, float]:
    generator = MT19937(state)
    while True:
        first = generator.uniform()
        second = generator.uniform()
        x = 2.0 * first - 1.0
        y = 2.0 * second - 1.0
        radius = x * x + y * y
        if 0.0 < radius < 1.0:
            break
    factor = math.sqrt(-2.0 * math.log(radius) / radius)
    return 50.0 + 15.0 * x * factor, 50.0 + 15.0 * y * factor


@lru_cache(maxsize=8192)
def antler_row(seed: int) -> int:
    value = _normal_50_15(_lcg(seed))[0]
    return min(99, max(0, int(value + 0.5)))


@dataclass(frozen=True)
class AntlerScoreModel:
    model_id: int
    kf_ref: float
    scores: tuple[float, ...]


@dataclass(frozen=True)
class AntlerScoreVariant:
    species: str
    male: bool
    great_one: bool
    min_score: float
    max_score: float
    min_weight: float
    max_weight: float
    models: tuple[AntlerScoreModel, ...]


@lru_cache(maxsize=1)
def _score_variants() -> tuple[AntlerScoreVariant, ...]:
    path = Path(ANTLER_SCORES_PATH)
    if not path.is_file():
        return ()
    try:
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError) as exc:
        print(f"角形评分表读取失败：{exc}", file=sys.stderr)
        return ()
    result: list[AntlerScoreVariant] = []
    for source in data.get("sources", {}).values():
        try:
            models = tuple(
                AntlerScoreModel(
                    model_id=int(model["id"]),
                    kf_ref=float(model["kf_ref"]),
                    scores=tuple(float(score) for score in model["scores"]),
                )
                for model in source["models"]
            )
            if not models:
                continue
            result.append(
                AntlerScoreVariant(
                    species=str(source["species"]),
                    male=bool(source["male"]),
                    great_one=bool(source["great_one"]),
                    min_score=float(source["min_score"]),
                    max_score=float(source["max_score"]),
                    min_weight=float(source["min_weight"]),
                    max_weight=float(source["max_weight"]),
                    models=tuple(sorted(models, key=lambda item: item.kf_ref)),
                )
            )
        except (KeyError, TypeError, ValueError) as exc:
            print(f"角形评分资源格式错误：{exc}", file=sys.stderr)
            continue
    return tuple(result)


@lru_cache(maxsize=1)
def _score_index() -> dict[tuple[str, bool, bool], tuple[AntlerScoreVariant, ...]]:
    grouped: dict[tuple[str, bool, bool], list[AntlerScoreVariant]] = {}
    for variant in _score_variants():
        grouped.setdefault((variant.species, variant.male, variant.great_one), []).append(variant)
    return {key: tuple(value) for key, value in grouped.items()}


@lru_cache(maxsize=256)
def _score_candidates(species: str, male: bool, great_one: bool) -> tuple[AntlerScoreVariant, ...]:
    index = _score_index()
    candidates = index.get((species, male, great_one), ())
    if not candidates and great_one:
        candidates = index.get((species, male, False), ())
    return candidates


@lru_cache(maxsize=1024)
def _select_variant(
    species: str,
    male: bool,
    great_one: bool,
    normal_high: float | None,
) -> AntlerScoreVariant | None:
    candidates = _score_candidates(species, male, great_one)
    if not candidates:
        return None
    if normal_high is None or len(candidates) == 1:
        return candidates[0]
    return min(candidates, key=lambda item: abs(item.max_score * 2.0 - normal_high))


def _nearest_model(models: tuple[AntlerScoreModel, ...], target: float) -> AntlerScoreModel:
    low = 0
    high = len(models) - 1
    while low < high:
        middle = (low + high) // 2
        if models[middle].kf_ref < target:
            low = middle + 1
        else:
            high = middle
    best = low
    if low > 0 and abs(models[low - 1].kf_ref - target) <= abs(models[low].kf_ref - target):
        best = low - 1
    return models[best]


@lru_cache(maxsize=512)
def _normal_score_high(species: str) -> float | None:
    try:
        normal = active_scoring_table().normal_score_range(species)
    except (ScoringDataError, OSError):
        normal = None
    return normal[1] if normal is not None else None


@lru_cache(maxsize=16384)
def _select_model(
    species: str,
    male: bool,
    great_one: bool,
    normal_high: float | None,
    weight_kg: float,
) -> AntlerScoreModel | None:
    variant = _select_variant(species, male, great_one, normal_high)
    if variant is None:
        return None
    span = variant.max_weight - variant.min_weight
    if span <= 0.0:
        return None
    position = min(1.0, max(0.0, (weight_kg - variant.min_weight) / span))
    target = variant.min_score + position * (variant.max_score - variant.min_score)
    return _nearest_model(variant.models, target)


@lru_cache(maxsize=8192)
def _score_from_table(
    species: str,
    sex: str,
    weight_kg: float,
    seed: int,
    great_one: bool,
) -> float | None:
    male = sex == "♂"
    normal_high = _normal_score_high(species)
    model = _select_model(species, male, great_one, normal_high, weight_kg)
    if model is None:
        return None
    row = min(len(model.scores) - 1, antler_row(seed))
    return 2.0 * model.scores[row]


def clear_antler_score_cache() -> None:
    antler_row.cache_clear()
    _score_from_table.cache_clear()
    _score_variants.cache_clear()
    _score_index.cache_clear()
    _score_candidates.cache_clear()
    _select_variant.cache_clear()
    _normal_score_high.cache_clear()
    _select_model.cache_clear()


def score_antler(
    species: str,
    sex: str | None,
    weight_kg: float | None,
    seed: int | None,
    *,
    great_one: bool = False,
) -> float | None:
    if not species or sex not in ("♂", "♀"):
        return None
    if weight_kg is None or not math.isfinite(weight_kg):
        return None
    if seed is None:
        return None
    return _score_from_table(species, sex, weight_kg, seed, great_one)
