"""Structured, read-only reader for the COTW animal manager."""
from __future__ import annotations

import math
import struct
import time
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import Iterable

from .animal_model import AnimalDataSource
from .antler_score import score_antler
from .config import DEFAULT_OFFSETS
from .project import clip_space
from .species import parse_species_info
from .trophy import grade_for
from .win32 import ProcessMemory, ReadError

USER_PTR_MIN = 0x10000
USER_PTR_MAX = 0x00007FFFFFFEFFFF
MAX_ANIMALS = 2048
DEFAULT_ASPECT = 16.0 / 9.0
SCOPE_KY_THRESHOLD = 1.8
REALTIME_LIMIT = 20
WARM_LIMIT = 60
WARM_REFRESH_FRAMES = 60
COLD_REFRESH_FRAMES = 300
POSITION_REFRESH_FRAMES = 6
NEW_ANIMAL_LIMIT = 8
NEW_ANIMAL_RETRY_SECONDS = 5.0
ENTITY_BLOCK_MAX_BYTES = 0x200
REQUIRE_SPECIES = 1
REQUIRE_SEX = 2
REQUIRE_VITALS = 4
REQUIRE_STATS = 8
REQUIRE_FUR = 16
VISUAL_VARIATION_SEED_OFFSET = 0x1B0

# Keep the last valid view/projection for fallback when the current reads fail.
_LAST_FRAME: dict[str, object] = {
    "matrix": None,
    "view": None,
    "forward": None,
    "right": None,
    "proj_x": None,
    "proj_y": None,
    "fov_source": "",
}


def reset_frame_cache() -> None:
    """Clear cached camera data when the attached game process changes."""
    _LAST_FRAME.update(
        matrix=None,
        view=None,
        forward=None,
        right=None,
        proj_x=None,
        proj_y=None,
        fov_source="",
    )


@dataclass(frozen=True)
class ReadRequirements:
    species: bool = True
    sex: bool = True
    vitals: bool = True
    stats: bool = True
    fur: bool = False

    @property
    def mask(self) -> int:
        mask = 0
        if self.species:
            mask |= REQUIRE_SPECIES
        if self.sex:
            mask |= REQUIRE_SEX
        if self.vitals:
            mask |= REQUIRE_VITALS
        if self.stats:
            mask |= REQUIRE_STATS
        if self.fur:
            mask |= REQUIRE_FUR
        return mask

    def with_dependencies(self) -> "ReadRequirements":
        stats = self.stats or self.fur
        return replace(
            self,
            species=self.species or self.sex or stats,
            sex=self.sex or stats,
            stats=stats,
        )


def is_user_ptr(value: int) -> bool:
    return USER_PTR_MIN <= value <= USER_PTR_MAX and value % 2 == 0


def valid_position(pos: tuple[float, float, float]) -> bool:
    if not all(math.isfinite(v) for v in pos):
        return False
    x, y, z = pos
    return -100_000.0 < x < 100_000.0 and -2_000.0 < y < 20_000.0 and -100_000.0 < z < 100_000.0


def _screen_distance(matrix, pos, layout: str) -> float | None:
    cx, cy, _cz, cw = clip_space(matrix, pos, layout)
    if not math.isfinite(cw) or cw <= 1e-5:
        return None
    nx, ny = cx / cw, cy / cw
    if abs(nx) > 1.0 or abs(ny) > 1.0:
        return None
    return nx * nx + ny * ny


def _read_species_info(
    pm: ProcessMemory,
    species_ptr: int,
    species_cache: dict | None = None,
    offsets: dict | None = None,
    allow_path_name: bool = True,
):
    offsets = offsets or DEFAULT_OFFSETS
    if species_cache is not None:
        cached = species_cache.get(species_ptr)
        if cached is not None:
            return cached
    raw = None
    path_ptr = pm.try_u64(species_ptr + offsets["species_path"])
    if path_ptr is not None and is_user_ptr(path_ptr):
        raw = pm.try_read(path_ptr, 160)
    hash_raw = pm.try_read(species_ptr + offsets["species_name_hash"], 4)
    name_hash = (
        struct.unpack("<I", hash_raw)[0]
        if hash_raw is not None and len(hash_raw) == 4
        else None
    )
    if raw is None and name_hash is None:
        return None
    info = parse_species_info(
        raw or b"", name_hash, allow_path_name=allow_path_name
    )
    if species_cache is not None and info.name:
        species_cache[species_ptr] = info
    return info


@dataclass(frozen=True)
class Animal:
    address: int
    name: str
    sex: str | None
    is_bird: bool
    position: tuple[float, float, float]
    distance: float
    hp: float | None
    hp_max: float | None
    alive: bool
    species_key: str = ""
    weight_kg: float | None = None
    trophy_score: float | None = None
    grade: str = "无"
    hunt_class: int | None = None
    visual_seed: int | None = None
    name_hash: int | None = None
    fur_key: str | None = None
    fur_name: str | None = None
    data_source: AnimalDataSource = AnimalDataSource.MEMORY

    @property
    def health_percent(self) -> float | None:
        if self.hp is None or not self.hp_max:
            return None
        return max(0.0, min(150.0, self.hp / self.hp_max * 100.0))

    @property
    def label(self) -> str:
        return f"{self.name}{self.sex or ''}"


