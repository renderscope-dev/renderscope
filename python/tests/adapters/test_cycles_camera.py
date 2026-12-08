"""Tests for how the Cycles adapter places a catalog camera in Blender's world.

Catalog cameras are Y-up scene coordinates; Blender is Z-up and its importers
rotate Y-up geometry with ``(x, y, z) -> (x, -z, y)``.  These tests pin the
invariant that matters — the camera receives the same rotation as the geometry,
so it sees the same thing — without needing Blender installed.
"""

from __future__ import annotations

import ast
import math
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

import pytest

from renderscope.adapters.cycles import (
    BlenderCamera,
    CyclesAdapter,
    blender_camera,
    build_render_script,
    look_at_matrix,
    y_up_to_blender,
)
from renderscope.adapters.exceptions import RenderError
from renderscope.core.runner import SubprocessResult
from renderscope.models.settings import RenderSettings

if TYPE_CHECKING:
    from renderscope.adapters.cycles import Matrix4, Vec3

pytestmark = pytest.mark.adapters

# The catalog's Stanford Bunny camera — the scene whose Cycles renders came out
# blank before the camera was rotated with the geometry.
BUNNY_CAMERA: dict[str, Any] = {
    "camera_position": [-0.03, 0.1, 0.3],
    "camera_target": [-0.03, 0.1, 0.0],
    "camera_up": [0, 1, 0],
    "camera_fov": 45,
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _column(matrix: Matrix4, index: int) -> Vec3:
    return (matrix[0][index], matrix[1][index], matrix[2][index])


def _dot(a: Vec3, b: Vec3) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _to_camera_space(matrix: Matrix4, point: Vec3) -> Vec3:
    """World point -> camera-local coordinates (x right, y up, -z forward)."""
    offset = (point[0] - matrix[0][3], point[1] - matrix[1][3], point[2] - matrix[2][3])
    return (
        _dot(_column(matrix, 0), offset),
        _dot(_column(matrix, 1), offset),
        _dot(_column(matrix, 2), offset),
    )


def _det3(matrix: Matrix4) -> float:
    (a, b, c), (d, e, f), (g, h, i) = (row[:3] for row in matrix[:3])
    return a * (e * i - f * h) - b * (d * i - f * g) + c * (d * h - e * g)


def _script_constants(script: str) -> dict[str, Any]:
    """Literal module-level assignments in a generated render script."""
    constants: dict[str, Any] = {}
    for node in ast.parse(script).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name):
                try:
                    constants[target.id] = ast.literal_eval(node.value)
                except ValueError:
                    continue
    return constants


# ---------------------------------------------------------------------------
# Axis conversion
# ---------------------------------------------------------------------------


class TestYUpToBlender:
    def test_scene_up_becomes_blender_up(self) -> None:
        assert y_up_to_blender((0.0, 1.0, 0.0)) == (0.0, 0.0, 1.0)

    def test_scene_forward_becomes_blender_forward(self) -> None:
        # -Z is "forward" in Y-up data; Blender's forward is +Y.
        assert y_up_to_blender((0.0, 0.0, -1.0)) == (0.0, 1.0, 0.0)

    def test_x_is_unchanged(self) -> None:
        assert y_up_to_blender((1.0, 0.0, 0.0)) == (1.0, 0.0, 0.0)

    def test_is_a_rotation(self) -> None:
        """A proper rotation: lengths and handedness survive, so cross products do too."""
        basis = [y_up_to_blender(v) for v in ((1.0, 0, 0), (0, 1.0, 0), (0, 0, 1.0))]
        rows = tuple((*b, 0.0) for b in zip(*basis, strict=True))
        matrix = (*rows, (0.0, 0.0, 0.0, 1.0))
        assert _det3(matrix) == pytest.approx(1.0)  # type: ignore[arg-type]
        point = (3.0, -4.0, 12.0)
        assert math.dist((0, 0, 0), y_up_to_blender(point)) == pytest.approx(13.0)


# ---------------------------------------------------------------------------
# Look-at
# ---------------------------------------------------------------------------


