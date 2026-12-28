"""手动维护的角形评分校准层。"""
from __future__ import annotations

import gzip
import json
import os
from pathlib import Path
from typing import Any

from ._legacy_loader import load_legacy
from .config import ANTLER_CALIBRATION_PATH, ANTLER_LIBRARY_DIR

_legacy = load_legacy("cotw._legacy_antler_score_table", "antler_score_table.pyc")


class AntlerCalibrationError(RuntimeError):
    """角形校准文件无法读取或应用。"""


def load_antler_calibration(
    calibration_path: str | Path = ANTLER_CALIBRATION_PATH,
) -> dict[str, Any]:
    path = Path(calibration_path)
    try:
        with path.open("r", encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError) as exc:
        raise AntlerCalibrationError(f"角形校准文件读取失败：{exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise AntlerCalibrationError("角形校准文件格式不支持")
    if not isinstance(data.get("rules"), list):
        raise AntlerCalibrationError("角形校准文件缺少 rules")
    return data


def _feature_rows(
    source: str,
    library_dir: str | Path,
) -> tuple[dict[int, int], dict[int, list[list[float]]], list[float]]:
    path = Path(library_dir) / source
    try:
        root = _legacy._parse_rtpc(path.read_bytes())
        models, frame_map = _legacy._feature_file(root)
        weights = _legacy._score_weights(models)
    except (OSError, ValueError) as exc:
        raise AntlerCalibrationError(f"校准特征读取失败：{source}：{exc}") from exc
    return frame_map, {model_id: rows for model_id, _kf, rows in models}, weights


def _apply_feature_rule(
    rule: dict[str, Any],
    table: dict[str, Any],
    library_dir: str | Path,
) -> int:
    source = rule.get("source")
    if not isinstance(source, str) or source not in table.get("sources", {}):
        raise AntlerCalibrationError(f"校准来源不存在：{source}")
    try:
        column = int(rule["column"])
        multiplier = float(rule.get("multiplier", 1.0))
    except (KeyError, TypeError, ValueError) as exc:
        raise AntlerCalibrationError(f"校准规则格式错误：{source}") from exc
    if not 0 <= column < 42:
        raise AntlerCalibrationError(f"校准特征列超出范围：{source}/{column}")
    filter_ids = rule.get("models")
    if filter_ids is not None:
        try:
            filter_ids = {int(model_id) for model_id in filter_ids}
        except (TypeError, ValueError) as exc:
            raise AntlerCalibrationError(f"校准模型筛选格式错误：{source}") from exc
    frame_map, rows_by_id, weights = _feature_rows(source, library_dir)
    applied = 0
    for model in table["sources"][source].get("models", []):
        model_id = int(model["id"])
        if filter_ids is not None and model_id not in filter_ids:
            continue
        rows = rows_by_id.get(model_id)
        scores = model.get("scores")
        if rows is None or not isinstance(scores, list):
            raise AntlerCalibrationError(f"校准模型不存在：{source}/{model_id}")
        if len(scores) != len(rows):
            raise AntlerCalibrationError(f"校准分数长度不一致：{source}/{model_id}")
        for score_row in range(len(rows)):
            feature_index = frame_map.get(score_row)
            if feature_index is None or feature_index >= len(rows):
                continue
            raw = rows[feature_index]
            value = raw[column] * _legacy.UNIT_SCALE
            if column == 4:
                value = raw[column]
            scores[score_row] = float(scores[score_row]) + multiplier * weights[column] * value
            applied += 1
    return applied


def apply_antler_calibration(
    input_path: str | Path,
    output_path: str | Path,
    *,
    calibration_path: str | Path = ANTLER_CALIBRATION_PATH,
    library_dir: str | Path = ANTLER_LIBRARY_DIR,
) -> int:
    input_path = Path(input_path)
    output_path = Path(output_path)
    calibration = load_antler_calibration(calibration_path)
    try:
        with gzip.open(input_path, "rt", encoding="utf-8") as stream:
            table = json.load(stream)
    except (OSError, ValueError) as exc:
        raise AntlerCalibrationError(f"基础评分表读取失败：{exc}") from exc
    if not isinstance(table.get("sources"), dict):
        raise AntlerCalibrationError("基础评分表缺少 sources")
    applied = 0
    for rule in calibration["rules"]:
        if not isinstance(rule, dict) or rule.get("type") != "feature_column_extra":
            raise AntlerCalibrationError("不支持的角形校准规则")
        applied += _apply_feature_rule(rule, table, library_dir)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = output_path.with_name(f".{output_path.name}.{os.getpid()}.tmp")
    try:
        with gzip.open(temporary, "wt", encoding="utf-8") as stream:
            json.dump(table, stream, separators=(",", ":"))
        temporary.replace(output_path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return applied
