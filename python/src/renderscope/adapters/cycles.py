"""Blender Cycles renderer adapter.

Blender Cycles runs inside Blender — it cannot be invoked standalone.
This adapter launches Blender in headless mode (``--background``) with
a generated Python render script that configures Cycles, sets resolution
and sample count, and executes the render.

Detection:  ``shutil.which("blender")`` then ``blender --version``
Render:     ``blender [scene.blend] --background --python <script.py>``

Camera placement
----------------
Catalog cameras (``data/scenes/*.json``) are written in the scene's own
coordinates, which are Y-up — the convention of every interchange format the
catalog ships (OBJ, PLY, glTF).  Blender is Z-up, and its importers rotate
Y-up geometry into Blender space with ``(x, y, z) -> (x, -z, y)``.  The camera
has to receive exactly the same rotation as the geometry it is meant to frame,
or it ends up looking at empty space.  :func:`blender_camera` performs that
conversion in plain Python, so it can be tested without Blender, and the
render script pins every importer's axes so the two can never disagree.
"""

from __future__ import annotations

import logging
import math
import re
import shutil
import tempfile
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from renderscope.adapters.base import RendererAdapter
from renderscope.adapters.exceptions import (
    RendererNotFoundError,
    RenderError,
    SceneFormatError,
)
from renderscope.core.runner import RenderResultBuilder, run_subprocess

if TYPE_CHECKING:
    from renderscope.models.benchmark import RenderResult
    from renderscope.models.settings import RenderSettings

logger = logging.getLogger(__name__)

_BINARY_NAMES = ("blender",)

_VERSION_RE = re.compile(r"Blender\s+(\d+\.\d+[\.\d]*)", re.IGNORECASE)

_SUPPORTED_FORMATS = ["blend", "gltf", "glb", "obj", "fbx", "stl", "ply", "abc", "usd"]

_EXT_TO_FORMAT: dict[str, str] = {
    ".blend": "blend",
    ".gltf": "gltf",
    ".glb": "glb",
    ".obj": "obj",
    ".fbx": "fbx",
    ".stl": "stl",
    ".ply": "ply",
    ".abc": "abc",
    ".usd": "usd",
    ".usda": "usd",
    ".usdc": "usd",
    ".usdz": "usd",
}

