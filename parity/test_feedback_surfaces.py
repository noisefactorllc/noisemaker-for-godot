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


    def test_plan_and_resolution_boundaries(self):
        script = """
            extends SceneTree

            const Backend := preload("res://addons/noisemaker/runtime/nm_backend.gd")

            var failures: Array = []

            func _eq(label: String, actual, expected) -> void:
                if str(actual) != str(expected):
                    failures.append(label + ": expected " + str(expected) + " got " + str(actual))

            func _ances(label: String, plan: Dictionary, key: String) -> void:
                if plan != {key: true}:
                    failures.append(label + ": unexpected plan " + str(plan))

            func _flat(label: String, plan: Dictionary) -> void:
                if not plan.is_empty():
                    failures.append(label + ": planned double-buffering " + str(plan))

            func _cases():
                var backend = Backend.new()

                # Malformed graph shapes plan nothing instead of faulting.
                _flat("empty graph", backend.call("_pingpong_surfaces", {}))
                _flat("non-array passes", backend.call("_pingpong_surfaces", {"passes": {"a": 1}}))
                _flat("null passes", backend.call("_pingpong_surfaces", {"passes": null}))
                _flat("scalar pass entry", backend.call("_pingpong_surfaces", {"passes": [1, 2]}))
                _flat("array outputs", backend.call("_pingpong_surfaces", {
                    "passes": [{"inputs": {}, "outputs": ["global_o0"]}]}))
                _flat("array inputs", backend.call("_pingpong_surfaces", {
                    "passes": [{"inputs": ["global_o0"], "outputs": {"color": "global_o0"}}]}))
                _flat("missing inputs key", backend.call("_pingpong_surfaces", {
                    "passes": [{"outputs": {"color": "global_o0"}}]}))
                _flat("empty passes", backend.call("_pingpong_surfaces", {"passes": []}))
                _flat("empty pass entries", backend.call("_pingpong_surfaces", {
                    "passes": [{}, {"inputs": {}, "outputs": {}}]}))
                _flat("non-string input value", backend.call("_pingpong_surfaces", {
                    "passes": [{"inputs": {"src": 5}, "outputs": {"color": "global_5"}}]}))

                # Only global_ ids are double-buffered: the present target and
                # case-variant ids keep a single flat texture.
                _flat("present target read+write", backend.call("_pingpong_surfaces", {
                    "passes": [{"inputs": {"src": "o0"}, "outputs": {"color": "o0"}}]}))
                _flat("case-variant id", backend.call("_pingpong_surfaces", {
                    "passes": [{"inputs": {"src": "Global_c"}, "outputs": {"color": "Global_c"}}]}))

                # Same-pass read+write AFTER the first write elsewhere is still a hazard.
                _ances("in-place after first write", backend.call("_pingpong_surfaces", {
                    "passes": [
                        {"inputs": {}, "outputs": {"color": "global_p"}},
                        {"inputs": {"src": "global_p"}, "outputs": {"color": "global_p"}},
                    ]}), "global_p")
                _ances("in-place single pass", backend.call("_pingpong_surfaces", {
                    "passes": [{"inputs": {"src": "global_s"}, "outputs": {"color": "global_s"}}]}),
                    "global_s")

                # One hazardous surface does not suppress the others.
                var both: Dictionary = backend.call("_pingpong_surfaces", {
                    "passes": [
                        {"inputs": {"a": "global_a"}, "outputs": {"color": "global_a"}},
                        {"inputs": {"b": "global_b"}, "outputs": {"color": "global_b"}},
                    ]})
                if both != {"global_a": true, "global_b": true}:
                    failures.append("two hazards: unexpected plan " + str(both))

                # Write-then-read in a later pass, and read-only external globals, stay flat.
                _flat("forward dependency", backend.call("_pingpong_surfaces", {
                    "passes": [
                        {"inputs": {}, "outputs": {"color": "global_q"}},
                        {"inputs": {"src": "global_q"}, "outputs": {"color": "node_out"}},
                    ]}))
                _flat("read-only external", backend.call("_pingpong_surfaces", {
                    "passes": [{"inputs": {"src": "global_ext"}, "outputs": {"color": "node_out"}}]}))
                _flat("none sentinel", backend.call("_pingpong_surfaces", {
                    "passes": [{"inputs": {"src": "none"}, "outputs": {"color": "global_n"}}]}))

                # Duplicate writes keep the earliest first-write index, so a later read of an
                # unrelated surface does not retroactively mark the rewritten one.
                _ances("duplicate writes", backend.call("_pingpong_surfaces", {
                    "passes": [
                        {"inputs": {"src": "global_d"}, "outputs": {"a": "global_d2"}},
                        {"inputs": {}, "outputs": {"b": "global_d"}},
                        {"inputs": {"src": "global_d2"}, "outputs": {"c": "global_d"}},
                    ]}), "global_d")

                # Malformed resolver state resolves nothing rather than faulting.
                backend.render_surface_tex = "global_o0"
                backend.set("_frame_read", {})
                backend.set("_surfaces", {})
                backend.set("_pingpong", {"global_o0": 5})
                _eq("non-string bare name", backend.call("_render_surface_read_tex_id"), "")
                backend.set("_pingpong", {"global_o0": "o0"})
                backend.set("_surfaces", {"o0": 3})
                _eq("non-dictionary record", backend.call("_render_surface_read_tex_id"), "")
                backend.set("_surfaces", {"o0": {"write": "global_o0_write"}})
                _eq("record without read half", backend.call("_render_surface_read_tex_id"), "")
                backend.set("_surfaces", {"o0": {"read": "", "write": "w"}})
                _eq("empty read half", backend.call("_render_surface_read_tex_id"), "")
                _eq("unresolved rid is invalid", backend.call("_render_surface_rid").is_valid(), false)
                backend.set("_surfaces", {"o0": {"read": "global_o0_read", "write": "w"}})
                backend.set("_pingpong", {})
                backend.render_surface_tex = "global_absent"
                _eq("absent flat surface", backend.call("_render_surface_read_tex_id"), "global_absent")
                # A pingpong entry with no frame binding and no surface record resolves
                # nothing rather than falling through to the flat id.
                backend.render_surface_tex = "global_o0"
                backend.set("_pingpong", {"global_o0": "ghost"})
                _eq("bare without binding or record", backend.call("_render_surface_read_tex_id"), "")
                # A blank frame binding wins over the record and yields "".
                backend.set("_frame_read", {"ghost": ""})
                _eq("blank frame binding", backend.call("_render_surface_read_tex_id"), "")
                # Blank surface selection short-circuits even with populated maps.
                backend.set("_frame_read", {"ghost": "global_o0_write"})
                _eq("populated frame binding", backend.call("_render_surface_read_tex_id"), "global_o0_write")
                backend.render_surface_tex = ""
                _eq("blank selection", backend.call("_render_surface_read_tex_id"), "")
                _eq("blank selection rid", backend.call("_render_surface_rid").is_valid(), false)

            func _init() -> void:
                _cases()
                if not failures.is_empty():
                    for f in failures:
                        printerr("FEEDBACK_BOUNDARY_TEST: FAIL ", f)
                    quit(1)
                    return
                print("FEEDBACK_BOUNDARY_TEST: PASS")
                quit(0)
        """
        result = self._run_godot_script(script)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("FEEDBACK_BOUNDARY_TEST: PASS", output, output)
        self.assertNotIn("SCRIPT ERROR", output, output)


if __name__ == "__main__":
    unittest.main()