@dataclass(frozen=True)
class Snapshot:
    animals: tuple[Animal, ...]
    camera: tuple[float, float, float]
    matrix: tuple[float, ...]
    layout: str
    world: int
    manager: int
    timestamp: float
    forward: tuple[float, float, float] = (0.0, 0.0, -1.0)
    right: tuple[float, float, float] = (1.0, 0.0, 0.0)
    warning: str = ""
    proj_x: float = 0.0
    proj_y: float = 0.0
    fov_source: str = ""
    scoped: bool = False
    zoom_ratio: float = 1.0


@dataclass
class WorldProbe:
    world: int
    manager: int
    count: int
    valid: int
    sample: list[str] = field(default_factory=list)


def _read_vector(
    pm: ProcessMemory,
    manager: int,
    offsets: dict | None = None,
) -> tuple[int, int, tuple[int, ...]]:
    offsets = offsets or DEFAULT_OFFSETS
    raw = pm.read(manager + offsets["manager_begin"], 16)
    begin, end = struct.unpack("<QQ", raw)
    if begin == 0 and end == 0:
        return begin, end, ()
    if not is_user_ptr(begin) or not is_user_ptr(end) or end < begin:
        raise ReadError("动物列表边界异常")
    size = end - begin
    if size % 8 or size // 8 > MAX_ANIMALS:
        raise ReadError("动物列表大小异常")
    count = size // 8
    if count == 0:
        return begin, end, ()
    pointers = struct.unpack(f"<{count}Q", pm.read(begin, count * 8))
    if any(not is_user_ptr(p) for p in pointers) or len(set(pointers)) != len(pointers):
        raise ReadError("动物列表包含无效指针")
    return begin, end, pointers


def _read_anchor_position(
    pm: ProcessMemory,
    pointer: int,
    offsets: dict,
) -> tuple[float, float, float] | None:
    owner = pm.try_u64(pointer + offsets["entity_anchor_link"])
    if owner is None or not is_user_ptr(owner):
        return None
    raw = pm.try_read(owner + offsets["entity_anchor_rva"], 12)
    if raw is None or len(raw) != 12:
        return None
    pos = struct.unpack("<3f", raw)
    return pos if valid_position(pos) else None


def probe_world(
    pm: ProcessMemory,
    world_rva: int,
    offsets: dict | None = None,
) -> WorldProbe | None:
    """Validate one candidate world RVA without scanning memory."""
    offsets = offsets or DEFAULT_OFFSETS
    try:
        world = pm.try_u64(pm.base + world_rva)
        if world is None or not is_user_ptr(world):
            return None
        manager = pm.try_u64(world + offsets["world_manager"])
        if manager is None or not is_user_ptr(manager):
            return None
        _begin, _end, pointers = _read_vector(pm, manager, offsets)
    except (ReadError, struct.error):
        return None

    if not pointers:
        return WorldProbe(world, manager, 0, 0, [])

    valid = 0
    sample: list[str] = []
    for pointer in pointers[:16]:
        try:
            pos = _read_anchor_position(pm, pointer, offsets)
            if pos is None:
                continue
            species = pm.try_u64(pointer + offsets["entity_species"])
            if species is None or not is_user_ptr(species):
                continue
            info = _read_species_info(pm, species, offsets=offsets)
            if info is None:
                continue
            valid += 1
            if len(sample) < 5 and info.name and not info.name.startswith("未知物种"):
                sample.append(info.name)
        except (ReadError, struct.error):
            continue

    if valid == 0:
        return None
    return WorldProbe(world, manager, len(pointers), valid, sample)


def _entity_field_ranges(
    requirements: ReadRequirements, offsets: dict
) -> list[tuple[int, int]]:
    return list(
        _entity_field_ranges_cached(requirements, tuple(sorted(offsets.items())))
    )


@lru_cache(maxsize=64)
def _entity_field_ranges_cached(
    requirements: ReadRequirements,
    offset_items: tuple[tuple[str, int], ...],
) -> tuple[tuple[int, int], ...]:
    offsets = dict(offset_items)
    required = [(int(offsets["entity_anchor_link"]), 8)]
    forbidden: list[tuple[int, int]] = []
    fields = (
        (requirements.species, offsets["entity_species"], 8),
        (requirements.sex, offsets["entity_flags"], 4),
        (requirements.vitals, offsets["entity_lifecycle"], 1),
        (requirements.vitals, offsets["entity_hp_max"], 8),
        (requirements.stats, offsets["entity_weight"], 8),
        (requirements.fur, VISUAL_VARIATION_SEED_OFFSET, 4),
    )
    for enabled, address, size in fields:
        if enabled:
            required.append((int(address), size))
        else:
            forbidden.append((int(address), int(address) + size))
    required.sort()
    batches: list[tuple[int, int]] = []
    current_start = None
    current_end = None
    for start, size in required:
        end = start + size
        if current_start is None:
            current_start, current_end = start, end
            continue
        candidate_end = max(current_end, end)
        blocked = any(
            forbidden_start < candidate_end and forbidden_end > current_start
            for forbidden_start, forbidden_end in forbidden
        )
        if (
            not blocked
            and candidate_end - current_start <= ENTITY_BLOCK_MAX_BYTES
        ):
            current_end = candidate_end
        else:
            batches.append((current_start, current_end))
            current_start, current_end = start, end
    if current_start is not None:
        batches.append((current_start, current_end))
    return tuple(batches)