class TestLookAtMatrix:
    def test_rotation_is_orthonormal_and_right_handed(self) -> None:
        matrix = look_at_matrix((3.0, -2.0, 5.0), (0.5, 1.0, -1.0), (0.0, 0.0, 1.0))
        columns = [_column(matrix, i) for i in range(3)]
        for i, column in enumerate(columns):
            assert _dot(column, column) == pytest.approx(1.0)
            for other in columns[i + 1 :]:
                assert _dot(column, other) == pytest.approx(0.0, abs=1e-12)
        assert _det3(matrix) == pytest.approx(1.0)
        assert matrix[3] == (0.0, 0.0, 0.0, 1.0)

    def test_translation_is_the_position(self) -> None:
        matrix = look_at_matrix((3.0, -2.0, 5.0), (0.0, 0.0, 0.0), (0.0, 0.0, 1.0))
        assert (matrix[0][3], matrix[1][3], matrix[2][3]) == (3.0, -2.0, 5.0)

    def test_camera_looks_down_its_negative_z_at_the_target(self) -> None:
        target = (0.5, 1.0, -1.0)
        matrix = look_at_matrix((3.0, -2.0, 5.0), target, (0.0, 0.0, 1.0))
        x, y, z = _to_camera_space(matrix, target)
        assert x == pytest.approx(0.0, abs=1e-12)
        assert y == pytest.approx(0.0, abs=1e-12)
        assert z < 0  # in front of the camera

    def test_up_vector_sets_the_roll(self) -> None:
        """A point above the target appears above the image centre, one to the right to its right."""
        position, target = (0.0, -10.0, 0.0), (0.0, 0.0, 0.0)
        matrix = look_at_matrix(position, target, (0.0, 0.0, 1.0))
        _, y_above, _ = _to_camera_space(matrix, (0.0, 0.0, 1.0))
        x_right, _, _ = _to_camera_space(matrix, (1.0, 0.0, 0.0))
        assert y_above > 0
        assert x_right > 0

    def test_up_need_not_be_perpendicular(self) -> None:
        matrix = look_at_matrix((0.0, -10.0, 5.0), (0.0, 0.0, 0.0), (0.0, 0.0, 1.0))
        assert _dot(_column(matrix, 1), (0.0, 0.0, 1.0)) > 0

    def test_coincident_position_and_target_rejected(self) -> None:
        with pytest.raises(ValueError, match="coincide"):
            look_at_matrix((1.0, 2.0, 3.0), (1.0, 2.0, 3.0), (0.0, 0.0, 1.0))

    def test_up_parallel_to_view_rejected(self) -> None:
        with pytest.raises(ValueError, match="parallel"):
            look_at_matrix((0.0, 0.0, 10.0), (0.0, 0.0, 0.0), (0.0, 0.0, 1.0))


# ---------------------------------------------------------------------------
# Catalog camera -> Blender camera
# ---------------------------------------------------------------------------


