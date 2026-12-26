"""从当前游戏归档中提取动物体重与评分范围。"""

from __future__ import annotations

import argparse
import csv
import math
import struct
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from cotw.fur_data import (
    NAME_HASH,
    FurExtractionError,
    _extract_animal_blo,
    _find_game_exe,
    _node_class,
    _parse_rtpc,
    _prop,
    _walk,
)
from cotw.game_data import read_game_version
from .config import SCORING_DATA_PATH, SCORING_REFERENCE_PATH

SCORING_SETTINGS_CLASS = "CAnimalTypeScoringSettings"
SCORING_DISTRIBUTION_CLASS = "SAnimalTypeScoringDistributionSettings"
SCORING_GENDER_HASH = 0x69E88C57
SCORING_GREAT_ONE_HASH = 0xDAA06641
SCORING_WEIGHT_LOW_HASH = 0x87EA42C8
SCORING_WEIGHT_HIGH_HASH = 0x29F241F4
SCORING_SCORE_LOW_HASH = 0x140687D8
SCORING_SCORE_HIGH_HASH = 0xE3062A0E


class ScoringDataError(FurExtractionError):
    """当前游戏版本无法完成体重与评分范围提取。"""


@dataclass(frozen=True)
class ScoringRange:
    species_key: str
    gender: str
    weight_low: float
    weight_high: float
    score_low: float
    score_high: float
    great_one: bool
    species_english: str = ""
    species_chinese: str = ""
    hunt_class: int | None = None


@dataclass(frozen=True)
class PercentageValues:
    weight: int | None
    score: int | None


class ScoringTable:
    def __init__(self, ranges: list[ScoringRange]) -> None:
        buckets: dict[tuple[str, str, bool], list[ScoringRange]] = {}
        normal_scores: dict[str, list[tuple[float, float]]] = {}
        self._species_keys: set[str] = set()
        self._species_english: dict[str, str] = {}
        self._species_chinese: dict[str, str] = {}
        self._hunt_classes: dict[str, int] = {}
        for scoring_range in ranges:
            key = (scoring_range.species_key, scoring_range.gender, scoring_range.great_one)
            buckets.setdefault(key, []).append(scoring_range)
            self._species_keys.add(scoring_range.species_key)
            if scoring_range.species_english:
                self._species_english.setdefault(
                    scoring_range.species_key, scoring_range.species_english
                )
            if scoring_range.species_chinese:
                self._species_chinese.setdefault(
                    scoring_range.species_key, scoring_range.species_chinese
                )
            if scoring_range.hunt_class is not None:
                self._hunt_classes.setdefault(
                    scoring_range.species_key, scoring_range.hunt_class
                )
            if (
                not scoring_range.great_one
                and scoring_range.score_high > scoring_range.score_low
                and scoring_range.score_high > 0.0
            ):
                normal_scores.setdefault(scoring_range.species_key, []).append(
                    (scoring_range.score_low, scoring_range.score_high)
                )
        self._buckets = buckets
        self._normal_score_ranges = {
            species_key: (
                min(low for low, _high in score_ranges),
                max(high for _low, high in score_ranges),
            )
            for species_key, score_ranges in normal_scores.items()
        }

    @property
    def species_keys(self) -> tuple[str, ...]:
        return tuple(sorted(self._species_keys))

    def contains_species(self, species_key: str) -> bool:
        return species_key in self._species_keys

    def chinese_name_for(self, species_key: str) -> str:
        return self._species_chinese.get(species_key, "")

    def english_name_for(self, species_key: str) -> str:
        return self._species_english.get(species_key, "")

    def hunt_class_for(self, species_key: str) -> int | None:
        return self._hunt_classes.get(species_key)

    def ranges_for(self, species_key: str, gender: str) -> tuple[ScoringRange, ...]:
        return tuple(
            self._buckets.get((species_key, gender, False), [])
            + self._buckets.get((species_key, gender, True), [])
        )

    def normal_score_range(self, species_key: str) -> tuple[float, float] | None:
        return self._normal_score_ranges.get(species_key)

    def percentages(
        self,
        species_key: str,
        gender: str,
        weight: float | None,
        score: float | None,
        great_one: bool = False,
    ) -> PercentageValues | None:
        candidates = self._buckets.get((species_key, gender, great_one))
        if not candidates:
            return None
        selected = self._select_range(candidates, weight)
        weight_percent = _percent(weight, selected.weight_low, selected.weight_high)
        score_range = (
            (selected.score_low, selected.score_high)
            if great_one
            else self._normal_score_ranges.get(species_key)
        )
        score_percent = (
            _percent(score, score_range[0], score_range[1])
            if score_range is not None
            else None
        )
        return PercentageValues(weight_percent, score_percent)

    @staticmethod
    def _select_range(
        candidates: list[ScoringRange], weight: float | None
    ) -> ScoringRange:
        if weight is None or not math.isfinite(weight):
            return max(candidates, key=lambda item: item.score_high)
        matching = [
            item
            for item in candidates
            if item.weight_low <= weight <= item.weight_high
        ]
        if matching:
            return min(matching, key=lambda item: item.weight_high - item.weight_low)
        return min(
            candidates,
            key=lambda item: abs((item.weight_low + item.weight_high) * 0.5 - weight),
        )