# Template for the Python script that Blender executes in --background mode.
# All communication with the adapter happens via string-substituted variables
# because Blender's Python is isolated from the system Python.
_RENDER_SCRIPT_TEMPLATE = textwrap.dedent("""\
    # RenderScope — Blender Cycles render script
    # Auto-generated; do not edit.
    import bpy
    import sys
    import os
    import json

    # --- Configuration (injected by adapter) ---
    SCENE_PATH = {scene_path!r}
    OUTPUT_PATH = {output_path!r}
    WIDTH = {width}
    HEIGHT = {height}
    SAMPLES = {samples}
    USE_GPU = {use_gpu}
    IS_BLEND_FILE = {is_blend}
    # Camera and key light, already converted to Blender's Z-up world by the
    # adapter (see renderscope.adapters.cycles.blender_camera).
    CAMERA_MATRIX = {camera_matrix!r}            # None or 4x4 world matrix, row-major
    CAMERA_FOV_Y = {camera_fov_y!r}              # None or vertical field of view, degrees
    CAMERA_CLIP = {camera_clip!r}                # (near, far) clipping distances
    KEY_LIGHT_LOCATION = {key_light_location!r}  # None or [x, y, z]
    KEY_LIGHT_TARGET = {key_light_target!r}      # None or [x, y, z]
    KEY_LIGHT_SIZE = {key_light_size!r}          # area-light size, scene units
    KEY_LIGHT_POWER = {key_light_power!r}        # watts

    # --- Resolve output path to absolute (Blender may change CWD) ---
    OUTPUT_PATH = os.path.abspath(OUTPUT_PATH)

    # --- Import scene if not a .blend file ---
    # Importers whose axes are configurable are pinned to Y-up source data, so
    # every format receives the same (x, y, z) -> (x, -z, y) rotation the
    # adapter applies to the camera.  glTF is Y-up by specification and is
    # always converted this way.
    if not IS_BLEND_FILE:
        ext = os.path.splitext(SCENE_PATH)[1].lower()
        # Clear default scene
        bpy.ops.wm.read_homefile(use_empty=True)
        if ext in ('.gltf', '.glb'):
            bpy.ops.import_scene.gltf(filepath=SCENE_PATH)
        elif ext == '.obj':
            bpy.ops.wm.obj_import(filepath=SCENE_PATH, forward_axis='NEGATIVE_Z', up_axis='Y')
        elif ext == '.fbx':
            bpy.ops.import_scene.fbx(
                filepath=SCENE_PATH, use_manual_orientation=True, axis_forward='-Z', axis_up='Y'
            )
        elif ext == '.stl':
            bpy.ops.wm.stl_import(filepath=SCENE_PATH, forward_axis='NEGATIVE_Z', up_axis='Y')
        elif ext == '.ply':
            bpy.ops.wm.ply_import(filepath=SCENE_PATH, forward_axis='NEGATIVE_Z', up_axis='Y')
        elif ext in ('.usd', '.usda', '.usdc', '.usdz'):
            bpy.ops.wm.usd_import(filepath=SCENE_PATH)
        elif ext == '.abc':
            bpy.ops.wm.alembic_import(filepath=SCENE_PATH)
        else:
            print(f"[RenderScope] Unsupported format: {{ext}}", file=sys.stderr)
            sys.exit(1)

    # --- Ensure camera exists (OBJ/STL/PLY imports lack cameras) ---
    import mathutils
    scene = bpy.context.scene
    if not any(obj.type == 'CAMERA' for obj in bpy.data.objects):
        print("[RenderScope] No camera found, creating one...", file=sys.stderr)
        cam_data = bpy.data.cameras.new("RenderScope_Camera")
        cam_obj = bpy.data.objects.new("RenderScope_Camera", cam_data)
        scene.collection.objects.link(cam_obj)
        scene.camera = cam_obj

        if CAMERA_MATRIX is not None:
            cam_obj.matrix_world = mathutils.Matrix(CAMERA_MATRIX)
            cam_data.clip_start, cam_data.clip_end = CAMERA_CLIP
            if CAMERA_FOV_Y is not None:
                import math
                # The catalog's fov is vertical.  Blender's default sensor fit
                # (AUTO) applies the angle to the wider axis, which would
                # narrow a landscape frame by its aspect ratio.
                cam_data.lens_unit = 'FOV'
                cam_data.sensor_fit = 'VERTICAL'
                cam_data.angle_y = math.radians(CAMERA_FOV_Y)
        else:
            # Fallback: frame all objects
            cam_obj.location = (0, -10, 5)
            cam_obj.rotation_euler = (1.1, 0, 0)
            cam_data.lens = 35

    # Ensure a light exists (imported meshes often have no lights)
    if not any(obj.type == 'LIGHT' for obj in bpy.data.objects):
        print("[RenderScope] No light found, adding studio lighting...", file=sys.stderr)

        # 1. Add a warm environment (soft ambient fill)
        world = bpy.data.worlds.new("RenderScope_World")
        scene.world = world
        world.use_nodes = True
        bg_node = world.node_tree.nodes.get("Background")
        if bg_node:
            bg_node.inputs[0].default_value = (0.95, 0.93, 0.88, 1.0)
            bg_node.inputs[1].default_value = 0.3  # Low strength — fill only

        # 2. Add a key light (area light above and to the side)
        key_data = bpy.data.lights.new("RenderScope_Key", 'AREA')
        key_data.energy = KEY_LIGHT_POWER
        key_data.size = KEY_LIGHT_SIZE
        key_data.color = (1.0, 0.95, 0.9)
        key_obj = bpy.data.objects.new("RenderScope_Key", key_data)
        scene.collection.objects.link(key_obj)

        # Position the key light relative to the camera (computed by the
        # adapter: above and to the right of the camera's target)
        if KEY_LIGHT_LOCATION is not None:
            key_obj.location = KEY_LIGHT_LOCATION
        else:
            key_obj.location = (3, -3, 5)

        # Point key light at scene center
        target_pos = mathutils.Vector(KEY_LIGHT_TARGET) if KEY_LIGHT_TARGET else mathutils.Vector((0, 0, 0))
        direction = target_pos - key_obj.location
        rot_quat = direction.to_track_quat('-Z', 'Y')
        key_obj.rotation_euler = rot_quat.to_euler()

    # --- Configure Cycles ---
    scene.render.engine = 'CYCLES'
    scene.render.resolution_x = WIDTH
    scene.render.resolution_y = HEIGHT
    scene.render.resolution_percentage = 100
    scene.cycles.samples = SAMPLES

    # Output format
    output_ext = os.path.splitext(OUTPUT_PATH)[1].lower()
    if output_ext == '.exr':
        scene.render.image_settings.file_format = 'OPEN_EXR'
        scene.render.image_settings.color_mode = 'RGBA'
        scene.render.image_settings.color_depth = '32'
    elif output_ext == '.png':
        scene.render.image_settings.file_format = 'PNG'
        scene.render.image_settings.color_mode = 'RGBA'
        scene.render.image_settings.color_depth = '16'
    else:
        scene.render.image_settings.file_format = 'PNG'
        scene.render.image_settings.color_mode = 'RGBA'

    scene.render.filepath = OUTPUT_PATH

    # --- GPU configuration ---
    if USE_GPU:
        prefs = bpy.context.preferences.addons.get('cycles')
        if prefs is not None:
            cprefs = prefs.preferences
            # Try backends in priority order
            for device_type in ('OPTIX', 'CUDA', 'HIP', 'ONEAPI'):
                try:
                    cprefs.compute_device_type = device_type
                    cprefs.get_devices()
                    # Enable all available devices of this type
                    found_device = False
                    for device in cprefs.devices:
                        if device.type == device_type:
                            device.use = True
                            found_device = True
                        elif device.type == 'CPU':
                            device.use = False
                    if found_device:
                        scene.cycles.device = 'GPU'
                        print(f"[RenderScope] GPU: {{device_type}}", file=sys.stderr)
                        break
                except Exception:
                    continue
            else:
                # No GPU backend found; fall back to CPU
                scene.cycles.device = 'CPU'
                print("[RenderScope] GPU not available, using CPU", file=sys.stderr)
        else:
            scene.cycles.device = 'CPU'
    else:
        scene.cycles.device = 'CPU'

    # --- Ensure output directory exists ---
    os.makedirs(os.path.dirname(os.path.abspath(OUTPUT_PATH)), exist_ok=True)

    # --- Render ---
    print("[RenderScope] Starting render...", file=sys.stderr)
    bpy.ops.render.render(write_still=False)

    # Save render result to exact output path (avoids Blender's frame
    # number and extension appending that write_still=True does).
    result_img = bpy.data.images.get('Render Result')
    if result_img is not None:
        result_img.save_render(filepath=OUTPUT_PATH, scene=scene)
        print(f"[RenderScope] Saved to: {{OUTPUT_PATH}}", file=sys.stderr)
    else:
        print("[RenderScope] ERROR: No render result image found", file=sys.stderr)
        sys.exit(1)

    print("[RenderScope] Render complete.", file=sys.stderr)
""")

