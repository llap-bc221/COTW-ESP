"""Persist calibrated memory offsets together with the game version they fit."""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
from dataclasses import dataclass

from .config import APP_VERSION, DEFAULT_OFFSETS


class CalibrationCacheError(RuntimeError):
    """The calibration cache is missing, malformed or does not fit the game."""


@dataclass(frozen=True)
class CalibrationCache:
    adapted_game_version: str
    archives_version: str
    calibrated_at: str
    offsets: dict


def _validate_offsets(raw: object) -> dict:
    if not isinstance(raw, dict):
        raise CalibrationCacheError("offset 缓存不是对象")
    validated: dict = {}
    for key, value in raw.items():
        if key not in DEFAULT_OFFSETS:
            print(f"忽略校准缓存中的未知字段：{key}", file=sys.stderr)
            continue
        default = DEFAULT_OFFSETS[key]
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise CalibrationCacheError(f"offset {key} 类型无效")
        elif isinstance(default, int):
            if isinstance(value, bool) or not isinstance(value, int):
                raise CalibrationCacheError(f"offset {key} 类型无效")
        elif isinstance(default, float):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
            ):
                raise CalibrationCacheError(f"offset {key} 类型无效")
            value = float(value)
        elif isinstance(default, str):
            if not isinstance(value, str):
                raise CalibrationCacheError(f"offset {key} 类型无效")
        else:
            raise CalibrationCacheError(f"offset {key} 缺少类型定义")
        validated[key] = value
    missing = sorted(set(DEFAULT_OFFSETS) - set(validated))
    if missing:
        raise CalibrationCacheError(f"校准缓存缺少 offset：{', '.join(missing)}")
    if validated["matrix_layout"] not in {"row", "col"}:
        raise CalibrationCacheError(f"matrix_layout 无效：{validated['matrix_layout']!r}")
    return validated


def load_calibration_cache(path: str | os.PathLike[str]) -> CalibrationCache | None:
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as stream:
            data = json.load(stream)
    except (OSError, ValueError, TypeError) as exc:
        raise CalibrationCacheError(f"校准缓存读取失败：{exc}") from exc
    if not isinstance(data, dict):
        raise CalibrationCacheError("校准缓存根节点必须是对象")
    if data.get("schema") != 1:
        raise CalibrationCacheError(f"不支持的校准缓存版本：{data.get('schema')!r}")
    game_version = data.get("adapted_game_version")
    if not isinstance(game_version, str) or not game_version:
        raise CalibrationCacheError("校准缓存缺少适配游戏版本")
    archives_version = data.get("archives_version", "")
    if not isinstance(archives_version, str):
        raise CalibrationCacheError("校准缓存的 archives 版本无效")
    calibrated_at = data.get("calibrated_at", "")
    if not isinstance(calibrated_at, str):
        raise CalibrationCacheError("校准缓存的校准时间无效")
    offsets = _validate_offsets(data.get("offsets"))
    return CalibrationCache(
        adapted_game_version=game_version,
        archives_version=archives_version,
        calibrated_at=calibrated_at,
        offsets=offsets,
    )


def save_calibration_cache(path: str | os.PathLike[str], cache: CalibrationCache) -> None:
    offsets = _validate_offsets(cache.offsets)
    payload = {
        "schema": 1,
        "app_version": APP_VERSION,
        "adapted_game_version": cache.adapted_game_version,
        "archives_version": cache.archives_version,
        "calibrated_at": cache.calibrated_at,
        "offsets": offsets,
    }
    directory = os.path.dirname(os.path.abspath(os.fspath(path))) or "."
    fd, temp_path = tempfile.mkstemp(prefix=".calibration-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temp_path, path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError as exc:
            print(f"删除校准缓存临时文件失败：{exc}", file=sys.stderr)
        raise
