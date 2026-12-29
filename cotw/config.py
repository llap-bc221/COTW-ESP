"""Application configuration and game memory layout defaults."""
from __future__ import annotations

import json
import math
import os
import shutil
import sys
from dataclasses import asdict, dataclass, fields

APP_NAME = "COTW-ESP"
APP_VERSION = "2.5fix"
GAME_EXE = "theHunterCotW_F.exe"
BUILTIN_GAME_VERSION = "3413561"
BUILTIN_ARCHIVES_VERSION = "3412188"
DEFAULT_TARGET_FPS = 120
FRAME_RATE_OPTIONS = (60, 90, 120)
OPACITY_FLOOR = 0.10
ALPHA_STEP = 0.05
RENDER_DISTANCE_BOUNDS = (100.0, 800.0)
DEFAULT_RENDER_DISTANCE = 500.0
LABEL_MERGE_DISTANCE_BOUNDS = (50, 200)
DEFAULT_LABEL_MERGE_DISTANCE = 50
MERGE_THRESHOLD_LEVEL_BOUNDS = (1, 5)
DEFAULT_MERGE_THRESHOLD_LEVEL = 2
SCALE_MAX_BOUNDS = (1.0, 3.0)
DEFAULT_SCALE_MAX = 1.0
SCALE_MIN_BOUNDS = (0.2, 1.0)
DEFAULT_SCALE_MIN = 0.6186379928315413

MARKER_STYLES: dict[str, str] = {
    "corners": "四角框",
    "box": "方框",
    "triangle": "倒三角",
    "diamond": "菱形",
    "dot": "圆点",
}

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = (
    os.path.dirname(sys.executable)
    if getattr(sys, "frozen", False)
    else os.path.dirname(HERE)
)
APP_DATA_DIR = os.path.join(APP_DIR, "data")
LEGACY_APP_DATA_DIR = os.path.join(APP_DIR, "ESP_data")
CONFIG_PATH = os.path.join(APP_DATA_DIR, "config.json")
CALIBRATION_PATH = os.path.join(APP_DATA_DIR, "calibration.json")
NAME_TABLE_PATH = os.path.join(APP_DATA_DIR, "name_table.tsv")
FUR_DATA_PATH = os.path.join(APP_DATA_DIR, "fur_variants.tsv")
FUR_REFERENCE_PATH = os.path.join(HERE, "fur_variants.tsv")
SCORING_DATA_PATH = os.path.join(APP_DATA_DIR, "scoring_ranges.tsv")
ANTLER_LIBRARY_DIR = os.path.join(APP_DATA_DIR, "antler_library")
ANTLER_TABLE_PATH = os.path.join(APP_DATA_DIR, "antler_tables.tsv")
ANTLER_MODELS_PATH = os.path.join(APP_DATA_DIR, "antler_models.tsv")
ANTLER_SCORES_PATH = os.path.join(APP_DATA_DIR, "antler_scores.json.gz")
ANTLER_DB_PATH = os.path.join(APP_DATA_DIR, "antler_db.json.gz")
ANTLER_CALIBRATION_PATH = os.path.join(APP_DATA_DIR, "antler_calibration.json")
SCORING_REFERENCE_PATH = os.path.join(HERE, "scoring_ranges.tsv")
SPECIES_REFERENCE_PATH = os.path.join(APP_DATA_DIR, "species_hash_names.tsv")
UNKNOWN_SPECIES_LOG_PATH = os.path.join(APP_DATA_DIR, "unknown_species.log")
DATA_STATUS_PATH = os.path.join(APP_DATA_DIR, "data_status.json")


def migrate_legacy_data(
    legacy_dir: str = LEGACY_APP_DATA_DIR,
    data_dir: str = APP_DATA_DIR,
) -> tuple[str, ...]:
    """将旧 ESP_data 中尚未迁移的文件复制到 data，保留旧目录。"""
    if os.path.abspath(legacy_dir) == os.path.abspath(data_dir):
        return ()
    if not os.path.isdir(legacy_dir):
        return ()
    os.makedirs(data_dir, exist_ok=True)
    migrated: list[str] = []
    for name in sorted(os.listdir(legacy_dir)):
        source = os.path.join(legacy_dir, name)
        target = os.path.join(data_dir, name)
        if os.path.exists(target):
            continue
        try:
            if os.path.isdir(source):
                shutil.copytree(source, target)
            else:
                shutil.copy2(source, target)
        except OSError as exc:
            print(f"迁移旧数据失败 {source}：{exc}", file=sys.stderr)
            continue
        migrated.append(name)
    return tuple(migrated)