class TestBlenderCamera:
    def test_no_camera_returns_none(self) -> None:
        assert blender_camera({}) is None
        assert blender_camera({"camera_position": [0, 0, 1]}) is None

    def test_camera_rotates_with_the_geometry(self) -> None:
        """The invariant that was broken: what the camera sees does not depend on the frame.

        Every scene point, rotated into Blender by the importer, must land at
        the same camera-relative position as it had in the scene's own Y-up
        frame under the unrotated camera.
        """
        camera = blender_camera(BUNNY_CAMERA)
        assert camera is not None
        scene_frame = look_at_matrix(
            tuple(BUNNY_CAMERA["camera_position"]),  # type: ignore[arg-type]
            tuple(BUNNY_CAMERA["camera_target"]),  # type: ignore[arg-type]
            (0.0, 1.0, 0.0),
        )
        for point in [(-0.03, 0.1, 0.0), (0.05, 0.15, -0.04), (-0.1, 0.03, 0.06)]:
            in_scene = _to_camera_space(scene_frame, point)
            in_blender = _to_camera_space(camera.matrix, y_up_to_blender(point))
            assert in_blender == pytest.approx(in_scene, abs=1e-12)

    def test_bunny_is_centred_in_front_of_the_camera(self) -> None:
        camera = blender_camera(BUNNY_CAMERA)
        assert camera is not None
        bunny_in_blender = y_up_to_blender((-0.03, 0.1, 0.0))
        x, y, z = _to_camera_space(camera.matrix, bunny_in_blender)
        assert (x, y) == pytest.approx((0.0, 0.0), abs=1e-12)
        assert z == pytest.approx(-0.3)

    def test_unconverted_placement_misses_the_bunny(self) -> None:
        """Documents the old bug: the scene-frame camera does not see Blender-frame geometry.

        Placing the catalog camera at its Y-up coordinates in Blender's world
        leaves the imported bunny outside even the full vertical field of view.
        The angle off the optical axis does not depend on roll, so any valid up
        vector stands in for whatever the old placement produced.
        """
        unconverted = look_at_matrix((-0.03, 0.1, 0.3), (-0.03, 0.1, 0.0), (0.0, 1.0, 0.0))
        x, y, z = _to_camera_space(unconverted, y_up_to_blender((-0.03, 0.1, 0.0)))
        off_axis = math.degrees(math.atan2(math.hypot(x, y), -z))
        assert off_axis > BUNNY_CAMERA["camera_fov"] / 2

    def test_scene_up_is_blender_up(self) -> None:
        camera = blender_camera(BUNNY_CAMERA)
        assert camera is not None
        assert _column(camera.matrix, 1) == pytest.approx((0.0, 0.0, 1.0))

    def test_fov_is_passed_through_as_vertical(self) -> None:
        camera = blender_camera(BUNNY_CAMERA)
        assert camera is not None
        assert camera.fov_y == 45.0

    def test_missing_fov_keeps_blender_default(self) -> None:
        camera = blender_camera({**BUNNY_CAMERA, "camera_fov": None})
        assert camera is not None
        assert camera.fov_y is None

    def test_missing_up_defaults_to_scene_up(self) -> None:
        camera = blender_camera({**BUNNY_CAMERA, "camera_up": None})
        assert camera is not None
        assert _column(camera.matrix, 1) == pytest.approx((0.0, 0.0, 1.0))

    @pytest.mark.parametrize("fov", [0, 180, -10, 200, float("nan"), "wide", [45]])
    def test_invalid_fov_rejected(self, fov: object) -> None:
        with pytest.raises(ValueError, match="fov"):
            blender_camera({**BUNNY_CAMERA, "camera_fov": fov})

    @pytest.mark.parametrize(
        ("field", "value"),
        [
            ("camera_position", [0, 1]),
            ("camera_target", "origin"),
            ("camera_up", [0, "up", 0]),
            ("camera_position", [0, float("nan"), 0]),
        ],
    )
    def test_malformed_vectors_rejected(self, field: str, value: object) -> None:
        with pytest.raises(ValueError, match="camera"):
            blender_camera({**BUNNY_CAMERA, field: value})

    def test_degenerate_cameras_rejected(self) -> None:
        with pytest.raises(ValueError, match="coincide"):
            blender_camera({**BUNNY_CAMERA, "camera_target": BUNNY_CAMERA["camera_position"]})
        with pytest.raises(ValueError, match="parallel"):
            blender_camera({**BUNNY_CAMERA, "camera_up": [0, 0, 1]})
        with pytest.raises(ValueError, match="zero"):
            blender_camera({**BUNNY_CAMERA, "camera_up": [0, 0, 0]})


class TestKeyLight:
    def _camera(self, distance: float) -> BlenderCamera:
        camera = blender_camera(
            {
                "camera_position": [0, 0, distance],
                "camera_target": [0, 0, 0],
                "camera_up": [0, 1, 0],
                "camera_fov": 40,
            }
        )
        assert camera is not None
        return camera

    def test_reference_distance_reproduces_the_original_rig(self) -> None:
        """At 10 units the rig is the one the adapter always used: 3 up, 2 right, 3 wide, 200 W."""
        camera = self._camera(10.0)
        # Camera looks down scene -Z, so its right is scene +X; up is scene +Y.
        assert camera.key_light_location == pytest.approx(y_up_to_blender((2.0, 3.0, 0.0)))
        assert camera.key_light_target == pytest.approx(y_up_to_blender((0.0, 0.0, 0.0)))
        assert camera.key_light_size == pytest.approx(3.0)
        assert camera.key_light_power == pytest.approx(200.0)

    def test_irradiance_at_the_target_is_scale_invariant(self) -> None:
        """A centimetre-scale scene is lit like the same scene in metres."""
        metres, centimetres = self._camera(10.0), self._camera(1000.0)

        def irradiance(camera: BlenderCamera) -> float:
            distance = math.dist(camera.key_light_location, camera.key_light_target)
            return camera.key_light_power / distance**2

        assert irradiance(centimetres) == pytest.approx(irradiance(metres))
        assert centimetres.key_light_size == pytest.approx(100 * metres.key_light_size)

    def test_key_light_is_above_the_target(self) -> None:
        camera = self._camera(10.0)
        # Blender +Z is up.
        assert camera.key_light_location[2] > camera.key_light_target[2]