def _parse_animal(
    pm: ProcessMemory,
    pointer: int,
    camera: tuple[float, float, float],
    species_cache: dict | None = None,
    offsets: dict | None = None,
    requirements: ReadRequirements | None = None,
    entity_batches: list[tuple[int, int]] | None = None,
) -> Animal | None:
    requirements = (requirements or ReadRequirements()).with_dependencies()
    offsets = offsets or DEFAULT_OFFSETS
    try:
        if entity_batches is None:
            entity_batches = _entity_field_ranges(requirements, offsets)
        blocks: list[tuple[int, bytes]] = []
        for start, end in entity_batches:
            raw = pm.try_read(pointer + start, end - start)
            if raw is None or len(raw) != end - start:
                return None
            blocks.append((start, raw))

        def field_bytes(address: int, size: int) -> bytes | None:
            for start, raw in blocks:
                offset = address - start
                if 0 <= offset and offset + size <= len(raw):
                    return raw[offset : offset + size]
            return None

        anchor_raw = field_bytes(offsets["entity_anchor_link"], 8)
        if anchor_raw is None:
            return None
        owner = struct.unpack("<Q", anchor_raw)[0]
        if not is_user_ptr(owner):
            return None
        pos_raw = pm.try_read(owner + offsets["entity_anchor_rva"], 12)
        if pos_raw is None or len(pos_raw) != 12:
            return None
        pos = struct.unpack("<3f", pos_raw)
        if not valid_position(pos):
            return None

        info = None
        if requirements.species:
            species = field_bytes(offsets["entity_species"], 8)
            if species is None:
                return None
            species_ptr = struct.unpack("<Q", species)[0]
            if not is_user_ptr(species_ptr):
                return None
            info = _read_species_info(
                pm, species_ptr, species_cache, offsets, allow_path_name=False
            )
            if info is None or not info.name:
                return None

        sex = info.sex if info is not None else None
        if requirements.sex:
            flags_raw = field_bytes(offsets["entity_flags"], 4)
            if flags_raw is None:
                return None
            flags = struct.unpack("<I", flags_raw)[0]
            if flags & 3 == 2:
                sex = "♀"
            elif sex is None and (flags & 3) in (0, 1):
                sex = "♂"

        hp_max = hp = None
        alive = True
        if requirements.vitals:
            hp_raw = field_bytes(offsets["entity_hp_max"], 8)
            lifetime_raw = field_bytes(offsets["entity_lifecycle"], 1)
            if hp_raw is None or lifetime_raw is None:
                return None
            hp_max, hp = struct.unpack(
                "<2f",
                hp_raw,
            )
            if not (math.isfinite(hp) and math.isfinite(hp_max)) or hp_max <= 0.0:
                hp = hp_max = None
            elif hp < 0.0 or hp > hp_max * 1.5:
                hp = hp_max = None
            lifetime = lifetime_raw[0]
            dead_state = 7 <= lifetime <= 9
            alive = not dead_state and (hp is None or hp > 0.0)

        weight_kg = trophy_score = None
        if requirements.stats:
            stats_raw = field_bytes(offsets["entity_weight"], 8)
            if stats_raw is None:
                return None
            weight, score = struct.unpack(
                "<2f", stats_raw
            )
            if math.isfinite(weight) and 0.0 <= weight < 10_000.0:
                weight_kg = weight
            if math.isfinite(score) and 0.0 <= score < 100_000.0:
                trophy_score = score

        visual_seed = None
        if requirements.fur:
            seed_raw = field_bytes(VISUAL_VARIATION_SEED_OFFSET, 4)
            if seed_raw is None:
                return None
            visual_seed = struct.unpack("<I", seed_raw)[0]

        distance = math.dist(camera, pos)
        grade = (
            grade_for(info.key, sex, weight_kg, trophy_score)
            if requirements.stats and info is not None
            else "无"
        )
        if (
            requirements.stats
            and info is not None
            and visual_seed is not None
            and weight_kg is not None
        ):
            try:
                antler = score_antler(
                    info.key,
                    sex,
                    weight_kg,
                    visual_seed,
                    great_one=grade == "珍禽异兽",
                )
            except (OSError, ValueError):
                antler = None
            if antler is not None:
                trophy_score = antler
                grade = grade_for(info.key, sex, weight_kg, trophy_score)
        return Animal(
            address=pointer,
            name=info.name if info is not None else "",
            sex=sex,
            is_bird=info.is_bird if info is not None else False,
            position=pos,
            distance=distance,
            hp=hp,
            hp_max=hp_max,
            alive=alive,
            species_key=info.key if info is not None else "",
            weight_kg=weight_kg,
            trophy_score=trophy_score,
            grade=grade,
            hunt_class=info.hunt_class if info is not None else None,
            visual_seed=visual_seed,
            name_hash=info.name_hash if info is not None else None,
            data_source=AnimalDataSource.MEMORY,
        )
    except (ReadError, struct.error, ValueError):
        return None


