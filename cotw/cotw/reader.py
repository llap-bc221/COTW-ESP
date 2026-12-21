"""Structured, read-only reader for the COTW animal manager."""
from __future__ import annotations

import math
import struct
import time
from dataclasses import dataclass, field, replace
from typing import Iterable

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
WARM_REFRESH_FRAMES = 20

# Keep the last valid view/projection across mid-frame reads so a single torn
# frame cannot collapse every marker into the centre of the screen.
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
    anchor_position: tuple[float, float, float] | None = None
    foot_position: tuple[float, float, float] | None = None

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


def _frame_stamp(
    pm: ProcessMemory, offsets: dict, *, auto_fov: bool
) -> tuple[bytes | None, bytes | None, bytes | None, bytes] | None:
    """记录用于拒绝跨帧混合数据的投影相关缓冲区。"""
    camera_rva = offsets.get("camera_rva")
    if not camera_rva:
        return None
    camera = pm.try_read(pm.base + camera_rva, 12)
    if camera is None or len(camera) != 12:
        return None
    view_rva = offsets.get("view_rva")
    view = pm.try_read(pm.base + view_rva, 64) if view_rva else None
    viewproj = None
    viewproj_rva = offsets.get("viewproj_rva")
    if auto_fov and viewproj_rva:
        viewproj = pm.try_read(pm.base + viewproj_rva, 64)
    projection = None
    proj_rva = offsets.get("proj_rva")
    if auto_fov and proj_rva:
        projection = pm.try_read(pm.base + proj_rva, 64)
    return viewproj, view, projection, camera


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
            pos = pm.f32(pointer + offsets["entity_position"], 3)
            if not valid_position(pos):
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


def _parse_animal(
    pm: ProcessMemory,
    pointer: int,
    camera: tuple[float, float, float],
    species_cache: dict | None = None,
    offsets: dict | None = None,
) -> Animal | None:
    offsets = offsets or DEFAULT_OFFSETS
    try:
        pos = pm.f32(pointer + offsets["entity_position"], 3)
        if not valid_position(pos):
            return None
        species = pm.read(pointer + offsets["entity_species"], 8)
        species_ptr = struct.unpack("<Q", species)[0]
        if not is_user_ptr(species_ptr):
            return None
        info = _read_species_info(
            pm, species_ptr, species_cache, offsets, allow_path_name=False
        )
        if info is None:
            return None
        if not info.name:
            return None

        sex = info.sex
        flags_raw = pm.try_read(pointer + offsets["entity_flags"], 4)
        if flags_raw is not None and len(flags_raw) == 4:
            flags = struct.unpack("<I", flags_raw)[0]
            if flags & 3 == 2:
                sex = "♀"
            elif sex is None and (flags & 3) in (0, 1):
                sex = "♂"

        hp_max, hp = struct.unpack(
            "<2f",
            pm.read(pointer + offsets["entity_hp_max"], 8),
        )
        if not (math.isfinite(hp) and math.isfinite(hp_max)) or hp_max <= 0.0:
            hp = hp_max = None
        elif hp < 0.0 or hp > hp_max * 1.5:
            hp = hp_max = None

        weight_kg = trophy_score = None
        stats_raw = pm.try_read(pointer + offsets["entity_weight"], 8)
        if stats_raw is not None and len(stats_raw) == 8:
            weight, score = struct.unpack("<2f", stats_raw)
            if math.isfinite(weight) and 0.0 <= weight < 10_000.0:
                weight_kg = weight
            if math.isfinite(score) and 0.0 <= score < 100_000.0:
                trophy_score = score

        lifetime = pm.read(pointer + offsets["entity_lifecycle"], 1)[0]
        dead_state = 7 <= lifetime <= 9
        alive = not dead_state and (hp is None or hp > 0.0)

        distance = math.dist(camera, pos)
        anchor = None
        foot = None
        owner = pm.try_u64(pointer + offsets["entity_anchor_link"])
        raw_anchor = (
            pm.try_read(owner + offsets["entity_anchor_rva"], 12)
            if owner is not None and is_user_ptr(owner)
            else None
        )
        if raw_anchor is not None and len(raw_anchor) == 12:
            candidate = struct.unpack("<3f", raw_anchor)
            vertical_ok = (
                not alive
                or info.is_bird
                or abs(candidate[1] - pos[1]) < 20.0
            )
            if (
                all(math.isfinite(v) for v in candidate)
                and abs(candidate[0] - pos[0]) < 3.0
                and abs(candidate[2] - pos[2]) < 3.0
                and valid_position(candidate)
                and vertical_ok
            ):
                anchor = candidate
        if alive:
            foot_owner = pm.try_u64(pointer + offsets["entity_foot_link"])
            raw_foot = (
                pm.try_read(foot_owner + offsets["entity_foot_rva"], 12)
                if foot_owner is not None and is_user_ptr(foot_owner)
                else None
            )
            if raw_foot is not None and len(raw_foot) == 12:
                candidate = struct.unpack("<3f", raw_foot)
                if (
                    all(math.isfinite(v) for v in candidate)
                    and abs(candidate[0] - pos[0]) < 3.0
                    and abs(candidate[2] - pos[2]) < 3.0
                    and valid_position(candidate)
                    and (info.is_bird or abs(candidate[1] - pos[1]) < 20.0)
                ):
                    foot = candidate
        return Animal(
            address=pointer,
            name=info.name,
            sex=sex,
            is_bird=info.is_bird,
            position=pos,
            distance=distance,
            hp=hp,
            hp_max=hp_max,
            alive=alive,
            species_key=info.key,
            weight_kg=weight_kg,
            trophy_score=trophy_score,
            grade=grade_for(info.key, sex, weight_kg, trophy_score),
            anchor_position=anchor,
            foot_position=foot,
        )
    except (ReadError, struct.error, ValueError):
        return None