# ANSI escape code pattern for stripping color from Blender output
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


# ---------------------------------------------------------------------------
# Camera placement
# ---------------------------------------------------------------------------

Vec3 = tuple[float, float, float]
Matrix4 = tuple[
    tuple[float, float, float, float],
    tuple[float, float, float, float],
    tuple[float, float, float, float],
    tuple[float, float, float, float],
]

# Mitsuba's perspective-sensor defaults, so a catalog camera clips the same
# geometry in both renderers that place it.  Blender's own defaults (0.1, 1000)
# would cut into small scenes and drop the far end of large ones.
_CLIP_RANGE: tuple[float, float] = (0.01, 10000.0)

# The studio key light, for scenes that bring no lights of their own: above and
# to the right of the camera's target.  The rig was designed for a camera 10
# units from its target (3 up, 2 right, a 3-unit 200 W area light); it is
# scaled with the actual distance so a centimetre-scale scene and a
# metre-scale one receive the same irradiance at the target.  Position and
# size scale linearly with distance, power with its square.
_KEY_LIGHT_REFERENCE_DISTANCE = 10.0
_KEY_LIGHT_UP_OFFSET = 3.0
_KEY_LIGHT_RIGHT_OFFSET = 2.0
_KEY_LIGHT_SIZE = 3.0
_KEY_LIGHT_POWER_W = 200.0