def _percent(value: float | None, low: float, high: float) -> int | None:
    if value is None or not math.isfinite(value):
        return None
    if not (math.isfinite(low) and math.isfinite(high)) or high <= low:
        return None
    raw = (value - low) / (high - low) * 100.0
    return max(1, min(100, int(round(raw))))


def load_scoring_table(path: Path) -> ScoringTable:
    ranges: list[ScoringRange] = []
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream, delimiter="\t")
            required = {
                "species_key",
                "species_english",
                "species_chinese",
                "hunt_class",
                "gender",
                "weight_low",
                "weight_high",
                "score_low",
                "score_high",
                "great_one",
            }
            missing = required - set(reader.fieldnames or ())
            if missing:
                raise ScoringDataError(
                    f"评分范围表 {path} 缺少字段：{', '.join(sorted(missing))}"
                )
            for row in reader:
                try:
                    hunt_class_text = row["hunt_class"].strip()
                    hunt_class = int(hunt_class_text) if hunt_class_text else None
                    ranges.append(
                        ScoringRange(
                            species_key=row["species_key"],
                            gender=row["gender"],
                            weight_low=float(row["weight_low"]),
                            weight_high=float(row["weight_high"]),
                            score_low=float(row["score_low"]),
                            score_high=float(row["score_high"]),
                            great_one=row["great_one"] == "1",
                            species_english=row["species_english"].strip(),
                            species_chinese=row["species_chinese"].strip(),
                            hunt_class=hunt_class,
                        )
                    )
                except (KeyError, TypeError, ValueError) as exc:
                    raise ScoringDataError(f"评分范围表条目无效：{exc}") from exc
    except (OSError, UnicodeError, csv.Error, ScoringDataError) as exc:
        if isinstance(exc, ScoringDataError):
            raise
        raise ScoringDataError(f"无法读取评分范围表 {path}：{exc}") from exc
    return ScoringTable(ranges)


_ACTIVE_SCORING_TABLE: ScoringTable | None = None
_ACTIVE_SCORING_ERROR: ScoringDataError | None = None


def active_scoring_table() -> ScoringTable:
    global _ACTIVE_SCORING_TABLE, _ACTIVE_SCORING_ERROR
    if _ACTIVE_SCORING_TABLE is None:
        if _ACTIVE_SCORING_ERROR is not None:
            raise _ACTIVE_SCORING_ERROR
        candidates = []
        for candidate in (Path(SCORING_DATA_PATH), Path(SCORING_REFERENCE_PATH)):
            if candidate.is_file() and candidate not in candidates:
                candidates.append(candidate)
        if not candidates:
            _ACTIVE_SCORING_ERROR = ScoringDataError(
                f"未找到评分范围表：{SCORING_DATA_PATH} / {SCORING_REFERENCE_PATH}"
            )
            raise _ACTIVE_SCORING_ERROR
        errors: list[str] = []
        for candidate in candidates:
            try:
                _ACTIVE_SCORING_TABLE = load_scoring_table(candidate)
                break
            except ScoringDataError as exc:
                errors.append(str(exc))
                if candidate != candidates[-1]:
                    print(
                        f"评分范围表不可用，尝试其他数据来源：{exc}",
                        file=sys.stderr,
                    )
        if _ACTIVE_SCORING_TABLE is None:
            _ACTIVE_SCORING_ERROR = ScoringDataError(
                "没有可用的评分范围表：" + "；".join(errors)
            )
            raise _ACTIVE_SCORING_ERROR
    return _ACTIVE_SCORING_TABLE


def reset_active_scoring_table() -> None:
    global _ACTIVE_SCORING_TABLE, _ACTIVE_SCORING_ERROR
    _ACTIVE_SCORING_TABLE = None
    _ACTIVE_SCORING_ERROR = None


def _float32(raw_value: int) -> float:
    return struct.unpack("<f", struct.pack("<I", int(raw_value)))[0]


