#!/usr/bin/env python3
"""Live RenderingDevice tests for double-buffered user surfaces (GAP-053).

Covers the parts of the contract that need a real device: ping-pong allocation
for an undeclared feedback surface, sink submission and snapshot readback
through the active read half, PNG capture, and a flat non-feedback surface
continuing to resolve. The GPU-free plan and resolution checks run in
test_feedback_surfaces.py.

The device-free edge cases of the same bindings (unbound surfaces, repeated
frame swaps, stale frame maps, suffix boundaries) also run here: they exercise
the state machine without a device, so they stay deterministic on any runner.
"""

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

try:
    from parity.windowed import run_windowed
except ImportError:  # direct discovery (unittest discover -s parity)
    from windowed import run_windowed

REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))
PROBE = REPO / "parity" / "feedback_surface_probe.gd"

# A runner with no display server cannot serve the windowed render at all;
# the failure names the display, not the surface contract, so skip instead of
# reporting a false regression.
NO_DISPLAY_MARKERS = (
    "all display drivers failed",
    "Unable to create DisplayServer",
    "Can't create the Wayland display server",
    "Could not initialize the Wayland thread",
)


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class LiveFeedbackSurfaceTests(unittest.TestCase):
    """Live probe (needs a real window + device)."""

    def test_undeclared_feedback_surface_allocates_presents_and_snapshots(self):
        result = run_windowed(
            [str(GODOT), "--path", str(REPO / "godot"), "--script", str(PROBE),
             "--position", "5000,5000"],
            capture_output=True, text=True, timeout=120,
        )
        output = result.stdout + result.stderr
        if result.returncode != 0 and any(marker in output for marker in NO_DISPLAY_MARKERS):
            raise unittest.SkipTest("no display server available for the windowed surface render")
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("FEEDBACK_SURFACE_TEST: PASS", output, output)
        self.assertNotIn("SCRIPT ERROR", output, output)
        self.assertNotIn("render surface missing", output, output)


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class FeedbackSurfaceBindingEdgeCaseTests(unittest.TestCase):
    """Device-free edge cases of the surface binding state machine."""

    def _run_godot_script(self, script: str):
        with tempfile.TemporaryDirectory(prefix="nm-godot-feedback-edge-") as tmp:
            script_path = Path(tmp) / "feedback_edge_test.gd"
            script_path.write_text(textwrap.dedent(script))
            return subprocess.run(
                [str(GODOT), "--headless", "--path", str(REPO / "godot"), "--script", str(script_path)],
                capture_output=True,
                text=True,
                timeout=60,
            )

    def test_surface_bindings_hold_at_their_edges(self):
        script = """
            extends SceneTree

            const Backend := preload("res://addons/noisemaker/runtime/nm_backend.gd")

            var backend = Backend.new()

            func _fail(message: String) -> void:
                printerr("FEEDBACK_EDGE_TEST: FAIL ", message)
                quit(1)

            func _init() -> void:
                # A registered pair whose record carries no read half resolves
                # nothing rather than an empty or half-formed texture id.
                backend.set("_pingpong", {"global_o0": "o0"})
                backend.set("_surfaces", {"o0": {"read": "", "write": "global_o0_write"}})
                backend.set("_frame_read", {})
                backend.render_surface_tex = "global_o0"
                if str(backend.call("_render_surface_read_tex_id")) != "":
                    _fail("a read half of \\"\\" resolved " + str(backend.call("_render_surface_read_tex_id")))
                    return
                # A registered pair with no surface record at all is equally empty.
                backend.set("_surfaces", {})
                if str(backend.call("_render_surface_read_tex_id")) != "":
                    _fail("a surface without a record resolved an id")
                    return
                if backend.render_surface_texture().is_valid():
                    _fail("an unbound render surface resolved a valid RID")
                    return
                if backend.call("_snapshot_surface") != null:
                    _fail("an unbound render surface produced a snapshot")
                    return

                # A display surface toggles once per frame and returns to its
                # original order after two, ignoring stale frame bindings. The
                # frame maps hold values that differ from the record, so a swap
                # that adopted them instead of the record could not pass.
                backend.set("_surfaces", {"o1": {"read": "global_o1_read", "write": "global_o1_write"}})
                backend.set("_feedback_persist", {})
                backend.set("_frame_read", {"o1": "stale_read"})
                backend.set("_frame_write", {"o1": "stale_write"})
                backend.call("_end_frame")
                if str(backend.get("_surfaces")["o1"]["read"]) != "global_o1_write":
                    _fail("display surface did not toggle on the first frame")
                    return
                backend.call("_end_frame")
                if str(backend.get("_surfaces")["o1"]["read"]) != "global_o1_read" \\
                        or str(backend.get("_surfaces")["o1"]["write"]) != "global_o1_write":
                    _fail("display surface did not toggle back on the second frame")
                    return

                # A persisting surface adopts this frame's bindings, even when the
                # record still shows the frame's starting halves.
                # Four distinct ids, so adopting this frame's bindings cannot be
                # confused with a plain read/write swap of the record.
                backend.set("_surfaces", {"o1": {"read": "global_o1_read", "write": "global_o1_write"}})
                backend.set("_feedback_persist", {"o1": true})
                backend.set("_frame_read", {"o1": "global_o1_frame_read"})
                backend.set("_frame_write", {"o1": "global_o1_frame_write"})
                backend.call("_end_frame")
                if str(backend.get("_surfaces")["o1"]["read"]) != "global_o1_frame_read" \\
                        or str(backend.get("_surfaces")["o1"]["write"]) != "global_o1_frame_write":
                    _fail("persisting surface dropped this frame's bindings: " + str(backend.get("_surfaces")["o1"]))
                    return

                # A state surface persists this frame's bindings for the same
                # reason a declared-feedback surface does, even without an
                # explicit persist entry.
                backend.set("_surfaces", {"sim_xyz": {"read": "global_sim_read", "write": "global_sim_write"}})
                backend.set("_feedback_persist", {})
                backend.set("_frame_read", {"sim_xyz": "global_sim_frame_read"})
                backend.set("_frame_write", {"sim_xyz": "global_sim_frame_write"})
                backend.call("_end_frame")
                if str(backend.get("_surfaces")["sim_xyz"]["read"]) != "global_sim_frame_read" \\
                        or str(backend.get("_surfaces")["sim_xyz"]["write"]) != "global_sim_frame_write":
                    _fail("a state surface toggled instead of persisting: " + str(backend.get("_surfaces")["sim_xyz"]))
                    return

                # Beginning a frame reseeds stale frame maps from the records.
                backend.set("_surfaces", {"o2": {"read": "global_o2_read", "write": "global_o2_write"}})
                backend.set("_feedback_persist", {})
                backend.set("_frame_read", {"o2": "stale"})
                backend.set("_frame_write", {"o2": "stale"})
                backend.call("_begin_frame")
                if str(backend.get("_frame_read").get("o2")) != "global_o2_read" \\
                        or str(backend.get("_frame_write").get("o2")) != "global_o2_write":
                    _fail("_begin_frame did not reseed stale frame bindings")
                    return

                # A write to a pair that has no write half must not drop the read half.
                backend.set("_pingpong", {"global_o3": "o3"})
                backend.set("_frame_read", {"o3": "global_o3_read"})
                backend.set("_frame_write", {})
                backend.call("_update_frame_bindings", {"outputs": {"color": "global_o3"}})
                if str(backend.get("_frame_read").get("o3")) != "global_o3_read" \\
                        or backend.get("_frame_write").has("o3"):
                    _fail("a half-formed pair advanced its frame bindings")
                    return

                # Half-key suffixes are matched exactly, not as prefixes.
                if Backend._mip_owner_tex("global_x_read") != "global_x" \\
                        or Backend._mip_owner_tex("global_x_write") != "global_x" \\
                        or Backend._mip_owner_tex("global_x") != "global_x" \\
                        or Backend._mip_owner_tex("global_x_reads") != "global_x_reads":
                    _fail("half-key suffix mapping is not exact")
                    return

                # State-surface classification is case-sensitive, tolerates a name
                # with no match, and accepts only a numeric node suffix.
                if backend.call("_is_state_surface", ""):
                    _fail("the empty name classified as a state surface")
                    return
                if not backend.call("_is_state_surface", "xyz"):
                    _fail("xyz did not classify as a state surface")
                    return
                if backend.call("_is_state_surface", "XYZ"):
                    _fail("classification is case-insensitive")
                    return
                if not backend.call("_is_state_surface", "points_trail_node_7"):
                    _fail("a numbered state node did not classify as a state surface")
                    return
                if backend.call("_is_state_surface", "points_trail_node_x"):
                    _fail("a non-numeric node suffix classified as a state surface")
                    return

                # Only volume surfaces 0-7 take the tall default; the neighbours
                # and longer names keep the screen size.
                var screen := Vector2i(8, 8)
                if Backend.default_surface_dims("global_vol7", screen) != Vector2i(64, 4096):
                    _fail("global_vol7 did not take the volume default")
                    return
                for name in ["global_vol8", "global_vol", "global_vol7x", "global_vol"]:
                    if Backend.default_surface_dims(name, screen) != screen:
                        _fail(name + " did not keep the screen size")
                        return

                print("FEEDBACK_EDGE_TEST: PASS")
                quit(0)
        """
        result = self._run_godot_script(script)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("FEEDBACK_EDGE_TEST: PASS", output, output)
        self.assertNotIn("SCRIPT ERROR", output, output)


if __name__ == "__main__":
    unittest.main()