def _probe_entity(
    pm: ProcessMemory,
    pointer: int,
    species_cache: dict,
    offsets: dict | None = None,
):
    offsets = offsets or DEFAULT_OFFSETS
    try:
        species_ptr = pm.try_u64(pointer + offsets["entity_species"])
        if species_ptr is None or not is_user_ptr(species_ptr):
            return None
        info = _read_species_info(
            pm, species_ptr, species_cache, offsets, allow_path_name=False
        )
        if info is None:
            return None
        hp_max, hp = struct.unpack("<2f", pm.read(pointer + offsets["entity_hp_max"], 8))
        if not (math.isfinite(hp) and math.isfinite(hp_max)) or hp_max <= 0.0:
            hp = hp_max = None
        elif hp < 0.0 or hp > hp_max * 1.5:
            hp = hp_max = None
        lifetime_raw = pm.try_read(pointer + offsets["entity_lifecycle"], 1)
        dead_state = bool(lifetime_raw and 7 <= lifetime_raw[0] <= 9)
        alive = not dead_state and (hp is None or hp > 0.0)
        return info.is_bird, alive
    except (ReadError, struct.error):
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


def _capture_projection(
    pm: ProcessMemory,
    offsets: dict,
    auto_fov: bool,
    manual_fov: float,
    aspect: float,
):
    for _ in range(4):
        before = _frame_stamp(pm, offsets, auto_fov=auto_fov)
        if before is None:
            continue
        camera_raw = pm.try_read(pm.base + offsets["camera_rva"], 12)
        if camera_raw is None or camera_raw != before[3]:
            continue
        composed = _compose_view_projection(pm, offsets, auto_fov, manual_fov, aspect)
        after = _frame_stamp(pm, offsets, auto_fov=auto_fov)
        if before == after and camera_raw == after[3]:
            return (struct.unpack("<3f", camera_raw),) + composed
    return None


def _view_projection(
    pm: ProcessMemory,
    offsets: dict,
    auto_fov: bool = True,
    manual_fov: float = 60.0,
    aspect: float = DEFAULT_ASPECT,
) -> tuple[tuple[float, ...] | None, str]:
    matrix, layout, _kx, _ky, _source, _scoped, _zoom = _compose_view_projection(
        pm, offsets, auto_fov, manual_fov, aspect
    )
    return matrix, layout


def _read_projection(
    pm: ProcessMemory,
    offsets: dict,
    manual_fov: float = 60.0,
    aspect: float = DEFAULT_ASPECT,
) -> list[list[float]]:
    live = _read_projection_scales(pm, offsets)
    kx, ky = live if live is not None else _manual_scales(manual_fov, aspect)
    return _projection_from_scales(kx, ky)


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