def _refresh_dynamic_animal(
    pm: ProcessMemory,
    pointer: int,
    cached: Animal,
    camera: tuple[float, float, float],
    offsets: dict,
    requirements: ReadRequirements,
    entity_batches: list[tuple[int, int]],
) -> Animal | None:
    try:
        blocks: list[tuple[int, bytes]] = []
        for start, end in entity_batches:
            raw = pm.try_read(pointer + start, end - start)
            if raw is None or len(raw) != end - start:
                return None
            blocks.append((start, raw))

        def field_bytes(address: int, size: int) -> bytes | None:
            for start, raw in blocks:
                offset = address - start
                if 0 <= offset and offset + size <= len(raw):
                    return raw[offset : offset + size]
            return None

        anchor_raw = field_bytes(offsets["entity_anchor_link"], 8)
        if anchor_raw is None:
            return None
        owner = struct.unpack("<Q", anchor_raw)[0]
        if not is_user_ptr(owner):
            return None
        pos_raw = pm.try_read(owner + offsets["entity_anchor_rva"], 12)
        if pos_raw is None or len(pos_raw) != 12:
            return None
        pos = struct.unpack("<3f", pos_raw)
        if not valid_position(pos):
            return None

        hp = cached.hp
        hp_max = cached.hp_max
        alive = cached.alive
        if requirements.vitals:
            hp_raw = field_bytes(offsets["entity_hp_max"], 8)
            lifetime_raw = field_bytes(offsets["entity_lifecycle"], 1)
            if hp_raw is None or lifetime_raw is None:
                return None
            hp_max, hp = struct.unpack("<2f", hp_raw)
            if not (math.isfinite(hp) and math.isfinite(hp_max)) or hp_max <= 0.0:
                hp = hp_max = None
            elif hp < 0.0 or hp > hp_max * 1.5:
                hp = hp_max = None
            lifetime = lifetime_raw[0]
            alive = not (7 <= lifetime <= 9) and (hp is None or hp > 0.0)
        return replace(
            cached,
            position=pos,
            distance=math.dist(camera, pos),
            hp=hp,
            hp_max=hp_max,
            alive=alive,
        )
    except (ReadError, struct.error, ValueError):
        return None


def _projection_from_scales(kx: float, ky: float) -> list[list[float]]:
    return [
        [kx, 0.0, 0.0, 0.0],
        [0.0, ky, 0.0, 0.0],
        [0.0, 0.0, -1.0, -1.0],
        [0.0, 0.0, -1.0, 0.0],
    ]


def _read_projection_scales(pm: ProcessMemory, offsets: dict) -> tuple[float, float] | None:
    proj_rva = offsets.get("proj_rva")
    if not proj_rva:
        return None
    raw = pm.try_read(pm.base + proj_rva, 64)
    if raw is None or len(raw) < 24:
        return None
    p = struct.unpack("<16f", raw)
    kx, ky = p[0], p[5]
    if not (math.isfinite(kx) and math.isfinite(ky)):
        return None
    if not (0.05 < kx < 200.0 and 0.05 < ky < 200.0):
        return None
    ratio = kx / ky
    if not (0.12 <= ratio <= 1.05):
        return None
    return kx, ky


def _transpose_column_major(values: tuple[float, ...]) -> tuple[float, ...]:
    return tuple(values[col * 4 + row] for row in range(4) for col in range(4))


def _effective_scales(matrix: tuple[float, ...]) -> tuple[float, float]:
    """Recover horizontal and vertical focal scales from a row-layout matrix."""
    kx = math.sqrt(sum(matrix[index] * matrix[index] for index in range(3)))
    ky = math.sqrt(sum(matrix[4 + index] * matrix[4 + index] for index in range(3)))
    return kx, ky


def _validate_full_matrix(
    matrix: tuple[float, ...],
) -> tuple[tuple[float, ...], float, float] | None:
    if len(matrix) != 16 or not all(math.isfinite(value) for value in matrix):
        return None
    if max(abs(value) for value in matrix) > 1e9 or all(abs(value) < 1e-12 for value in matrix):
        return None
    w_length = math.sqrt(sum(matrix[index] * matrix[index] for index in range(12, 15)))
    if not math.isfinite(w_length) or abs(w_length - 1.0) > 0.08:
        return None
    kx, ky = _effective_scales(matrix)
    if not (0.05 < kx < 200.0 and 0.05 < ky < 200.0):
        return None
    ratio = kx / ky
    if not (0.12 <= ratio <= 1.05):
        return None
    return matrix, kx, ky


def _read_view_projection_product(
    pm: ProcessMemory, offsets: dict
) -> tuple[tuple[float, ...], float, float] | None:
    view_rva = offsets.get("view_rva")
    proj_rva = offsets.get("proj_rva")
    if not view_rva or not proj_rva:
        return None
    view_raw = pm.try_read(pm.base + view_rva, 64)
    proj_raw = pm.try_read(pm.base + proj_rva, 64)
    if view_raw is None or proj_raw is None or len(view_raw) < 64 or len(proj_raw) < 64:
        return None
    view = struct.unpack("<16f", view_raw)
    projection = struct.unpack("<16f", proj_raw)
    if not all(math.isfinite(v) for v in (*view, *projection)):
        return None
    raw = tuple(
        sum(view[row * 4 + k] * projection[k * 4 + column] for k in range(4))
        for row in range(4)
        for column in range(4)
    )
    return _validate_full_matrix(_transpose_column_major(raw))


def _read_full_view_projection(
    pm: ProcessMemory, offsets: dict
) -> tuple[tuple[float, ...], float, float] | None:
    viewproj_rva = offsets.get("viewproj_rva")
    if viewproj_rva:
        raw = pm.try_read(pm.base + viewproj_rva, 64)
        if raw is not None and len(raw) >= 64:
            values = struct.unpack("<16f", raw)
            if all(math.isfinite(value) for value in values):
                layouts = ("row", "col") if offsets.get("matrix_layout") == "row" else ("col", "row")
                for layout in layouts:
                    matrix = _transpose_column_major(values) if layout == "col" else values
                    validated = _validate_full_matrix(matrix)
                    if validated is not None:
                        return validated
    return _read_view_projection_product(pm, offsets)


