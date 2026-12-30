#!/usr/bin/env python3
"""Live depth/culling contract for procedural mesh triangle passes.

Also pins the headless mesh-attribute contract: degenerate/empty mesh
attribute textures, mesh-attribute surface classification, and the
deterministic default triangle fixture the backend uploads.
"""

import os
import subprocess
import tempfile
import textwrap
import unittest
try:
    from parity.windowed import run_windowed
except ImportError:  # direct discovery (unittest discover -s parity)
    from windowed import run_windowed
from pathlib import Path

try:
    from parity.godot_floor_noise import without_engine_exit_noise
except ImportError:  # direct discovery (unittest discover -s parity)
    from godot_floor_noise import without_engine_exit_noise


REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))
PROBE = REPO / "parity" / "mesh_pipeline_probe.gd"

# A runner with no display server cannot serve the windowed render at all;
# the failure names the display, not the mesh contract, so skip instead of
# reporting a false regression.
NO_DISPLAY_MARKERS = (
    "all display drivers failed",
    "Unable to create DisplayServer",
    "Can't create the Wayland display server",
    "Could not initialize the Wayland thread",
)


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class MeshPipelineTests(unittest.TestCase):
    def _run_headless(self, script):
        with tempfile.TemporaryDirectory(prefix="nm-godot-mesh-") as tmp:
            script_path = Path(tmp) / "mesh_test.gd"
            script_path.write_text(textwrap.dedent(script))
            return subprocess.run(
                [str(GODOT), "--headless", "--path", str(REPO / "godot"), "--script", str(script_path)],
                capture_output=True,
                text=True,
                timeout=60,
            )

    def test_triangles_use_depth_and_back_face_culling(self):
        result = run_windowed(
            [
                str(GODOT),
                "--path",
                str(REPO / "godot"),
                "--script",
                str(PROBE),
                "--position",
                "5000,5000",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )

        output = result.stdout + result.stderr
        if result.returncode != 0 and any(marker in output for marker in NO_DISPLAY_MARKERS):
            raise unittest.SkipTest("no display server available for the windowed mesh render")
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("MESH_PIPELINE_TEST: PASS", output, output)
        self.assertNotIn("ERROR:", without_engine_exit_noise(output), output)

    def test_degenerate_mesh_inputs_fall_back_to_one_triangle(self):
        result = self._run_headless('''
            extends SceneTree
            const Backend := preload("res://addons/noisemaker/runtime/nm_backend.gd")

            func _init() -> void:
                var backend = Backend.new()
                var cases := [
                    [{}, "unregistered"],
                    [{"mesh": Vector2i(0, 0)}, "zero"],
                    [{"mesh": Vector2i(0, 4)}, "zero-width"],
                    [{"mesh": Vector2i(4, 0)}, "zero-height"],
                    [{"mesh": Vector2i(-2, -3)}, "negative"],
                ]
                for case in cases:
                    backend._tex_dims = case[0]
                    for count in ["auto", "screen", "input"]:
                        var spec := {"drawMode": "triangles", "count": count,
                            "inputs": {"meshPositions": "mesh"}}
                        var actual: int = backend._resolve_count(spec)
                        if actual != 3:
                            print("DEGENERATE_MESH_TEST: ", case[1], " ", count, " expected=3 actual=", actual)
                            quit(1); return
                # A registered non-empty mesh keeps the full vertex count, so the
                # fallback above must not mask real geometry.
                backend._tex_dims = {"mesh": Vector2i(3, 2)}
                if backend._resolve_count({"drawMode": "triangles", "count": "auto",
                        "inputs": {"meshPositions": "mesh"}}) != 6:
                    print("DEGENERATE_MESH_TEST: live mesh count wrong")
                    quit(1); return
                # Without a declared drawMode the mesh path must not invent triangles.
                backend._tex_dims = {}
                if backend._resolve_count({"count": "auto",
                        "inputs": {"meshPositions": "mesh"}}) != 0:
                    print("DEGENERATE_MESH_TEST: non-triangle zero dims not 0")
                    quit(1); return
                if backend._resolve_count({"drawMode": "triangles", "count": -9,
                        "inputs": {}}) != 0:
                    print("DEGENERATE_MESH_TEST: negative literal count not clamped")
                    quit(1); return
                print("DEGENERATE_MESH_TEST: PASS")
                quit(0)
        ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("DEGENERATE_MESH_TEST: PASS", result.stdout)

    def test_mesh_attributes_are_not_simulation_surfaces(self):
        result = self._run_headless('''
            extends SceneTree
            const Backend := preload("res://addons/noisemaker/runtime/nm_backend.gd")

            func _init() -> void:
                var backend = Backend.new()
                # Mesh geometry attributes never hold simulation state (reference
                # Pipeline.simulationTextureKey), for every attribute name.
                for attribute in ["positions", "normals", "uvs"]:
                    var key: String = backend._simulation_texture_key("global_mesh0_" + attribute)
                    if key != "":
                        print("MESH_ATTRIBUTE_TEST: ", attribute, " keyed as ", key)
                        quit(1); return
                var names := ["global_o0", "global_xyz", "global_accum"]
                for name in names:
                    if backend._simulation_texture_key(name) != "global:" + name.trim_prefix("global_"):
                        print("MESH_ATTRIBUTE_TEST: ", name, " lost its state key")
                        quit(1); return
                # Unregistered mesh attributes keep the screen size; only volume
                # surfaces own the 64x4096 atlas.
                var screen := Vector2i(96, 48)
                for attribute in ["positions", "normals", "uvs"]:
                    if backend.default_surface_dims("global_mesh0_" + attribute, screen) != screen:
                        print("MESH_ATTRIBUTE_TEST: ", attribute, " dims drifted")
                        quit(1); return
                if backend.default_surface_dims("global_vol3", screen) != Vector2i(64, 4096):
                    print("MESH_ATTRIBUTE_TEST: volume atlas dims drifted")
                    quit(1); return
                print("MESH_ATTRIBUTE_TEST: PASS")
                quit(0)
        ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("MESH_ATTRIBUTE_TEST: PASS", result.stdout)

    def test_default_mesh_fixture_is_a_deterministic_triangle(self):
        result = self._run_headless('''
            extends SceneTree

            class Device:
                var next := 1
                var uploads := {}
                func texture_create(spec, _view, data = []):
                    var rid := rid_from_int64(next)
                    next += 1
                    uploads[rid] = {"w": spec.width, "h": spec.height, "fmt": spec.format,
                        "bytes": data[0] if data.size() > 0 else PackedByteArray()}
                    return rid
                func free_rid(rid) -> void:
                    uploads.erase(rid)

            func _init() -> void:
                # nm_backend types `rd` as RenderingDevice, so bind the stub through
                # the same source rewrite the other headless backend tests use.
                var script := GDScript.new()
                script.source_code = FileAccess.get_file_as_string(
                    "res://addons/noisemaker/runtime/nm_backend.gd").replace(
                        "var rd: RenderingDevice", "var rd").replace(" := ", " = ")
                if script.reload() != OK:
                    print("DEFAULT_MESH_TEST: reload failed")
                    quit(1); return
                var backend = script.new()
                var device := Device.new()
                backend.rd = device
                backend.screen = Vector2i(8, 8)

                if not backend._ensure_default_mesh_texture("global_mesh0_positions") \\
                        or not backend._ensure_default_mesh_texture("global_mesh0_normals"):
                    print("DEFAULT_MESH_TEST: fixture install failed")
                    quit(1); return
                # Only the positions/normals pair is a fixture; uvs and effect
                # surfaces are not synthesized here.
                for other in ["global_mesh0_uvs", "global_o0", ""]:
                    if backend._ensure_default_mesh_texture(other):
                        print("DEFAULT_MESH_TEST: unexpected fixture for ", other)
                        quit(1); return

                var positions_id: String = "global_mesh0_positions"
                var rid = backend._textures[positions_id]
                var record: Dictionary = device.uploads[rid]
                var floats: PackedFloat32Array = record["bytes"].to_float32_array()
                # 3 vertices, 4 float32 channels each, nothing padded.
                if floats.size() != 12 or record["w"] * record["h"] != 3:
                    print("DEFAULT_MESH_TEST: vertex payload ", floats.size(), " ", record["w"], "x", record["h"])
                    quit(1); return
                if backend._tex_fmt[positions_id] != RenderingDevice.DATA_FORMAT_R32G32B32A32_SFLOAT:
                    print("DEFAULT_MESH_TEST: positions lost rgba32f")
                    quit(1); return

                var expected := [-0.6, -0.5, 0.0, 1.0, 0.6, -0.5, 0.0, 1.0, 0.0, 0.6, 0.0, 1.0]
                for i in expected.size():
                    if absf(floats[i] - expected[i]) > 1e-6:
                        print("DEFAULT_MESH_TEST: vertex ", i, " = ", floats[i])
                        quit(1); return
                # Every vertex must be marked valid (w = 1), or triangle passes
                # would discard the whole fixture.
                for v in 3:
                    if floats[v * 4 + 3] != 1.0:
                        print("DEFAULT_MESH_TEST: vertex ", v, " not valid")
                        quit(1); return
                # Degenerate bounds guard: the fixture spans both axes and stays
                # planar, so no NaN/extent regression can hide a flat AABB.
                var min_x: float = 1e9
                var max_x: float = -1e9
                var min_y: float = 1e9
                var max_y: float = -1e9
                for v in 3:
                    min_x = minf(min_x, floats[v * 4])
                    max_x = maxf(max_x, floats[v * 4])
                    min_y = minf(min_y, floats[v * 4 + 1])
                    max_y = maxf(max_y, floats[v * 4 + 1])
                    if floats[v * 4 + 2] != 0.0:
                        print("DEFAULT_MESH_TEST: fixture left the z=0 plane")
                        quit(1); return
                if absf(min_x + 0.6) > 1e-6 or absf(max_x - 0.6) > 1e-6 \\
                        or absf(min_y + 0.5) > 1e-6 or absf(max_y - 0.6) > 1e-6:
                    print("DEFAULT_MESH_TEST: bounds ", min_x, " ", max_x, " ", min_y, " ", max_y)
                    quit(1); return

                var normals: PackedFloat32Array = device.uploads[
                    backend._textures["global_mesh0_normals"]]["bytes"].to_float32_array()
                for v in 3:
                    var length := sqrt(normals[v * 4] * normals[v * 4]
                        + normals[v * 4 + 1] * normals[v * 4 + 1]
                        + normals[v * 4 + 2] * normals[v * 4 + 2])
                    if absf(length - 1.0) > 1e-6 or normals[v * 4 + 2] <= 0.0:
                        print("DEFAULT_MESH_TEST: normal ", v, " not unit +z")
                        quit(1); return

                # Re-installing an existing fixture must not re-upload or move it.
                var uploads_before: int = device.uploads.size()
                backend._ensure_default_mesh_texture(positions_id)
                if device.uploads.size() != uploads_before \\
                        or backend._textures[positions_id] != rid:
                    print("DEFAULT_MESH_TEST: fixture not idempotent")
                    quit(1); return
                print("DEFAULT_MESH_TEST: PASS")
                quit(0)
        ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("DEFAULT_MESH_TEST: PASS", result.stdout)

    def test_mesh_attribute_upgrade_rejects_empty_and_missing_sources(self):
        result = self._run_headless('''
            extends SceneTree

            class Device:
                var next := 1
                func texture_create(spec, _view, data = []):
                    var rid := rid_from_int64(next)
                    next += 1
                    return rid
                func free_rid(_rid) -> void:
                    pass

            func _init() -> void:
                var script := GDScript.new()
                script.source_code = FileAccess.get_file_as_string(
                    "res://addons/noisemaker/runtime/nm_backend.gd").replace(
                        "var rd: RenderingDevice", "var rd").replace(" := ", " = ")
                if script.reload() != OK:
                    print("MESH_UPLOAD_TEST: reload failed")
                    quit(1); return
                var backend = script.new()
                backend.rd = Device.new()

                # Rejections: no image, empty image, and no destination id.
                if backend.upload_external_texture("mesh0_positions", null):
                    print("MESH_UPLOAD_TEST: accepted a null image")
                    quit(1); return
                if backend.upload_external_texture("mesh0_positions", Image.create(
                        0, 0, false, Image.FORMAT_RGBA8)):
                    print("MESH_UPLOAD_TEST: accepted a 0x0 image")
                    quit(1); return
                if backend.upload_external_texture("", Image.create(
                        1, 1, false, Image.FORMAT_RGBA8)):
                    print("MESH_UPLOAD_TEST: accepted an empty destination id")
                    quit(1); return
                if not backend._tex_dims.is_empty() or not backend._textures.is_empty():
                    print("MESH_UPLOAD_TEST: rejected uploads left state behind")
                    quit(1); return

                # An accepted host mesh keeps its own dimensions (no screen clamp).
                var image := Image.create(4, 2, false, Image.FORMAT_RGBA8)
                if not backend.upload_external_texture("mesh0_positions", image):
                    print("MESH_UPLOAD_TEST: rejected a valid mesh payload")
                    quit(1); return
                if backend._tex_dims.get("mesh0_positions") != Vector2i(4, 2):
                    print("MESH_UPLOAD_TEST: dims ", backend._tex_dims.get("mesh0_positions"))
                    quit(1); return
                if not backend._external_texture_ids.has("mesh0_positions"):
                    print("MESH_UPLOAD_TEST: host mesh not marked external")
                    quit(1); return
                print("MESH_UPLOAD_TEST: PASS")
                quit(0)
        ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("MESH_UPLOAD_TEST: PASS", result.stdout)


if __name__ == "__main__":
    unittest.main()