_DEFAULT_UP: Vec3 = (0.0, 1.0, 0.0)


@dataclass(frozen=True)
class BlenderCamera:
    """A catalog camera, and the key light placed relative to it, in Blender's Z-up world."""

    matrix: Matrix4
    """Camera world matrix, row-major."""

    fov_y: float | None
    """Vertical field of view in degrees, or ``None`` to keep Blender's default."""

    key_light_location: Vec3
    key_light_target: Vec3
    key_light_size: float
    key_light_power: float
    """Watts, as Blender's area-light ``energy``."""


def _vec3(value: object, name: str) -> Vec3:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        msg = f"camera {name} must be [x, y, z], got {value!r}"
        raise ValueError(msg)
    try:
        x, y, z = (float(component) for component in value)
    except (TypeError, ValueError):
        msg = f"camera {name} must contain numbers, got {value!r}"
        raise ValueError(msg) from None
    if not all(math.isfinite(component) for component in (x, y, z)):
        msg = f"camera {name} must be finite, got {value!r}"
        raise ValueError(msg)
    return (x, y, z)


def _sub(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def _add(a: Vec3, b: Vec3) -> Vec3:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2])


def _scale(v: Vec3, factor: float) -> Vec3:
    return (v[0] * factor, v[1] * factor, v[2] * factor)


def _cross(a: Vec3, b: Vec3) -> Vec3:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _normalize(v: Vec3, problem: str) -> Vec3:
    length = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])
    if length < 1e-12:
        raise ValueError(problem)
    return _scale(v, 1.0 / length)


def y_up_to_blender(v: Vec3) -> Vec3:
    """Rotate a point or direction from Y-up scene coordinates into Blender's Z-up world.

    This is the rotation Blender's importers apply to Y-up data
    (``forward_axis='NEGATIVE_Z', up_axis='Y'``, and always for glTF): scene
    ``+Y`` becomes Blender ``+Z`` and scene ``-Z`` becomes Blender ``+Y``.
    """
    x, y, z = v
    return (x, -z, y)


def look_at_matrix(position: Vec3, target: Vec3, up: Vec3) -> Matrix4:
    """World matrix for a Blender camera at *position* looking at *target*.

    Blender cameras look down their local ``-Z`` axis with local ``+Y``
    pointing up, so the rotation's columns are (right, true up, -forward).
    *up* need not be perpendicular to the viewing direction; it only chooses
    the camera's roll.

    Raises:
        ValueError: If *position* and *target* coincide, or *up* is parallel
            to the viewing direction (the roll is then undefined).
    """
    forward = _normalize(_sub(target, position), "camera position and look_at coincide")
    right = _normalize(_cross(forward, up), "camera up vector is parallel to its viewing direction")
    true_up = _cross(right, forward)
    return (
        (right[0], true_up[0], -forward[0], position[0]),
        (right[1], true_up[1], -forward[1], position[1]),
        (right[2], true_up[2], -forward[2], position[2]),
        (0.0, 0.0, 0.0, 1.0),
    )


