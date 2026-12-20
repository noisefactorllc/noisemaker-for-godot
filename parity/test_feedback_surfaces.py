#!/usr/bin/env python3
"""GPU-free regression tests for undeclared feedback surfaces (GAP-053).

Planned double-buffering of a user surface the graph reads before it writes,
plus the render-surface accessor that resolves the active read half. The live
device halves of the same contract (allocation, sink submission, snapshot
readback, PNG capture) run in test_feedback_surface_live.py, which needs a
window and a RenderingDevice.
"""

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class FeedbackSurfacePlanTests(unittest.TestCase):
    def _run_godot_script(self, script: str):
        with tempfile.TemporaryDirectory(prefix="nm-godot-feedback-") as tmp:
            script_path = Path(tmp) / "feedback_plan_test.gd"
            script_path.write_text(textwrap.dedent(script))
            return subprocess.run(
                [str(GODOT), "--headless", "--path", str(REPO / "godot"), "--script", str(script_path)],
                capture_output=True,
                text=True,
                timeout=60,
            )

    def test_undeclared_feedback_surface_plans_pingpong_and_resolves_read_half(self):
        script = """
            extends SceneTree

            const Backend := preload("res://addons/noisemaker/runtime/nm_backend.gd")
            const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
            const Orchestrator := preload("res://addons/noisemaker/compiler/graph/orchestrator.gd")

            func _fail(message: String) -> void:
                printerr("FEEDBACK_PLAN_TEST: FAIL ", message)
                quit(1)

            func _init() -> void:
                var registry := EffectRegistry.new()
                registry.load_all()
                var feedback: Dictionary = Orchestrator.new(registry).build_graph(
                    "search filter\\nread(o0).adjust(brightness: 0.1).write(o0)\\nrender(o0)\\n")
                if feedback.has("compileError"):
                    _fail("feedback graph compile error: " + str(feedback["compileError"]))
                    return
                if str(feedback.get("renderSurface", "")) != "o0":
                    _fail("renderSurface=" + str(feedback.get("renderSurface")))
                    return
                if feedback.get("textures", {}).has("global_o0"):
                    _fail("graph declares global_o0; the plan case is no longer undeclared")
                    return

                var backend = Backend.new()
                if not backend.has_method("_render_surface_read_tex_id"):
                    _fail("backend has no render-surface read-half resolver")
                    return
                var plan: Dictionary = backend.call("_pingpong_surfaces", feedback)
                if not (plan.has("global_o0") and bool(plan["global_o0"])):
                    _fail("_pingpong_surfaces=" + str(plan))
                    return

                # A declared write-then-read surface (no read/write hazard) stays flat.
                var flat: Dictionary = Orchestrator.new(registry).build_graph(
                    "search synth, filter\\nnoise(seed: 1).adjust().write(o0)\\nrender(o0)\\n")
                if flat.has("compileError"):
                    _fail("flat graph compile error: " + str(flat["compileError"]))
                    return
                var flat_plan: Dictionary = backend.call("_pingpong_surfaces", flat)
                if not flat_plan.is_empty():
                    _fail("non-feedback graph planned double-buffering: " + str(flat_plan))
                    return

                # Render-surface resolution: a double-buffered render surface resolves
                # the surface record's read half, then this frame's read binding; a
                # non-buffered one resolves its flat id; no selection resolves nothing.
                backend.set("_pingpong", {"global_o0": "o0"})
                backend.set("_surfaces", {"o0": {"read": "global_o0_read", "write": "global_o0_write"}})
                backend.set("_frame_read", {})
                backend.render_surface_tex = "global_o0"
                if str(backend.call("_render_surface_read_tex_id")) != "global_o0_read":
                    _fail("surface record did not resolve the read half")
                    return
                backend.set("_frame_read", {"o0": "global_o0_write"})
                if str(backend.call("_render_surface_read_tex_id")) != "global_o0_write":
                    _fail("frame binding did not override the surface record")
                    return
                backend.set("_pingpong", {})
                if str(backend.call("_render_surface_read_tex_id")) != "global_o0":
                    _fail("flat render surface did not resolve its own id")
                    return
                backend.render_surface_tex = ""
                if str(backend.call("_render_surface_read_tex_id")) != "":
                    _fail("no render surface resolved an id")
                    return

                print("FEEDBACK_PLAN_TEST: PASS")
                quit(0)
        """
        result = self._run_godot_script(script)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("FEEDBACK_PLAN_TEST: PASS", output, output)
        self.assertNotIn("SCRIPT ERROR", output, output)


if __name__ == "__main__":
    unittest.main()
