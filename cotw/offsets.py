"""Offset validation with an explicit, user-triggered fallback scan.

The normal path only validates the known addresses.  The larger search is
never started automatically: the user must press "校准当前版本" after the
reserve has loaded.  Everything here uses ReadProcessMemory only.
"""
from __future__ import annotations

import struct
from dataclasses import dataclass

from .config import DEFAULT_OFFSETS
from .project import camera_position_maps_to_origin, matrix_plausible
from .reader import WorldProbe, _compose_view_projection, is_user_ptr, probe_world, valid_position
from .win32 import ProcessMemory, ReadError


class CalibrationError(RuntimeError):
    pass


class NeedsCalibration(CalibrationError):
    """Known addresses are wrong, but no scan was requested."""


@dataclass(frozen=True)
class CalibrationResult:
    offsets: dict
    method: str
    message: str
    probe: WorldProbe | None = None


def _probe_camera(
    pm: ProcessMemory,
    camera_rva: int,
    viewproj_rva: int,
    base_offsets: dict | None = None,
) -> str | None:
    try:
        pos = pm.f32(pm.base + camera_rva, 3)
    except ReadError:
        return None
    if not valid_position(pos):
        return None
    offsets = dict(base_offsets or DEFAULT_OFFSETS)
    offsets.update(camera_rva=camera_rva, viewproj_rva=viewproj_rva)
    matrix, preferred, _kx, _ky, source, _scoped, _zoom = _compose_view_projection(
        pm, offsets, True, 60.0, 16.0 / 9.0
    )
    if matrix is None or source != "live" or not matrix_plausible(matrix):
        return None
    layouts = [preferred, "col" if preferred == "row" else "row"]
    for layout in layouts:
        if camera_position_maps_to_origin(matrix, pos, layout):
            return layout
    return None


def _read_block(pm: ProcessMemory, start: int, size: int) -> bytes | None:
    if start < pm.base or start + size > pm.base + pm.module_size:
        return None
    try:
        return pm.read(start, size)
    except ReadError:
        return None


def scan_world(
    pm: ProcessMemory, center_rva: int, span: int = 0x30000
) -> tuple[int, WorldProbe] | None:
    """Search a module-data window for a pointer to the animal world."""
    center = pm.base + center_rva
    start = max(pm.base, center - span)
    end = min(pm.base + pm.module_size, center + span)
    block = _read_block(pm, start, end - start)
    if block is None:
        return None

    best: tuple[int, WorldProbe] | None = None
    seen: set[int] = set()
    tested = 0
    for offset in range(0, len(block) - 8 + 1, 8):
        candidate = struct.unpack_from("<Q", block, offset)[0]
        if not is_user_ptr(candidate) or candidate in seen:
            continue
        seen.add(candidate)
        rva = start - pm.base + offset
        probe = probe_world(pm, rva)
        tested += 1
        if probe is None or probe.valid == 0:
            continue
        if best is None or probe.valid > best[1].valid:
            best = (rva, probe)
            if probe.valid >= 4 and abs(rva - center_rva) < 0x4000:
                break
        if tested >= 6000:
            break
    return best


def scan_camera(
    pm: ProcessMemory, center_rva: int, span: int = 0x30000
) -> tuple[int, int, str] | None:
    """Search for a camera position whose nearby matrix maps it to the origin."""
    center = pm.base + center_rva
    start = max(pm.base, center - span)
    end = min(pm.base + pm.module_size, center + span + 0x200)
    block = _read_block(pm, start, end - start)
    if block is None:
        return None

    best: tuple[int, int, str, int] | None = None
    limit = len(block) - 0x180
    for offset in range(0, max(0, limit), 4):
        pos = struct.unpack_from("<3f", block, offset)
        if not valid_position(pos) or (abs(pos[0]) + abs(pos[1]) + abs(pos[2]) < 1e-3):
            continue
        for delta in (0x110, 0x100, 0x108, 0x118, 0x120, 0xF0):
            if offset + delta + 64 > len(block):
                continue
            matrix = struct.unpack_from("<16f", block, offset + delta)
            if not matrix_plausible(matrix):
                continue
            for layout in ("row", "col"):
                if not camera_position_maps_to_origin(matrix, pos, layout):
                    continue
                camera_rva = start - pm.base + offset
                candidate = (camera_rva, camera_rva + delta, layout, abs(camera_rva - center_rva))
                if best is None or candidate[3] < best[3]:
                    best = candidate
                break
            if best is not None and best[3] == abs(start - pm.base + offset - center_rva):
                break
    if best is None:
        return None
    return best[0], best[1], best[2]


def calibrate(
    pm: ProcessMemory,
    allow_scan: bool = False,
    base_offsets: dict | None = None,
) -> CalibrationResult:
    base = dict(DEFAULT_OFFSETS)
    if base_offsets:
        base.update(base_offsets)
    probe = probe_world(pm, base["world_rva"], base)
    layout = _probe_camera(
        pm, base["camera_rva"], base["viewproj_rva"], base
    )
    if probe is not None and probe.valid > 0 and layout is not None:
        offsets = dict(base)
        offsets["matrix_layout"] = layout
        return CalibrationResult(offsets, "known", "已使用内置偏移连接", probe)

    if not allow_scan:
        if probe is None or probe.valid == 0:
            detail = "还没有读到已加载动物。请进入单人保护区并走动几秒。"
        else:
            detail = "动物管理器已读到，但摄像机校验失败。"
        raise NeedsCalibration(
            detail + " 如果已在保护区，请点“校准当前版本”。"
        )

    # Manual calibration path.  This is the only place that performs a wide
    # module-data search, and it runs only after the user presses the button.
    if probe is None or probe.valid == 0:
        world_result = scan_world(pm, DEFAULT_OFFSETS["world_rva"])
        if world_result is None:
            raise CalibrationError(
                "没有找到动物管理器。请确认已进入单人保护区、动物已加载，再重新校准。"
            )
        world_rva, probe = world_result
    else:
        world_rva = DEFAULT_OFFSETS["world_rva"]

    scanned_camera = layout is None
    if layout is None:
        camera_result = scan_camera(pm, DEFAULT_OFFSETS["camera_rva"])
        if camera_result is None:
            camera_result = scan_camera(pm, DEFAULT_OFFSETS["camera_rva"], span=0x80000)
        if camera_result is None:
            raise CalibrationError(
                "动物管理器找到了，但摄像机矩阵校验失败；请退出到主菜单再进一次保护区后重试。"
            )
        camera_rva, viewproj_rva, layout = camera_result
    else:
        camera_rva = DEFAULT_OFFSETS["camera_rva"]
        viewproj_rva = DEFAULT_OFFSETS["viewproj_rva"]

    offsets = dict(base)
    offsets.update(
        world_rva=world_rva,
        camera_rva=camera_rva,
        viewproj_rva=viewproj_rva,
        matrix_layout=layout,
    )
    return CalibrationResult(
        offsets,
        "scan",
        f"校准完成（动物 {probe.valid}/{probe.count}，矩阵 {layout}）",
        probe,
    )