def _basis_from_view_projection(
    matrix: tuple[float, ...],
) -> tuple[tuple[float, float, float], tuple[float, float, float]] | None:
    kx, ky = _effective_scales(matrix)
    if kx <= 0.0 or ky <= 0.0:
        return None
    right = (matrix[0] / kx, matrix[1] / kx, matrix[2] / kx)
    forward = (matrix[8], matrix[9], matrix[10])
    length = math.sqrt(sum(value * value for value in forward))
    if not math.isfinite(length) or length <= 1e-6:
        return None
    forward = (forward[0] / length, forward[1] / length, forward[2] / length)
    return forward, right


def _manual_scales(fov_degrees: float, aspect: float) -> tuple[float, float]:
    fov = max(15.0, min(140.0, float(fov_degrees)))
    aspect = max(0.25, min(4.0, float(aspect))) if math.isfinite(aspect) else DEFAULT_ASPECT
    ky = 1.0 / math.tan(math.radians(fov) * 0.5)
    return ky / aspect, ky


class _FrameReadCache:
    """Read each projection global at most once during one snapshot."""

    def __init__(self, pm: ProcessMemory) -> None:
        self._pm = pm
        self.base = pm.base
        self._cache: dict[tuple[int, int], bytes | None] = {}

    def store(self, address: int, size: int, data: bytes) -> None:
        self._cache[(address, size)] = data

    def try_read(self, address: int, size: int):
        key = (address, size)
        if key not in self._cache:
            self._cache[key] = self._pm.try_read(address, size)
        return self._cache[key]

    def read(self, address: int, size: int) -> bytes:
        data = self.try_read(address, size)
        if data is None:
            raise ReadError(f"读取失败：{address:#x} + {size:#x}")
        return data

    def f32(self, address: int, count: int = 1) -> tuple[float, ...]:
        return struct.unpack(f"<{count}f", self.read(address, count * 4))


def _preload_projection_globals(
    pm: ProcessMemory, offsets: dict, frame_pm: _FrameReadCache
) -> None:
    specs = []
    for key, size in (
        ("camera_rva", 12),
        ("view_rva", 64),
        ("proj_rva", 64),
        ("viewproj_rva", 64),
    ):
        rva = offsets.get(key)
        if rva:
            specs.append((int(rva), size))
    if len(specs) < 2:
        return
    start = min(rva for rva, _size in specs)
    end = max(rva + size for rva, size in specs)
    if end - start > 0x1000:
        return
    raw = pm.try_read(pm.base + start, end - start)
    if raw is None or len(raw) != end - start:
        return
    for rva, size in specs:
        offset = rva - start
        frame_pm.store(pm.base + rva, size, raw[offset : offset + size])


def _compose_view_projection(
    pm: ProcessMemory,
    offsets: dict,
    auto_fov: bool,
    manual_fov: float,
    aspect: float,
) -> tuple[tuple[float, ...] | None, str, float, float, str, bool, float]:
    manual_kx, manual_ky = _manual_scales(manual_fov, aspect)
    live_full = _read_full_view_projection(pm, offsets)
    scoped = False
    zoom_ratio = 1.0
    if live_full is not None:
        live_matrix, live_kx, live_ky = live_full
        zoom_ratio = live_ky
        scoped = zoom_ratio > SCOPE_KY_THRESHOLD
        if auto_fov:
            _LAST_FRAME.update(
                matrix=live_matrix,
                proj_x=live_kx,
                proj_y=live_ky,
                fov_source="live",
            )
            return live_matrix, "row", live_kx, live_ky, "live", scoped, zoom_ratio

    view_matrix = _camera_view(pm, offsets)
    if view_matrix is None:
        cached_view = _LAST_FRAME.get("view")
        if not isinstance(cached_view, list):
            return None, "row", 0.0, 0.0, "", False, 1.0
        view_matrix = cached_view

    kx, ky = manual_kx, manual_ky
    source = "fallback" if auto_fov else "manual"
    proj = _projection_from_scales(kx, ky)
    out: list[float] = []
    for r in range(4):
        for c in range(4):
            out.append(sum(proj[r][k] * view_matrix[k][c] for k in range(4)))
    matrix = tuple(out)
    _LAST_FRAME.update(
        matrix=matrix,
        view=view_matrix,
        proj_x=kx,
        proj_y=ky,
        fov_source=source,
    )
    return matrix, "row", kx, ky, source, scoped, zoom_ratio


def _camera_view(pm: ProcessMemory, offsets: dict) -> list[list[float]] | None:
    basis = _camera_basis(pm, offsets)
    if basis is None:
        return None
    rotation, translation = basis
    return [
        [rotation[0][0], rotation[0][1], rotation[0][2], translation[0]],
        [rotation[1][0], rotation[1][1], rotation[1][2], translation[1]],
        [rotation[2][0], rotation[2][1], rotation[2][2], translation[2]],
        [0.0, 0.0, 0.0, 1.0],
    ]


def _camera_basis(
    pm: ProcessMemory, offsets: dict
) -> tuple[list[list[float]], list[float]] | None:
    """Return (rotation rows, translation) of the engine view matrix."""
    view_rva = offsets.get("view_rva")
    if not view_rva:
        return None
    raw = pm.try_read(pm.base + view_rva, 64)
    if raw is None:
        return None
    v = struct.unpack("<16f", raw)
    # The matrix is stored column-major; its rows are (right, up, back).
    right = [v[0], v[4], v[8]]
    up = [v[1], v[5], v[9]]
    back = [v[2], v[6], v[10]]
    rotation = [right, up, back]
    norms = [math.sqrt(sum(x * x for x in row)) for row in rotation]
    if any(abs(n - 1.0) > 0.02 for n in norms):
        return None
    camera_rva = offsets.get("camera_rva")
    translation = [v[12], v[13], v[14]]
    if camera_rva:
        eye_raw = pm.try_read(pm.base + camera_rva, 12)
        if eye_raw is not None:
            eye = struct.unpack("<3f", eye_raw)
            translation = [
                -sum(rotation[r][k] * eye[k] for k in range(3)) for r in range(3)
            ]
    return rotation, translation


