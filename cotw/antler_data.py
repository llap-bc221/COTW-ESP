"""恢复的角形数据生成接口，提供统一生成和失败回滚。"""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Callable

from ._legacy_loader import load_legacy
from .antler_calibration import apply_antler_calibration
from .antler_database import AntlerDatabaseError, extract_antler_databases
from .antler_score_table import AntlerScoreTableError, generate_antler_scores
from .config import ANTLER_CALIBRATION_PATH

_legacy = load_legacy("cotw._legacy_antler_data", "antler_data.pyc")
AntlerExtractionError = _legacy.AntlerExtractionError


def extract_antler_data(
    game_exe: str | Path,
    library_dir: str | Path,
    table_path: str | Path,
    models_path: str | Path,
    progress: Callable[[int, int], None] | None = None,
) -> int:
    return _legacy.extract_antler_data(
        game_exe,
        library_dir,
        table_path,
        models_path,
        progress=progress,
    )


def _remove_path(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    else:
        path.unlink(missing_ok=True)


def _replace_bundle(outputs: list[tuple[Path, Path]]) -> None:
    backups: list[tuple[Path, Path]] = []
    created: list[Path] = []
    try:
        for staged, target in outputs:
            backup = target.with_name(f".{target.name}.bundle_bak")
            _remove_path(backup)
            if target.exists():
                target.replace(backup)
                backups.append((backup, target))
            staged.replace(target)
            created.append(target)
    except BaseException:
        for target in reversed(created):
            _remove_path(target)
        for backup, target in reversed(backups):
            if backup.exists():
                _remove_path(target)
                backup.replace(target)
        raise
    else:
        for backup, _target in backups:
            _remove_path(backup)


def extract_antler_bundle(
    game_exe: str | Path,
    library_dir: str | Path,
    table_path: str | Path,
    models_path: str | Path,
    database_path: str | Path,
    scores_path: str | Path,
    progress: Callable[[str, int, int], None] | None = None,
) -> int:
    executable = Path(game_exe)
    library_dir = Path(library_dir)
    table_path = Path(table_path)
    models_path = Path(models_path)
    database_path = Path(database_path)
    scores_path = Path(scores_path)
    token = str(os.getpid())
    stage_library = library_dir.with_name(f".{library_dir.name}.stage-{token}")
    stage_table = table_path.with_name(f".{table_path.name}.stage-{token}")
    stage_models = models_path.with_name(f".{models_path.name}.stage-{token}")
    stage_database = database_path.with_name(f".{database_path.name}.stage-{token}")
    stage_scores = scores_path.with_name(f".{scores_path.name}.stage-{token}")
    stages = (stage_library, stage_table, stage_models, stage_database, stage_scores)
    for path in stages:
        _remove_path(path)

    def feature_progress(current: int, total: int) -> None:
        if progress is not None:
            progress("feature", current, total)

    def database_progress(current: int, total: int) -> None:
        if progress is not None:
            progress("database", current, total)

    def score_progress(current: int, total: int) -> None:
        if progress is not None:
            progress("score", current, total)

    try:
        count = extract_antler_data(
            executable,
            stage_library,
            stage_table,
            stage_models,
            progress=feature_progress,
        )
        extract_antler_databases(
            executable,
            stage_database,
            progress=database_progress,
        )
        generate_antler_scores(
            stage_scores,
            library_dir=stage_library,
            table_path=stage_table,
            progress=score_progress,
        )
        apply_antler_calibration(
            stage_scores,
            stage_scores,
            calibration_path=ANTLER_CALIBRATION_PATH,
            library_dir=stage_library,
        )
        if progress is not None:
            progress("calibration", 1, 1)
        _replace_bundle(
            [
                (stage_library, library_dir),
                (stage_table, table_path),
                (stage_models, models_path),
                (stage_database, database_path),
                (stage_scores, scores_path),
            ]
        )
    except BaseException:
        for path in stages:
            _remove_path(path)
        raise
    return count
