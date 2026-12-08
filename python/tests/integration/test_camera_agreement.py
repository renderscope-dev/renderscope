"""Real renders: a catalog camera frames the same view in every renderer that places it.

The catalog's standard camera is how RenderScope makes different renderers look
at the same thing.  These tests render a small off-centre cube and compare its
silhouette with the exact pinhole projection of the catalog camera, so a wrong
axis convention, roll, or field-of-view axis moves or resizes it.

They need real renderers, so they skip unless Blender (and, for the
cross-renderer check, Mitsuba 3) is installed, along with an EXR reader to load
what they write.  CI has neither renderer; run them where the renderers are.
"""

from __future__ import annotations

import itertools
import math
import shutil
from typing import TYPE_CHECKING

import numpy as np
import pytest

from renderscope.models.settings import RenderSettings
from renderscope.utils.image_io import load_image

if TYPE_CHECKING:
    from pathlib import Path

    from numpy.typing import NDArray

pytestmark = [
    pytest.mark.integration,
    pytest.mark.requires_renderer,
    pytest.mark.slow,
    pytest.mark.timeout(180),
]

WIDTH, HEIGHT = 160, 90
FOV_Y = 30.0
CAMERA_Z = 5.0
CAMERA = {
    "camera_position": [0.0, 0.0, CAMERA_Z],
    "camera_target": [0.0, 0.0, 0.0],
    "camera_up": [0.0, 1.0, 0.0],
    "camera_fov": FOV_Y,
    "max_bounces": 2,
}

# A unit cube above and to the right of the camera's target (Y-up scene
# coordinates).  Off-centre on both axes so a flipped or rolled camera shows.
CUBE_MIN = (0.0, -0.25, -0.5)
CUBE_MAX = (1.0, 0.75, 0.5)

# 1-based indices into _corners(), whose order is itertools.product over
# (x, y, z) — corner 1 is (min, min, min), corner 8 is (max, max, max).
# Two counter-clockwise (outward-facing) triangles per face.
_CUBE_FACES = (
    (1, 2, 3), (2, 4, 3), (5, 7, 6), (6, 7, 8),  # x = min, x = max
    (1, 5, 2), (2, 5, 6), (3, 4, 7), (4, 8, 7),  # y = min, y = max
    (1, 3, 5), (3, 7, 5), (2, 6, 4), (4, 6, 8),  # z = min, z = max
)  # fmt: skip


def _corners() -> list[tuple[float, float, float]]:
    return [
        (x, y, z)
        for x, y, z in itertools.product(
            (CUBE_MIN[0], CUBE_MAX[0]), (CUBE_MIN[1], CUBE_MAX[1]), (CUBE_MIN[2], CUBE_MAX[2])
        )
    ]


def _write_cube(directory: Path) -> Path:
    """An emissive cube, so its silhouette stands clear of any background."""
    (directory / "cube.mtl").write_text("newmtl glow\nKd 0 0 0\nKe 1 1 1\n", encoding="utf-8")
    lines = ["mtllib cube.mtl", "usemtl glow"]
    lines += [f"v {x} {y} {z}" for x, y, z in _corners()]
    lines += [f"f {a} {b} {c}" for a, b, c in _CUBE_FACES]
    path = directory / "cube.obj"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _expected_bbox() -> tuple[float, float, float, float]:
    """Pinhole projection of the cube: (left, right, top, bottom) in pixels."""
    focal = (HEIGHT / 2) / math.tan(math.radians(FOV_Y) / 2)
    us, vs = [], []
    for x, y, z in _corners():
        depth = CAMERA_Z - z
        us.append(WIDTH / 2 + focal * x / depth)
        vs.append(HEIGHT / 2 - focal * y / depth)
    return min(us), max(us), min(vs), max(vs)


def _silhouette(path: Path) -> NDArray[np.bool_]:
    """Pixels at least half as far from the background as the cube is.

    A relative threshold, because the background is not exactly flat: low
    sample counts leave noise, and Cycles' reconstruction filter shifts the
    outermost pixel ring slightly, which an absolute threshold would count as
    cube and stretch the bounding box to the whole frame.
    """
    try:
        image = load_image(path)
    except ValueError as exc:
        # Being installed is not enough: imageio, for one, reads EXR only with
        # an extra plugin.  Skip only when no backend could read the file.
        if "Cannot load HDR image" in str(exc):
            pytest.skip("No working EXR reader (OpenEXR, imageio's EXR plugin, or OpenCV)")
        raise
    luminance = image[..., :3].mean(axis=-1)
    border = np.concatenate([luminance[0], luminance[-1], luminance[:, 0], luminance[:, -1]])
    difference = np.abs(luminance - np.median(border))
    return difference > 0.5 * difference.max()


def _bbox(mask: NDArray[np.bool_]) -> tuple[float, float, float, float]:
    rows, cols = np.nonzero(mask)
    return float(cols.min()), float(cols.max() + 1), float(rows.min()), float(rows.max() + 1)


def _settings() -> RenderSettings:
    return RenderSettings(width=WIDTH, height=HEIGHT, samples=4, extra=dict(CAMERA))


def _render_cycles(tmp_path: Path) -> NDArray[np.bool_]:
    if shutil.which("blender") is None:
        pytest.skip("Blender is not installed")
    from renderscope.adapters.cycles import CyclesAdapter

    output = tmp_path / "cycles.exr"
    CyclesAdapter().render(_write_cube(tmp_path), output, _settings())
    return _silhouette(output)


def test_cycles_frames_the_catalog_camera_view(tmp_path: Path) -> None:
    """Cycles shows the cube where, and as large as, the catalog camera says it is."""
    mask = _render_cycles(tmp_path)
    assert mask.any(), "the cube is outside the frame: the camera did not rotate with the scene"
    # Antialiased edges can add a pixel on each side.
    assert _bbox(mask) == pytest.approx(_expected_bbox(), abs=2.0)


def test_cycles_and_mitsuba_see_the_same_view(tmp_path: Path) -> None:
    """Two renderers handed the same catalog camera produce the same silhouette."""
    pytest.importorskip("mitsuba")
    from renderscope.adapters.mitsuba import MitsubaAdapter

    cycles = _render_cycles(tmp_path)
    output = tmp_path / "mitsuba.exr"
    MitsubaAdapter().render(tmp_path / "cube.obj", output, _settings())
    mitsuba = _silhouette(output)

    iou = float((cycles & mitsuba).sum() / (cycles | mitsuba).sum())
    assert iou > 0.85, f"silhouettes disagree (IoU {iou:.3f})"
