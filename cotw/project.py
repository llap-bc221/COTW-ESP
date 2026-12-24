"""World-to-screen projection helpers."""
from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class ScreenPoint:
    x: float
    y: float
    w: float


@dataclass(frozen=True)
class MatrixChoice:
    layout: str
    score: float
    visible: int


def clip_space(matrix: tuple[float, ...] | list[float], pos, layout: str):
    x, y, z = pos
    if layout == "row":
        cx = matrix[0] * x + matrix[1] * y + matrix[2] * z + matrix[3]
        cy = matrix[4] * x + matrix[5] * y + matrix[6] * z + matrix[7]
        cz = matrix[8] * x + matrix[9] * y + matrix[10] * z + matrix[11]
        cw = matrix[12] * x + matrix[13] * y + matrix[14] * z + matrix[15]
    else:
        cx = matrix[0] * x + matrix[4] * y + matrix[8] * z + matrix[12]
        cy = matrix[1] * x + matrix[5] * y + matrix[9] * z + matrix[13]
        cz = matrix[2] * x + matrix[6] * y + matrix[10] * z + matrix[14]
        cw = matrix[3] * x + matrix[7] * y + matrix[11] * z + matrix[15]
    return cx, cy, cz, cw


def project(
    matrix: tuple[float, ...] | list[float],
    pos,
    width: float,
    height: float,
    layout: str = "row",
) -> ScreenPoint | None:
    cx, cy, _cz, cw = clip_space(matrix, pos, layout)
    if not all(math.isfinite(v) for v in (cx, cy, cw)):
        return None
    if cw <= 1e-5:
        return None
    ndc_x, ndc_y = cx / cw, cy / cw
    if not (math.isfinite(ndc_x) and math.isfinite(ndc_y)):
        return None
    return ScreenPoint(
        (ndc_x * 0.5 + 0.5) * width,
        (0.5 - ndc_y * 0.5) * height,
        cw,
    )


def score_layout(
    matrix: tuple[float, ...] | list[float],
    positions,
    width: float,
    height: float,
    layout: str,
) -> MatrixChoice:
    visible = 0
    in_frame = 0
    for pos in positions:
        point = project(matrix, pos, width, height, layout)
        if point is None:
            continue
        visible += 1
        if -0.25 * width <= point.x <= 1.25 * width and -0.25 * height <= point.y <= 1.25 * height:
            in_frame += 1
    score = in_frame * 10.0 + visible
    return MatrixChoice(layout, score, in_frame)


def choose_layout(
    matrix: tuple[float, ...] | list[float],
    positions,
    width: float,
    height: float,
    preferred: str = "row",
) -> MatrixChoice:
    row = score_layout(matrix, positions, width, height, "row")
    col = score_layout(matrix, positions, width, height, "col")
    if row.score == col.score:
        return row if preferred == "row" else col
    return row if row.score > col.score else col


def matrix_plausible(matrix: tuple[float, ...] | list[float]) -> bool:
    if len(matrix) != 16:
        return False
    if not all(math.isfinite(v) for v in matrix):
        return False
    if max(abs(v) for v in matrix) > 1e8:
        return False
    if all(abs(v) < 1e-12 for v in matrix):
        return False
    # A projection matrix must not collapse every world point to zero.
    return abs(matrix[15]) + abs(matrix[11]) + abs(matrix[14]) > 1e-6


def camera_position_maps_to_origin(
    matrix: tuple[float, ...] | list[float], pos, layout: str
) -> bool:
    cx, cy, cz, cw = clip_space(matrix, pos, layout)
    return (
        abs(cx) < 0.05
        and abs(cy) < 0.05
        and abs(cw) < 0.05
    )


def project_orientation(
    camera,
    right,
    up,
    back,
    pos,
    width: float,
    height: float,
    fov_degrees: float = 70.0,
) -> ScreenPoint | None:
    """Fallback for builds where the view-projection matrix is unavailable."""
    rel = (pos[0] - camera[0], pos[1] - camera[1], pos[2] - camera[2])
    forward = (-back[0], -back[1], -back[2])
    depth = rel[0] * forward[0] + rel[1] * forward[1] + rel[2] * forward[2]
    if depth <= 0.05:
        return None
    tan_half = math.tan(math.radians(max(20.0, min(120.0, fov_degrees))) * 0.5)
    aspect = width / max(1.0, height)
    x = (rel[0] * right[0] + rel[1] * right[1] + rel[2] * right[2]) / depth
    y = (rel[0] * up[0] + rel[1] * up[1] + rel[2] * up[2]) / depth
    sx = (x / (tan_half * aspect) * 0.5 + 0.5) * width
    sy = (0.5 - y / tan_half * 0.5) * height
    return ScreenPoint(sx, sy, depth)