def extract_scoring_ranges(game_exe: Path) -> list[ScoringRange]:
    root = _parse_rtpc(_extract_animal_blo(game_exe))
    ranges: list[ScoringRange] = []
    for animal in _walk(root):
        if _node_class(animal) != "CAnimalType":
            continue
        species_key = _prop(animal, NAME_HASH)
        if not isinstance(species_key, str) or not species_key:
            continue
        for settings in animal.children:
            if _node_class(settings) != SCORING_SETTINGS_CLASS:
                continue
            for distribution in settings.children:
                if _node_class(distribution) != SCORING_DISTRIBUTION_CLASS:
                    continue
                gender_value = _prop(distribution, SCORING_GENDER_HASH, 0)
                gender = {0: "male", 1: "female"}.get(int(gender_value))
                if gender is None:
                    continue
                try:
                    ranges.append(
                        ScoringRange(
                            species_key=species_key,
                            gender=gender,
                            weight_low=_float32(_prop(distribution, SCORING_WEIGHT_LOW_HASH, 0)),
                            weight_high=_float32(_prop(distribution, SCORING_WEIGHT_HIGH_HASH, 0)),
                            score_low=_float32(_prop(distribution, SCORING_SCORE_LOW_HASH, 0)),
                            score_high=_float32(_prop(distribution, SCORING_SCORE_HIGH_HASH, 0)),
                            great_one=bool(
                                int(_prop(distribution, SCORING_GREAT_ONE_HASH, 0))
                            ),
                        )
                    )
                except (TypeError, ValueError, struct.error) as exc:
                    raise ScoringDataError(
                        f"{species_key} 的评分分布字段无效：{exc}"
                    ) from exc
    if not ranges:
        raise ScoringDataError("没有提取到任何体重与评分范围。")
    return ranges


def _read_species_table(path: Path) -> dict[str, dict[str, str]]:
    with path.open("r", encoding="utf-8", newline="") as stream:
        result: dict[str, dict[str, str]] = {}
        for row in csv.DictReader(stream, delimiter="\t"):
            key = row.get("key")
            if key:
                result.setdefault(key, row)
        return result


def _write_ranges(
    ranges: list[ScoringRange],
    output: Path,
    species_table_path: Path,
) -> int:
    species_meta = _read_species_table(species_table_path)
    rows: list[dict[str, str]] = []
    for scoring_range in ranges:
        meta = species_meta.get(scoring_range.species_key)
        if meta is None:
            print(f"警告：物种表中没有 {scoring_range.species_key}", file=sys.stderr)
            meta = {"english": scoring_range.species_key, "chinese": "", "class": ""}
        rows.append(
            {
                "species_key": scoring_range.species_key,
                "species_english": meta.get("english", ""),
                "species_chinese": meta.get("chinese", ""),
                "hunt_class": meta.get("class", ""),
                "gender": scoring_range.gender,
                "weight_low": repr(scoring_range.weight_low),
                "weight_high": repr(scoring_range.weight_high),
                "score_low": repr(scoring_range.score_low),
                "score_high": repr(scoring_range.score_high),
                "great_one": "1" if scoring_range.great_one else "0",
            }
        )
    rows.sort(
        key=lambda row: (
            int(row["hunt_class"]) if row["hunt_class"].lstrip("-").isdigit() else 10**9,
            row["species_english"].casefold(),
            row["species_key"],
            {"male": 0, "female": 1}.get(row["gender"], 9),
            1 if row["great_one"] == "1" else 0,
        )
    )
    fields = [
        "species_key",
        "species_english",
        "species_chinese",
        "hunt_class",
        "gender",
        "weight_low",
        "weight_high",
        "score_low",
        "score_high",
        "great_one",
    ]
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=fields, delimiter="\t", lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    return len(rows)


def extract_current_scoring_data(
    game_exe: Path,
    output: Path,
    species_table_path: Path,
) -> int:
    version = read_game_version(game_exe)
    print(f"游戏版本：{version.code_final}，归档版本：{version.archives}")
    ranges = extract_scoring_ranges(game_exe)
    count = _write_ranges(ranges, output, species_table_path)
    print(f"已写入 {output}，共 {count} 条评分范围记录。")
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--game", default=None, help="游戏目录或 theHunterCotW_F.exe")
    parser.add_argument(
        "--output",
        default=str(REPO_ROOT / "cotw" / "scoring_ranges.tsv"),
        help="输出 TSV 路径",
    )
    parser.add_argument(
        "--species-table",
        default=str(REPO_ROOT / "cotw" / "species_hash_names.tsv"),
        help="物种名称表路径",
    )
    args = parser.parse_args()
    game_exe = _find_game_exe(args.game)
    return extract_current_scoring_data(
        game_exe,
        Path(args.output),
        Path(args.species_table),
    )


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except FurExtractionError as exc:
        print(f"提取失败：{exc}", file=sys.stderr)
        raise SystemExit(1)