def ensure_app_data_dir() -> None:
    os.makedirs(APP_DATA_DIR, exist_ok=True)
    migrated = migrate_legacy_data()
    if migrated:
        print(f"已从旧数据目录迁移 {len(migrated)} 项到 data。")


def snap_opacity(value: float) -> float:
    snapped = round(float(value) / ALPHA_STEP) * ALPHA_STEP
    return round(min(1.0, max(OPACITY_FLOOR, snapped)), 2)


@dataclass
class Config:
    config_version: int = 24
    max_distance: float = DEFAULT_RENDER_DISTANCE
    min_distance: float = 0.0
    alpha_unscoped: float = 1.0
    alpha_scoped: float = 0.8
    alpha_min_distance: float = 0.50
    scale_max: float = DEFAULT_SCALE_MAX
    scale_min: float = DEFAULT_SCALE_MIN
    show_names: bool = True
    show_class: bool = False
    show_grade: bool = True
    show_distance: bool = True
    show_health: bool = True
    show_rare_fur: bool = True
    show_rare_fur_name: bool = True
    show_score_percent: bool = True
    show_weight_percent: bool = False
    show_numeric_values: bool = False
    show_birds: bool = False
    show_alive: bool = True
    show_corpses: bool = True
    marker_style: str = "diamond"
    show_labels: bool = True
    show_markers: bool = True
    group_targets: bool = True
    merge_threshold_level: int = DEFAULT_MERGE_THRESHOLD_LEVEL
    label_merge_distance: int = DEFAULT_LABEL_MERGE_DISTANCE
    animal_realtime_limit: int = 20
    animal_warm_limit: int = 60
    bird_realtime_limit: int = 20
    bird_warm_limit: int = 60
    label_size: int = 12
    fov_auto: bool = True
    manual_fov: float = 60.0
    target_fps: int = DEFAULT_TARGET_FPS
    window_topmost: bool = False
    show_status_window: bool = False

    @property
    def frame_interval(self) -> float:
        return 1.0 / self.target_fps

    @classmethod
    def load(cls) -> "Config":
        cfg = cls()
        if not os.path.exists(CONFIG_PATH):
            cfg.save()
            return cfg
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as stream:
                data = json.load(stream)
            if not isinstance(data, dict):
                raise ValueError("配置根节点必须是对象")
        except (OSError, ValueError, TypeError) as exc:
            print(f"配置读取失败，使用默认值：{exc}", file=sys.stderr)
            return cfg

        defaults = cls()
        for item in fields(cls):
            if item.name not in data:
                continue
            value = data[item.name]
            default = getattr(defaults, item.name)
            if not cls._valid_type(default, value):
                print(
                    f"配置项 {item.name} 类型或数值无效，使用默认值 {default!r}",
                    file=sys.stderr,
                )
                continue
            setattr(cfg, item.name, value)
        if not isinstance(data.get("config_version"), int) or data["config_version"] < 8:
            cfg.show_grade = True
            cfg.show_corpses = True
        if not isinstance(data.get("config_version"), int) or data["config_version"] < 16:
            cfg.alpha_unscoped = 0.8
            cfg.alpha_scoped = 0.5
            cfg.animal_realtime_limit = 20
            cfg.animal_warm_limit = 80
            cfg.bird_realtime_limit = 20
            cfg.bird_warm_limit = 120
            cfg.window_topmost = False
        if not isinstance(data.get("config_version"), int) or data["config_version"] < 18:
            cfg.alpha_unscoped = 1.0
            cfg.alpha_scoped = 0.8
            cfg.show_birds = False
            cfg.target_fps = DEFAULT_TARGET_FPS
            cfg.marker_style = "diamond"
        if not isinstance(data.get("config_version"), int) or data["config_version"] < 20:
            cfg.alpha_unscoped = 1.0
            cfg.alpha_scoped = 0.8
            cfg.alpha_min_distance = 0.25
            cfg.show_birds = False
            cfg.marker_style = "diamond"
            cfg.animal_realtime_limit = 20
            cfg.animal_warm_limit = 60
            cfg.bird_realtime_limit = 20
            cfg.bird_warm_limit = 60
            cfg.target_fps = DEFAULT_TARGET_FPS
            cfg.window_topmost = False
        if not isinstance(data.get("config_version"), int) or data["config_version"] < 21:
            cfg.show_corpses = True
        if not isinstance(data.get("config_version"), int) or data["config_version"] < 22:
            cfg.max_distance = DEFAULT_RENDER_DISTANCE
            cfg.scale_max = DEFAULT_SCALE_MAX
            cfg.scale_min = DEFAULT_SCALE_MIN
        if not isinstance(data.get("config_version"), int) or data["config_version"] < 23:
            cfg.max_distance = DEFAULT_RENDER_DISTANCE
            cfg.alpha_unscoped = 1.0
            cfg.alpha_scoped = 0.8
            cfg.alpha_min_distance = 0.40
            cfg.scale_max = DEFAULT_SCALE_MAX
            cfg.scale_min = DEFAULT_SCALE_MIN
        if not isinstance(data.get("config_version"), int) or data["config_version"] < 24:
            cfg.scale_max = DEFAULT_SCALE_MAX
            cfg.scale_min = DEFAULT_SCALE_MIN
        cfg.clamp()
        return cfg

    @staticmethod
    def _valid_type(default: object, value: object) -> bool:
        if isinstance(default, bool):
            return isinstance(value, bool)
        if isinstance(default, int):
            return isinstance(value, int) and not isinstance(value, bool)
        if isinstance(default, float):
            return (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(float(value))
            )
        if isinstance(default, str):
            return isinstance(value, str)
        return False

    def clamp(self) -> None:
        self.config_version = 24
        low, high = RENDER_DISTANCE_BOUNDS
        self.max_distance = min(high, max(low, float(self.max_distance)))
        self.min_distance = min(self.max_distance, max(0.0, float(self.min_distance)))
        self.alpha_unscoped = snap_opacity(self.alpha_unscoped)
        self.alpha_scoped = snap_opacity(self.alpha_scoped)
        self.alpha_min_distance = snap_opacity(self.alpha_min_distance)
        low, high = SCALE_MAX_BOUNDS
        self.scale_max = min(high, max(low, float(self.scale_max)))
        low, high = SCALE_MIN_BOUNDS
        self.scale_min = min(high, max(low, float(self.scale_min)))
        self.label_size = min(20, max(10, int(self.label_size)))
        low, high = LABEL_MERGE_DISTANCE_BOUNDS
        self.label_merge_distance = min(high, max(low, int(self.label_merge_distance)))
        low, high = MERGE_THRESHOLD_LEVEL_BOUNDS
        self.merge_threshold_level = min(
            high, max(low, int(self.merge_threshold_level))
        )
        self.animal_realtime_limit = min(50, max(1, int(self.animal_realtime_limit)))
        self.animal_warm_limit = min(100, max(1, int(self.animal_warm_limit)))
        self.bird_realtime_limit = min(50, max(1, int(self.bird_realtime_limit)))
        self.bird_warm_limit = min(100, max(1, int(self.bird_warm_limit)))
        self.manual_fov = min(120.0, max(20.0, float(self.manual_fov)))
        if self.target_fps not in FRAME_RATE_OPTIONS:
            self.target_fps = DEFAULT_TARGET_FPS
        if self.marker_style not in MARKER_STYLES:
            self.marker_style = "diamond"

    def save(self) -> None:
        try:
            with open(CONFIG_PATH, "w", encoding="utf-8") as stream:
                json.dump(asdict(self), stream, indent=2, ensure_ascii=False)
        except OSError as exc:
            print(f"配置保存失败：{exc}", file=sys.stderr)


DEFAULT_OFFSETS = {
    # Live-verified against build 3413561 (2026-12-13); the first three globals
    # moved by +0x9120 relative to the 3366163 CotwInternal layout.
    "world_rva": 0x27CEEE8,
    "camera_rva": 0x27F0414,
    "view_rva": 0x27F05A4,
    "proj_rva": 0x27F04E4,
    "viewproj_rva": 0x27F0524,
    "camera_block_rva": 0x27F0300,
    "camera_block_size": 0x400,
    "pitch_rva": 0x27F0548,
    "pitch_sign": -1.0,
    "world_manager": 0xB8,
    "manager_begin": 0x28,
    "manager_end": 0x30,
    "entity_anchor_link": 0x10,
    "entity_anchor_rva": 0x30,
    "entity_species": 0x28,
    "entity_hp": 0x17C,
    "entity_hp_max": 0x178,
    "entity_lifecycle": 0xE0,
    "entity_flags": 0xD4,
    "entity_weight": 0x19C,
    "entity_trophy": 0x1A0,
    "species_path": 0xC0,
    "species_name_hash": 0x08,
    "matrix_layout": "col",
}