def _find_camera_transform(
    pm: ProcessMemory, offsets: dict
) -> tuple[list[list[float]], tuple[float, float, float]] | None:
    block_rva = offsets.get("camera_block_rva")
    block_size = int(offsets.get("camera_block_size", 0x400))
    if not block_rva:
        return None
    try:
        eye = pm.f32(pm.base + offsets["camera_rva"], 3)
    except ReadError:
        return None
    raw = pm.try_read(pm.base + block_rva, block_size)
    if raw is None:
        return None
    data = struct.unpack(f"<{len(raw) // 4}f", raw)
    for off in range(0, len(data) - 16):
        tx, ty, tz = data[off + 12], data[off + 13], data[off + 14]
        if abs(tx - eye[0]) > 0.5 or abs(ty - eye[1]) > 0.5 or abs(tz - eye[2]) > 0.5:
            continue
        rows = [list(data[off + r * 4: off + r * 4 + 3]) for r in range(3)]
        norms = [math.sqrt(sum(v * v for v in row)) for row in rows]
        if any(abs(n - 1.0) > 0.02 for n in norms):
            continue
        dots = [
            abs(sum(rows[0][k] * rows[1][k] for k in range(3))),
            abs(sum(rows[0][k] * rows[2][k] for k in range(3))),
            abs(sum(rows[1][k] * rows[2][k] for k in range(3))),
        ]
        if max(dots) > 0.02:
            continue
        return rows, (tx, ty, tz)
    return None