def blender_camera(extra: dict[str, Any]) -> BlenderCamera | None:
    """Translate the catalog camera in ``RenderSettings.extra`` into Blender terms.

    The benchmark runner copies a scene's catalog camera into
    ``camera_position``, ``camera_target``, ``camera_up`` and ``camera_fov``.
    Those are Y-up scene coordinates, and ``camera_fov`` is the *vertical*
    field of view (``schemas/scene.schema.json``).  Everything returned here
    is already rotated into Blender's Z-up world, ready to assign.

    Imported scenes are rotated into that world by the importer.  A ``.blend``
    scene is already in it and normally carries its own camera, so this
    camera is only used for one that lacks one; the catalog describes such a
    scene in the same Y-up terms as its interchange exports, so the same
    conversion applies.

    Returns:
        ``None`` when no camera position and target were supplied.

    Raises:
        ValueError: If the camera is malformed or degenerate.
    """
    raw_position = extra.get("camera_position")
    raw_target = extra.get("camera_target")
    if raw_position is None or raw_target is None:
        return None

    position = _vec3(raw_position, "position")
    target = _vec3(raw_target, "look_at")
    raw_up = extra.get("camera_up")
    up = _DEFAULT_UP if raw_up is None else _vec3(raw_up, "up")

    raw_fov = extra.get("camera_fov")
    fov_y: float | None = None
    if raw_fov is not None:
        msg = f"camera fov must be between 0 and 180 degrees, got {raw_fov!r}"
        try:
            fov_y = float(raw_fov)
        except (TypeError, ValueError):
            raise ValueError(msg) from None
        if not 0.0 < fov_y < 180.0:
            raise ValueError(msg)

    # Validates the camera, and gives the key light's frame in scene terms.
    up_unit = _normalize(up, "camera up vector is zero")
    view = _sub(target, position)
    forward = _normalize(view, "camera position and look_at coincide")
    right = _normalize(
        _cross(forward, up_unit), "camera up vector is parallel to its viewing direction"
    )
    scale = math.hypot(*view) / _KEY_LIGHT_REFERENCE_DISTANCE
    key_light = _add(
        _add(target, _scale(up_unit, _KEY_LIGHT_UP_OFFSET * scale)),
        _scale(right, _KEY_LIGHT_RIGHT_OFFSET * scale),
    )

    return BlenderCamera(
        matrix=look_at_matrix(
            y_up_to_blender(position), y_up_to_blender(target), y_up_to_blender(up)
        ),
        fov_y=fov_y,
        key_light_location=y_up_to_blender(key_light),
        key_light_target=y_up_to_blender(target),
        key_light_size=_KEY_LIGHT_SIZE * scale,
        key_light_power=_KEY_LIGHT_POWER_W * scale * scale,
    )


def build_render_script(
    *,
    scene_path: Path,
    output_path: Path,
    width: int,
    height: int,
    samples: int,
    use_gpu: bool,
    is_blend: bool,
    camera: BlenderCamera | None,
) -> str:
    """Render the Blender-side Python script for one render."""
    return _RENDER_SCRIPT_TEMPLATE.format(
        scene_path=str(scene_path),
        output_path=str(output_path),
        width=width,
        height=height,
        samples=samples,
        use_gpu=use_gpu,
        is_blend=is_blend,
        camera_matrix=None if camera is None else camera.matrix,
        camera_fov_y=None if camera is None else camera.fov_y,
        camera_clip=_CLIP_RANGE,
        key_light_location=None if camera is None else camera.key_light_location,
        key_light_target=None if camera is None else camera.key_light_target,
        key_light_size=_KEY_LIGHT_SIZE if camera is None else camera.key_light_size,
        key_light_power=_KEY_LIGHT_POWER_W if camera is None else camera.key_light_power,
    )