def _prune_new_failures(
    failed: dict[int, float],
    pointer_set: set[int],
    known: dict[int, Animal],
    now: float,
) -> None:
    stale = [
        pointer
        for pointer, failed_at in failed.items()
        if pointer not in pointer_set
        or pointer in known
        or now - float(failed_at) >= NEW_ANIMAL_RETRY_SECONDS
    ]
    for pointer in stale:
        failed.pop(pointer, None)


def read_snapshot(
    pm: ProcessMemory,
    offsets: dict,
    max_distance: float,
    only_alive: bool,
    show_birds: bool,
    *,
    auto_fov: bool = True,
    manual_fov: float = 60.0,
    aspect: float = DEFAULT_ASPECT,
    animal_realtime_limit: int = REALTIME_LIMIT,
    animal_warm_limit: int = WARM_LIMIT,
    bird_realtime_limit: int = REALTIME_LIMIT,
    bird_warm_limit: int = WARM_LIMIT,
    cache: dict | None = None,
    requirements: ReadRequirements | None = None,
) -> Snapshot | None:
    requirements = (requirements or ReadRequirements()).with_dependencies()
    requirements = replace(
        requirements,
        species=requirements.species or (not show_birds),
        vitals=requirements.vitals or only_alive,
    )
    entity_batches = _entity_field_ranges(requirements, offsets)
    dynamic_batches = _entity_field_ranges(
        replace(
            requirements,
            species=False,
            sex=False,
            stats=False,
            fur=False,
        ),
        offsets,
    )
    try:
        world = pm.u64(pm.base + offsets["world_rva"])
        if not is_user_ptr(world):
            return None
        manager = pm.u64(world + offsets["world_manager"])
        if not is_user_ptr(manager):
            return None
        _begin, _end, pointers = _read_vector(pm, manager, offsets)
    except (ReadError, struct.error):
        return None

    frame_pm = _FrameReadCache(pm)
    _preload_projection_globals(pm, offsets, frame_pm)
    camera_raw = frame_pm.try_read(pm.base + offsets["camera_rva"], 12)
    if camera_raw is None or len(camera_raw) != 12:
        return None
    camera = struct.unpack("<3f", camera_raw)
    if not valid_position(camera):
        return None

    if not math.isfinite(aspect) or aspect <= 0.0:
        aspect = DEFAULT_ASPECT
    matrix, layout, kx, ky, source, scoped, zoom_ratio = _compose_view_projection(
        frame_pm,
        offsets,
        auto_fov,
        manual_fov,
        aspect,
    )
    if matrix is None:
        return None
    if not all(math.isfinite(v) for v in matrix) or max(abs(v) for v in matrix) > 1e9:
        return None
    if all(abs(v) < 1e-12 for v in matrix):
        return None

    animals: list[Animal] = []
    if cache is None:
        for pointer in pointers:
            animal = _parse_animal(
                pm,
                pointer,
                camera,
                offsets=offsets,
                requirements=requirements,
                entity_batches=entity_batches,
            )
            if animal is None:
                continue
            if animal.distance > max_distance or animal.distance < 0.0:
                continue
            if only_alive and not animal.alive:
                continue
            if not show_birds and animal.is_bird:
                continue
            animals.append(animal)
    else:
        if cache.get("world") not in (None, world):
            cache.clear()
        cache["world"] = world
        frame_index = int(cache.get("frame", 0)) + 1
        cache["frame"] = frame_index
        species_cache = cache.setdefault("species", {})
        known: dict[int, Animal] = cache.setdefault("animals", {})
        masks: dict[int, int] = cache.setdefault("masks", {})
        need_mask = requirements.mask
        if cache.get("requirements") != requirements:
            for pointer in list(masks):
                masks[pointer] &= need_mask
            cache["requirements"] = requirements
        cached_known = {
            pointer: known[pointer] for pointer in pointers if pointer in known
        }
        scans = []
        for pointer in pointers:
            cached = cached_known.get(pointer)
            if cached is None:
                continue
            cached_mask = masks.get(pointer, 0)
            if not show_birds and (cached_mask & REQUIRE_SPECIES) and cached.is_bird:
                continue
            if only_alive and (cached_mask & REQUIRE_VITALS) and not cached.alive:
                continue
            pos = cached.position
            scans.append(
                (
                    pointer,
                    pos,
                    math.dist(camera, pos),
                    _screen_distance(matrix, pos, layout),
                    cached,
                    cached.is_bird,
                    cached_mask,
                )
            )
        previous_hot = set(cache.get("hot", ()))
        previous_warm = set(cache.get("warm", ()))
        selected: list[tuple] = []
        warm_entries: list[tuple] = []
        hot_ids: set[int] = set()
        warm_ids: set[int] = set()
        for bird_flag, realtime_limit, warm_limit in (
            (False, animal_realtime_limit, animal_warm_limit),
            (True, bird_realtime_limit, bird_warm_limit),
        ):
            group = [item for item in scans if item[5] is bird_flag]
            in_view = [item for item in group if item[3] is not None]
            in_view.sort(key=lambda item: (item[3], item[2], item[0]))
            hot: list[tuple] = []
            limit = max(0, int(realtime_limit))
            for rank, item in enumerate(in_view):
                if len(hot) >= limit:
                    break
                if item[0] in previous_hot and rank < limit + 8:
                    hot.append(item)
            chosen = {item[0] for item in hot}
            for item in in_view:
                if len(hot) >= limit:
                    break
                if item[0] not in chosen:
                    hot.append(item)
                    chosen.add(item[0])
            rest = [item for item in group if item[0] not in chosen]
            visible_rest = sorted(
                [item for item in rest if item[3] is not None],
                key=lambda item: (item[3], item[2], item[0]),
            )
            hidden_rest = sorted(
                [item for item in rest if item[3] is None],
                key=lambda item: (item[2], item[0]),
            )
            preferred = visible_rest + hidden_rest
            warm_limit = max(0, int(warm_limit))
            warm: list[tuple] = []
            for rank, item in enumerate(preferred):
                if len(warm) >= warm_limit:
                    break
                if item[0] in previous_warm and rank < warm_limit + 8:
                    warm.append(item)
            selected_warm = {item[0] for item in warm}
            for item in preferred:
                if len(warm) >= warm_limit:
                    break
                if item[0] not in selected_warm:
                    warm.append(item)
                    selected_warm.add(item[0])
            selected.extend(hot)
            selected.extend(warm)
            warm_entries.extend(warm)
            hot_ids.update(chosen)
            warm_ids.update(selected_warm)
        scheduled: set[int] = set()
        if warm_entries:
            credit = (
                float(cache.get("warm_credit", 0.0))
                + len(warm_entries) / WARM_REFRESH_FRAMES
            )
            budget = min(int(credit), len(warm_entries))
            if budget:
                cursor = int(cache.get("warm_cursor", 0)) % len(warm_entries)
                for offset in range(budget):
                    scheduled.add(
                        warm_entries[(cursor + offset) % len(warm_entries)][0]
                    )
                cache["warm_cursor"] = (cursor + budget) % len(warm_entries)
            cache["warm_credit"] = credit - budget
        else:
            cache["warm_cursor"] = 0
            cache["warm_credit"] = 0.0
        position_entries = [
            item
            for item in warm_entries
            if item[3] is not None
            and 0.0 <= item[2] <= max_distance
            and item[0] not in scheduled
            and (item[6] & need_mask) == need_mask
        ]
        position_scheduled: set[int] = set()
        if position_entries:
            position_credit = (
                float(cache.get("position_credit", 0.0))
                + len(position_entries) / POSITION_REFRESH_FRAMES
            )
            position_budget = min(int(position_credit), len(position_entries))
            if position_budget:
                cursor = int(cache.get("position_cursor", 0)) % len(position_entries)
                for offset in range(position_budget):
                    position_scheduled.add(
                        position_entries[(cursor + offset) % len(position_entries)][0]
                    )
                cache["position_cursor"] = (
                    cursor + position_budget
                ) % len(position_entries)
            cache["position_credit"] = position_credit - position_budget
        else:
            cache["position_cursor"] = 0
            cache["position_credit"] = 0.0
        selected_ids = hot_ids | warm_ids
        cache["hot"] = hot_ids
        cache["warm"] = warm_ids
        next_known: dict[int, Animal] = dict(cached_known)
        for pointer, pos, distance, _center, cached, _is_bird, cached_mask in selected:
            is_hot = pointer in hot_ids
            refresh_warm = pointer in scheduled
            missing = (cached_mask & need_mask) != need_mask
            if missing or refresh_warm:
                animal = _parse_animal(
                    pm,
                    pointer,
                    camera,
                    species_cache,
                    offsets,
                    requirements=requirements,
                    entity_batches=entity_batches,
                )
                if animal is None:
                    continue
                masks[pointer] = need_mask
            elif is_hot:
                if ((frame_index + (pointer >> 4)) % WARM_REFRESH_FRAMES) == 0:
                    animal = _parse_animal(
                        pm,
                        pointer,
                        camera,
                        species_cache,
                        offsets,
                        requirements=requirements,
                        entity_batches=entity_batches,
                    )
                else:
                    animal = _refresh_dynamic_animal(
                        pm,
                        pointer,
                        cached,
                        camera,
                        offsets,
                        requirements,
                        dynamic_batches,
                    )
                if animal is None:
                    continue
                masks[pointer] = need_mask
            elif pointer in position_scheduled:
                pos = _read_anchor_position(pm, pointer, offsets)
                if pos is None:
                    animal = replace(cached, distance=distance)
                else:
                    animal = replace(
                        cached,
                        position=pos,
                        distance=math.dist(camera, pos),
                    )
            else:
                animal = replace(cached, distance=distance)
            next_known[pointer] = animal
            if (masks.get(pointer, 0) & need_mask) != need_mask:
                continue
            if animal.distance > max_distance or animal.distance < 0.0:
                continue
            if only_alive and not animal.alive:
                continue
            if not show_birds and animal.is_bird:
                continue
            animals.append(animal)
        pointer_set = set(pointers)
        failed_new = cache.setdefault("new_failed", {})
        now_new = time.monotonic()
        if failed_new:
            _prune_new_failures(failed_new, pointer_set, known, now_new)
        if pointers:
            unknown = pointer_set.difference(known)
            candidates = []
            if unknown:
                retryable = unknown.difference(failed_new)
                if retryable:
                    candidates = [
                        pointer for pointer in pointers if pointer in retryable
                    ]
            if candidates:
                cursor = int(cache.get("new_cursor", 0)) % len(candidates)
                count = min(NEW_ANIMAL_LIMIT, len(candidates))
                for offset in range(count):
                    pointer = candidates[(cursor + offset) % len(candidates)]
                    animal = _parse_animal(
                        pm,
                        pointer,
                        camera,
                        species_cache,
                        offsets,
                        requirements=requirements,
                        entity_batches=entity_batches,
                    )
                    if animal is None:
                        failed_new[pointer] = now_new
                        continue
                    failed_new.pop(pointer, None)
                    masks[pointer] = need_mask
                    next_known[pointer] = animal
                    if animal.distance > max_distance or animal.distance < 0.0:
                        continue
                    if only_alive and not animal.alive:
                        continue
                    if not show_birds and animal.is_bird:
                        continue
                    animals.append(animal)
                cache["new_cursor"] = (cursor + count) % len(candidates)
            else:
                cache["new_cursor"] = 0
        else:
            cache["new_cursor"] = 0
        cold_candidates = []
        for pointer in pointers:
            if pointer in selected_ids:
                continue
            cached = cached_known.get(pointer)
            if cached is None:
                continue
            cached_mask = masks.get(pointer, 0)
            if not show_birds and (cached_mask & REQUIRE_SPECIES) and cached.is_bird:
                continue
            if only_alive and (cached_mask & REQUIRE_VITALS) and not cached.alive:
                continue
            cold_candidates.append(pointer)
        if cold_candidates:
            budget = max(1, math.ceil(len(cold_candidates) / COLD_REFRESH_FRAMES))
            cursor = int(cache.get("cold_cursor", 0)) % len(cold_candidates)
            for offset in range(min(budget, len(cold_candidates))):
                pointer = cold_candidates[(cursor + offset) % len(cold_candidates)]
                animal = _parse_animal(
                    pm,
                    pointer,
                    camera,
                    species_cache,
                    offsets,
                    requirements=requirements,
                    entity_batches=entity_batches,
                )
                if animal is not None:
                    next_known[pointer] = animal
                    masks[pointer] = need_mask
            cache["cold_cursor"] = (cursor + budget) % len(cold_candidates)
        else:
            cache["cold_cursor"] = 0
        cache["masks"] = {
            pointer: mask for pointer, mask in masks.items() if pointer in next_known
        }
        cache["animals"] = next_known

    animals.sort(key=lambda a: a.distance)
    full_basis = _basis_from_view_projection(matrix) if source == "live" else None
    basis = full_basis or _camera_basis(frame_pm, offsets)
    if full_basis is not None:
        forward, right = full_basis
        _LAST_FRAME["forward"] = forward
        _LAST_FRAME["right"] = right
    elif basis is not None:
        rotation = basis[0]
        forward = (-rotation[2][0], -rotation[2][1], -rotation[2][2])
        right = (rotation[0][0], rotation[0][1], rotation[0][2])
        length = math.sqrt(sum(v * v for v in forward)) or 1.0
        forward = (forward[0] / length, forward[1] / length, forward[2] / length)
        length = math.sqrt(sum(v * v for v in right)) or 1.0
        right = (right[0] / length, right[1] / length, right[2] / length)
        _LAST_FRAME["forward"] = forward
        _LAST_FRAME["right"] = right
    else:
        cached_forward = _LAST_FRAME.get("forward")
        cached_right = _LAST_FRAME.get("right")
        forward = cached_forward if isinstance(cached_forward, tuple) else (0.0, 0.0, -1.0)
        right = cached_right if isinstance(cached_right, tuple) else (1.0, 0.0, 0.0)
    return Snapshot(
        animals=tuple(animals),
        camera=camera,
        matrix=matrix,
        layout=layout,
        world=world,
        manager=manager,
        timestamp=time.time(),
        forward=forward,
        right=right,
        proj_x=kx,
        proj_y=ky,
        fov_source=source,
        scoped=scoped,
        zoom_ratio=zoom_ratio,
    )


