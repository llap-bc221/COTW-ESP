"""恢复的角形数据库生成接口。"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from ._legacy_loader import load_legacy

_legacy = load_legacy("cotw._legacy_antler_database", "antler_database.pyc")
AntlerDatabaseError = _legacy.AntlerDatabaseError


def extract_antler_databases(
    game_exe: str | Path,
    output_path: str | Path,
    progress: Callable[[int, int], None] | None = None,
) -> int:
    return _legacy.extract_antler_databases(game_exe, output_path, progress=progress)
