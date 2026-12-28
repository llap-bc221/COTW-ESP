"""恢复的角形基础评分表生成接口。"""
from __future__ import annotations

from pathlib import Path
from typing import Callable

from ._legacy_loader import load_legacy

_legacy = load_legacy("cotw._legacy_antler_score_table", "antler_score_table.pyc")
AntlerScoreTableError = _legacy.AntlerScoreTableError


def generate_antler_scores(
    output_path: str | Path,
    *,
    library_dir: str | Path,
    table_path: str | Path,
    progress: Callable[[int, int], None] | None = None,
) -> int:
    return _legacy.generate_antler_scores(
        output_path,
        library_dir=library_dir,
        table_path=table_path,
        progress=progress,
    )