def read_snapshot_with_fallback(
    pm: ProcessMemory,
    offsets: dict,
    max_distance: float,
    only_alive: bool,
    show_birds: bool,
    attempts: int = 3,
    *,
    auto_fov: bool = True,
    manual_fov: float = 60.0,
    aspect: float = DEFAULT_ASPECT,
    animal_realtime_limit: int = REALTIME_LIMIT,
    animal_warm_limit: int = WARM_LIMIT,
    bird_realtime_limit: int = REALTIME_LIMIT,
    bird_warm_limit: int = WARM_LIMIT,
    cache: dict | None = None,
    requirements: ReadRequirements | None = None,
) -> Snapshot | None:
    for attempt in range(attempts):
        snapshot = read_snapshot(
            pm,
            offsets,
            max_distance,
            only_alive,
            show_birds,
            auto_fov=auto_fov,
            manual_fov=manual_fov,
            aspect=aspect,
            animal_realtime_limit=animal_realtime_limit,
            animal_warm_limit=animal_warm_limit,
            bird_realtime_limit=bird_realtime_limit,
            bird_warm_limit=bird_warm_limit,
            cache=cache,
            requirements=requirements,
        )
        if snapshot is not None:
            return snapshot
        if attempt + 1 < attempts:
            time.sleep(0.002)
    return None


def iter_probe_names(probe: WorldProbe) -> Iterable[str]:
    return iter(probe.sample)