def _perspective(fov_degrees: float, horizontal: bool = False, aspect: float = DEFAULT_ASPECT) -> list[list[float]]:
    vertical = float(fov_degrees)
    if horizontal:
        vertical = math.degrees(2.0 * math.atan(math.tan(math.radians(vertical) * 0.5) / aspect))
    return _projection_from_scales(*_manual_scales(vertical, aspect))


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
) -> Snapshot | None:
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

    stamp = _frame_stamp(pm, offsets, auto_fov=auto_fov)
    if stamp is None:
        return None
    camera_raw = pm.try_read(pm.base + offsets["camera_rva"], 12)
    if camera_raw is None or camera_raw != stamp[3]:
        return None
    camera = struct.unpack("<3f", camera_raw)
    if not valid_position(camera):
        return None

    if not math.isfinite(aspect) or aspect <= 0.0:
        aspect = DEFAULT_ASPECT
    matrix, layout, kx, ky, source, scoped, zoom_ratio = _compose_view_projection(
        pm,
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
            animal = _parse_animal(pm, pointer, camera, offsets=offsets)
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
        type_cache: dict[int, tuple[bool, bool]] = cache.setdefault("types", {})
        scans = []
        for pointer in pointers:
            try:
                pos = pm.f32(pointer + offsets["entity_position"], 3)
            except ReadError:
                continue
            if not valid_position(pos):
                continue
            cached = known.get(pointer)
            if cached is not None:
                is_bird, alive = cached.is_bird, cached.alive
            else:
                flags = type_cache.get(pointer)
                if flags is None:
                    flags = _probe_entity(pm, pointer, species_cache, offsets)
                    if flags is None:
                        continue
                    type_cache[pointer] = flags
                is_bird, alive = flags
            if not show_birds and is_bird:
                continue
            if only_alive and not alive:
                continue
            aim = cached.anchor_position if cached and cached.anchor_position else pos
            scans.append((pointer, pos, math.dist(camera, pos), _screen_distance(matrix, aim, layout), cached, is_bird))
        previous_hot = set(cache.get("hot", ()))
        previous_warm = set(cache.get("warm", ()))
        previous_visible = set(cache.get("visible", ()))
        current_visible = {item[0] for item in scans if item[3] is not None}
        newly_visible = current_visible - previous_visible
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
            budget = max(1, math.ceil(len(warm_entries) / WARM_REFRESH_FRAMES))
            cursor = int(cache.get("warm_cursor", 0)) % len(warm_entries)
            for offset in range(min(budget, len(warm_entries))):
                scheduled.add(warm_entries[(cursor + offset) % len(warm_entries)][0])
            cache["warm_cursor"] = (cursor + budget) % len(warm_entries)
        else:
            cache["warm_cursor"] = 0
        cache["hot"] = hot_ids
        cache["warm"] = warm_ids
        cache["visible"] = current_visible
        fresh_cache: dict[int, Animal] = {}
        now = time.monotonic()
        anchor_cache: dict[int, tuple] = cache.setdefault("anchors", {})
        foot_cache: dict[int, tuple] = cache.setdefault("feet", {})
        for pointer, pos, distance, _center, cached, _is_bird in selected:
            is_hot = pointer in hot_ids
            refresh_warm = pointer in scheduled
            if is_hot or cached is None or refresh_warm or pointer in newly_visible:
                animal = _parse_animal(pm, pointer, camera, species_cache, offsets)
                if animal is None:
                    continue
                type_cache[pointer] = (animal.is_bird, animal.alive)
                if animal.alive:
                    anchor_entry = anchor_cache.get(pointer)
                    if animal.anchor_position is not None:
                        anchor_cache[pointer] = (now, animal.position, animal.anchor_position)
                    elif (
                        anchor_entry is not None
                        and now - anchor_entry[0] <= 0.2
                        and math.dist(anchor_entry[1], animal.position) <= 0.5
                    ):
                        animal = replace(animal, anchor_position=anchor_entry[2])
                    else:
                        anchor_cache.pop(pointer, None)
                    foot_entry = foot_cache.get(pointer)
                    if animal.foot_position is not None:
                        foot_cache[pointer] = (now, animal.position, animal.foot_position)
                    elif (
                        foot_entry is not None
                        and now - foot_entry[0] <= 0.2
                        and math.dist(foot_entry[1], animal.position) <= 0.5
                    ):
                        animal = replace(animal, foot_position=foot_entry[2])
                    else:
                        foot_cache.pop(pointer, None)
            else:
                if (
                    cached.alive
                    and (cached.anchor_position is not None or cached.foot_position is not None)
                    and math.dist(cached.position, pos) > 0.5
                ):
                    animal = replace(
                        cached, position=pos, distance=distance, anchor_position=None, foot_position=None
                    )
                else:
                    animal = replace(cached, position=pos, distance=distance)
            fresh_cache[pointer] = animal
            if animal.distance > max_distance or animal.distance < 0.0:
                continue
            if only_alive and not animal.alive:
                continue
            if not show_birds and animal.is_bird:
                continue
            animals.append(animal)
        for pointer, pos, distance, _center, cached, _is_bird in scans:
            if pointer in fresh_cache or cached is None:
                continue
            if (
                cached.alive
                and (cached.anchor_position is not None or cached.foot_position is not None)
                and math.dist(cached.position, pos) > 0.5
            ):
                fresh_cache[pointer] = replace(
                    cached, position=pos, distance=distance, anchor_position=None, foot_position=None
                )
            else:
                fresh_cache[pointer] = replace(cached, position=pos, distance=distance)
        cache["animals"] = fresh_cache
        selected_ids = {item[0] for item in selected}
        for pointer in list(anchor_cache):
            if pointer not in selected_ids:
                del anchor_cache[pointer]
        for pointer in list(foot_cache):
            if pointer not in selected_ids:
                del foot_cache[pointer]

    try:
        world_after = pm.u64(pm.base + offsets["world_rva"])
        _begin_after, _end_after, pointers_after = _read_vector(pm, manager, offsets)
    except (ReadError, struct.error):
        return None
    if world_after != world or pointers_after != pointers:
        return None
    if cache is None:
        stamp_after = _frame_stamp(pm, offsets, auto_fov=auto_fov)
        if stamp_after is None or stamp_after != stamp:
            return None
    else:
        captured = _capture_projection(pm, offsets, auto_fov, manual_fov, aspect)
        if captured is None:
            return None
        camera, matrix, layout, kx, ky, source, scoped, zoom_ratio = captured
        refreshed = []
        for animal in animals:
            animal = replace(animal, distance=math.dist(camera, animal.position))
            if animal.distance > max_distance or animal.distance < 0.0:
                continue
            if only_alive and not animal.alive:
                continue
            if not show_birds and animal.is_bird:
                continue
            refreshed.append(animal)
        animals = refreshed

    animals.sort(key=lambda a: a.distance)
    full_basis = _basis_from_view_projection(matrix) if source == "live" else None
    basis = full_basis or _camera_basis(pm, offsets)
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
        )
        if snapshot is not None:
            return snapshot
        if attempt + 1 < attempts:
            time.sleep(0.002)
    return None


def iter_probe_names(probe: WorldProbe) -> Iterable[str]:
    return iter(probe.sample)