# ---------------------------------------------------------------------------
# Generated render script
# ---------------------------------------------------------------------------


def _script(camera: BlenderCamera | None, *, is_blend: bool = False) -> str:
    return build_render_script(
        scene_path=Path("/scenes/bunny.obj"),
        output_path=Path("/out/bunny.exr"),
        width=480,
        height=270,
        samples=16,
        use_gpu=False,
        is_blend=is_blend,
        camera=camera,
    )


class TestRenderScript:
    def test_script_compiles_with_and_without_camera(self) -> None:
        compile(_script(blender_camera(BUNNY_CAMERA)), "<render_script>", "exec")
        compile(_script(None, is_blend=True), "<render_script>", "exec")

    def test_script_receives_the_computed_camera(self) -> None:
        camera = blender_camera(BUNNY_CAMERA)
        assert camera is not None
        constants = _script_constants(_script(camera))
        assert constants["CAMERA_MATRIX"] == camera.matrix
        assert constants["CAMERA_FOV_Y"] == 45.0
        assert constants["KEY_LIGHT_LOCATION"] == camera.key_light_location
        assert constants["KEY_LIGHT_TARGET"] == camera.key_light_target
        assert constants["KEY_LIGHT_POWER"] == camera.key_light_power

    def test_no_camera_leaves_placement_to_the_script(self) -> None:
        constants = _script_constants(_script(None))
        assert constants["CAMERA_MATRIX"] is None
        assert constants["KEY_LIGHT_LOCATION"] is None
        assert constants["KEY_LIGHT_POWER"] == 200.0

    def test_fov_is_applied_vertically(self) -> None:
        script = _script(blender_camera(BUNNY_CAMERA))
        assert "cam_data.sensor_fit = 'VERTICAL'" in script
        assert "cam_data.angle_y = math.radians(CAMERA_FOV_Y)" in script

    @pytest.mark.parametrize(
        "importer",
        [
            "bpy.ops.wm.obj_import(filepath=SCENE_PATH, forward_axis='NEGATIVE_Z', up_axis='Y')",
            "bpy.ops.wm.ply_import(filepath=SCENE_PATH, forward_axis='NEGATIVE_Z', up_axis='Y')",
            "bpy.ops.wm.stl_import(filepath=SCENE_PATH, forward_axis='NEGATIVE_Z', up_axis='Y')",
            "use_manual_orientation=True, axis_forward='-Z', axis_up='Y'",
        ],
    )
    def test_importers_are_pinned_to_the_camera_conversion(self, importer: str) -> None:
        """PLY and STL default to no rotation; leaving them so would desynchronise the camera."""
        assert importer in _script(blender_camera(BUNNY_CAMERA))


# ---------------------------------------------------------------------------
# Adapter wiring
# ---------------------------------------------------------------------------


class TestCyclesRenderUsesCatalogCamera:
    def _render(self, tmp_path: Path, extra: dict[str, Any]) -> str:
        scene = tmp_path / "bunny.obj"
        scene.write_text("v 0 0 0\n", encoding="utf-8")
        output = tmp_path / "out.exr"
        captured: dict[str, str] = {}

        def fake_run(cmd: list[str], **_: object) -> SubprocessResult:
            captured["script"] = Path(cmd[cmd.index("--python") + 1]).read_text(encoding="utf-8")
            output.write_bytes(b"exr")
            return SubprocessResult(0, "", "", 1.0, 100.0)

        with (
            patch.object(CyclesAdapter, "_find_binary", return_value="blender"),
            patch.object(CyclesAdapter, "detect", return_value="4.4.3"),
            patch("renderscope.adapters.cycles.run_subprocess", side_effect=fake_run),
        ):
            CyclesAdapter().render(scene, output, RenderSettings(samples=4, extra=extra))
        return captured["script"]

    def test_render_script_carries_the_converted_camera(self, tmp_path: Path) -> None:
        script = self._render(tmp_path, dict(BUNNY_CAMERA))
        camera = blender_camera(BUNNY_CAMERA)
        assert camera is not None
        assert _script_constants(script)["CAMERA_MATRIX"] == camera.matrix

    def test_invalid_camera_fails_before_launching_blender(self, tmp_path: Path) -> None:
        bad = {**BUNNY_CAMERA, "camera_target": BUNNY_CAMERA["camera_position"]}
        with pytest.raises(RenderError, match="Invalid scene camera"):
            self._render(tmp_path, bad)