class CyclesAdapter(RendererAdapter):
    """Adapter for Blender Cycles — production path tracer in Blender."""

    @property
    def name(self) -> str:
        return "blender-cycles"

    @property
    def display_name(self) -> str:
        return "Blender Cycles"

    def detect(self) -> str | None:
        """Detect Blender binary and return its version.

        Returns:
            The Blender version string (e.g., ``'4.0.2'``) or ``None``.
        """
        binary = self._find_binary()
        if binary is None:
            return None

        try:
            result = run_subprocess(
                [binary, "--version"],
                timeout=15.0,
            )
        except (FileNotFoundError, Exception):
            logger.debug("Failed to run '%s --version'", binary)
            return None

        output = _ANSI_RE.sub("", f"{result.stdout}\n{result.stderr}")
        match = _VERSION_RE.search(output)
        if match:
            return match.group(1)

        logger.debug("Blender found but version not parsed from: %s", output[:200])
        return "unknown"

    def supported_formats(self) -> list[str]:
        return list(_SUPPORTED_FORMATS)

    def render(
        self,
        scene_path: Path,
        output_path: Path,
        settings: RenderSettings,
    ) -> RenderResult:
        """Render a scene using Blender Cycles in headless mode.

        Generates a temporary Python script, launches Blender with
        ``--background --python``, and captures the result.

        Args:
            scene_path: Path to a scene file (Blend, glTF, OBJ, etc.).
            output_path: Where to save the rendered image.
            settings: Render configuration.

        Returns:
            A ``RenderResult`` with timing and metadata.

        Raises:
            RendererNotFoundError: If Blender is not installed.
            SceneFormatError: If the scene format is unsupported.
            RenderError: If the render fails.
        """
        binary = self._find_binary()
        if binary is None:
            raise RendererNotFoundError(
                self.display_name,
                install_hint="Download from https://www.blender.org/download/",
            )

        # Validate scene format
        ext = scene_path.suffix.lower()
        fmt = _EXT_TO_FORMAT.get(ext)
        if fmt is None:
            raise SceneFormatError(
                self.display_name,
                str(scene_path),
                ext.lstrip("."),
                self.supported_formats(),
            )

        if not scene_path.exists():
            raise RenderError(
                self.display_name,
                f"Scene file not found: {scene_path}",
            )

        is_blend = ext == ".blend"
        samples = settings.samples if settings.samples is not None else 128

        # Ensure output directory exists
        output_path.parent.mkdir(parents=True, exist_ok=True)

        # The catalog camera (passed by BenchmarkRunner in settings.extra),
        # rotated into Blender's world the same way the importer rotates the
        # geometry.
        try:
            camera = blender_camera(settings.extra)
        except ValueError as exc:
            raise RenderError(self.display_name, f"Invalid scene camera: {exc}") from exc

        # Generate the render script
        script_content = build_render_script(
            scene_path=scene_path,
            output_path=output_path,
            width=settings.width,
            height=settings.height,
            samples=samples,
            use_gpu=settings.gpu,
            is_blend=is_blend,
            camera=camera,
        )

        # Write script to temp file (cleaned up in finally)
        script_file = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                suffix=".py",
                prefix="renderscope_cycles_",
                delete=False,
                encoding="utf-8",
            ) as f:
                f.write(script_content)
                script_file = f.name

            # Build Blender command
            cmd: list[str] = [binary]
            if is_blend:
                cmd.append(str(scene_path))
            cmd.extend(["--background", "--python", script_file])

            # Determine timeout
            timeout = (
                settings.time_budget if settings.time_budget else settings.extra.get("timeout")
            )

            # Execute
            result = run_subprocess(cmd, timeout=timeout)

            # Strip ANSI codes from output
            stderr_clean = _ANSI_RE.sub("", result.stderr)

            # Check for render success
            # Blender exit code 0 doesn't guarantee success — verify output
            if result.exit_code != 0:
                raise RenderError(
                    self.display_name,
                    "Non-zero exit code",
                    exit_code=result.exit_code,
                    stderr_output=stderr_clean,
                )

            if not output_path.exists() or output_path.stat().st_size == 0:
                raise RenderError(
                    self.display_name,
                    f"Output file was not created or is empty: {output_path}",
                    stderr_output=stderr_clean,
                )

            # Detect GPU backend from script output
            gpu_backend = "CPU"
            for line in stderr_clean.splitlines():
                if "[RenderScope] GPU:" in line:
                    gpu_backend = line.split("GPU:")[-1].strip()
                    break
                if "GPU not available" in line:
                    gpu_backend = "CPU (fallback)"
                    break

            # Build result
            builder = RenderResultBuilder(
                renderer=self.name,
                scene=scene_path.stem,
                output_path=str(output_path),
                render_time_seconds=result.elapsed_seconds,
                peak_memory_mb=result.peak_memory_mb,
                settings=settings,
                metadata={
                    "binary": binary,
                    "blender_version": self.detect(),
                    "exit_code": result.exit_code,
                    "gpu_backend": gpu_backend,
                    "gpu_enabled": settings.gpu,
                    "samples": samples,
                    "is_blend_file": is_blend,
                },
            )
            return builder.build()

        finally:
            # Clean up temp script
            if script_file is not None:
                try:
                    Path(script_file).unlink(missing_ok=True)
                except OSError:
                    logger.debug("Failed to clean up temp script: %s", script_file)

    def _find_binary(self) -> str | None:
        """Search PATH for the Blender binary.

        Returns:
            The binary name or ``None``.
        """
        for name in _BINARY_NAMES:
            path = shutil.which(name)
            if path is not None:
                logger.debug("Found Blender binary: %s → %s", name, path)
                return name
        return None


def _register() -> None:
    """Register the Cycles adapter with the global registry."""
    from renderscope.core.registry import registry

    registry.register(CyclesAdapter)


_register()
