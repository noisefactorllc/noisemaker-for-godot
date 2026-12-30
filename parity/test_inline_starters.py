#!/usr/bin/env python3
"""Headless Godot tests for 2.x inline starters, automatic input binding, and volumeSize isolation."""

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class InlineStartersTests(unittest.TestCase):
    def _run_godot_script(self, script: str):
        with tempfile.TemporaryDirectory(prefix="nm-godot-inline-") as tmp:
            script_path = Path(tmp) / "inline_test.gd"
            script_path.write_text(textwrap.dedent(script))
            return subprocess.run(
                [str(GODOT), "--headless", "--path", str(REPO / "godot"), "--script", str(script_path)],
                capture_output=True,
                text=True,
                timeout=30,
            )

    def test_inline_starter_binds_first_unset_input_and_isolates_volume_size(self):
        script = """
            extends SceneTree

            const Lexer := preload("res://addons/noisemaker/compiler/lang/lexer.gd")
            const Parser := preload("res://addons/noisemaker/compiler/lang/parser.gd")
            const Validator := preload("res://addons/noisemaker/compiler/lang/validator.gd")
            const Expander := preload("res://addons/noisemaker/compiler/graph/expander.gd")
            const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")

            func _validate(src: String, reg) -> Dictionary:
                var p := Parser.new()
                return Validator.new(reg).validate(p.parse_tokens(Lexer.lex(src)))

            func _init() -> void:
                var reg := EffectRegistry.new()
                reg.load_all()

                reg._register_effect({
                    "name": "starterTwoSurf", "func": "starterTwoSurf", "namespace": "user", "starter": true,
                    "globals": {
                        "firstTex": {"type": "surface", "default": "none", "colorModeUniform": "firstActive"},
                        "secondTex": {"type": "surface", "default": "none", "colorModeUniform": "secondActive"},
                    },
                    "passes": [
                        {"name": "p", "program": "main", "inputs": {"a": "firstTex", "b": "secondTex"}, "outputs": {"fragColor": "outputTex"}},
                    ],
                })
                reg._register_effect({
                    "name": "starterNoSurf", "func": "starterNoSurf", "namespace": "user", "starter": true,
                    "globals": {},
                    "passes": [{"name": "p", "program": "main", "inputs": {}, "outputs": {"fragColor": "outputTex"}}],
                })

                # 2.x: first unset surface (firstTex) receives upstream node_0_out and sets firstActive=1
                var v1 := _validate("search synth, user\\nnoise().starterTwoSurf().write(o0)\\nrender(o0)", reg)
                if not v1["diagnostics"].is_empty():
                    print("FAIL v1 diags ", v1["diagnostics"])
                    quit(1); return
                var e1 := Expander.new(reg).expand(v1)
                var p1: Dictionary = e1["passes"][1]
                if p1["inputs"]["a"] != "node_0_out" or p1["inputs"]["b"] != "none" or p1["uniforms"]["firstActive"] != 1:
                    print("FAIL e1 binding ", p1)
                    quit(1); return

                # If firstTex is authored, upstream binds to secondTex (never overwrites authored input)
                var v2 := _validate("search synth, user\\nnoise().starterTwoSurf(firstTex: read(o1)).write(o0)\\nrender(o0)", reg)
                var e2 := Expander.new(reg).expand(v2)
                var p2: Dictionary = e2["passes"][1]
                if p2["inputs"]["a"] != "global_o1" or p2["inputs"]["b"] != "node_0_out" or p2["uniforms"]["secondActive"] != 1:
                    print("FAIL e2 binding ", p2)
                    quit(1); return

                # Starter with no surface input replaces the chain image without error
                var v3 := _validate("search synth, user\\nnoise().starterNoSurf().write(o0)\\nrender(o0)", reg)
                if not v3["diagnostics"].is_empty():
                    print("FAIL v3 diags ", v3["diagnostics"])
                    quit(1); return

                # shaders 1* still rejects inline starter with S005
                var v1x := _validate("search synth, user\\nshaders 1\\nnoise().starterTwoSurf().write(o0)\\nrender(o0)", reg)
                var has_s005 := false
                for d in v1x["diagnostics"]:
                    if d.get("code") == "S005":
                        has_s005 = true
                if not has_s005:
                    print("FAIL expected S005 under shaders 1 ", v1x["diagnostics"])
                    quit(1); return

                print("INLINE_STARTERS: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("INLINE_STARTERS: PASS", res.stdout)

    def test_inline_solid_replaces_upstream_volume(self):
        script = """
            extends SceneTree

            const Lexer := preload("res://addons/noisemaker/compiler/lang/lexer.gd")
            const Parser := preload("res://addons/noisemaker/compiler/lang/parser.gd")
            const Validator := preload("res://addons/noisemaker/compiler/lang/validator.gd")
            const Expander := preload("res://addons/noisemaker/compiler/graph/expander.gd")
            const Orchestrator := preload("res://addons/noisemaker/compiler/graph/orchestrator.gd")
            const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")

            func _vec4_approx_eq(val, expected: Array) -> bool:
                if typeof(val) != TYPE_ARRAY or val.size() != expected.size():
                    return false
                for i in range(expected.size()):
                    if absf(float(val[i]) - float(expected[i])) > 1e-6:
                        return false
                return true

            func _check_volume_size_16(uniforms: Dictionary, scoped: Dictionary) -> bool:
                var scoped_key := str(scoped.get("volumeSize", ""))
                var has_scoped := scoped_key != "" and uniforms.has(scoped_key) and is_equal_approx(float(uniforms[scoped_key]), 16.0)
                var has_plain := uniforms.has("volumeSize") and is_equal_approx(float(uniforms["volumeSize"]), 16.0)
                return has_scoped or has_plain

            func _check_solid_replaces_volume(tag: String, graph: Dictionary, func_key: String, textures_key: String) -> bool:
                if graph.has("compileError"):
                    print("FAIL ", tag, " compileError ", graph["compileError"])
                    return false
                if graph.get("renderSurface") != "o0":
                    print("FAIL ", tag, " renderSurface ", graph.get("renderSurface"))
                    return false

                var passes: Array = graph.get("passes", [])
                var noise3d_passes: Array = []
                var solid_passes: Array = []
                var o0_writes: Array = []
                for p in passes:
                    var fn := str(p.get(func_key, ""))
                    if fn == "noise3d":
                        noise3d_passes.append(p)
                    elif fn == "solid":
                        solid_passes.append(p)
                    var outs: Dictionary = p.get("outputs", {})
                    if outs.get("color") == "global_o0":
                        o0_writes.append(p)

                if noise3d_passes.size() != 1:
                    print("FAIL ", tag, " noise3d pass count ", noise3d_passes.size())
                    return false
                if solid_passes.size() != 1:
                    print("FAIL ", tag, " solid pass count ", solid_passes.size())
                    return false
                if o0_writes.size() != 1:
                    print("FAIL ", tag, " o0 write count ", o0_writes.size())
                    return false

                var n3d: Dictionary = noise3d_passes[0]
                var sol: Dictionary = solid_passes[0]
                var wblit: Dictionary = o0_writes[0]

                if not _check_volume_size_16(n3d.get("uniforms", {}), n3d.get("scopedParams", {}) if typeof(n3d.get("scopedParams")) == TYPE_DICTIONARY else {}):
                    print("FAIL ", tag, " noise3d volumeSize != 16 ", n3d.get("uniforms"), n3d.get("scopedParams"))
                    return false

                var vol_outputs: Array = n3d.get("outputs", {}).values()
                if vol_outputs.is_empty():
                    print("FAIL ", tag, " noise3d outputs empty ", n3d)
                    return false

                var sol_inputs: Dictionary = sol.get("inputs", {})
                if not sol_inputs.is_empty():
                    print("FAIL ", tag, " solid must have no upstream inputs ", sol_inputs)
                    return false
                for vout in vol_outputs:
                    if sol_inputs.values().has(vout):
                        print("FAIL ", tag, " solid leaked volume output ", vout, " ", sol_inputs)
                        return false

                var sol_uniforms: Dictionary = sol.get("uniforms", {})
                if not _vec4_approx_eq(sol_uniforms.get("color"), [0.0, 1.0, 0.0, 1.0]):
                    print("FAIL ", tag, " solid color ", sol_uniforms.get("color"))
                    return false
                if not is_equal_approx(float(sol_uniforms.get("alpha", -1.0)), 1.0):
                    print("FAIL ", tag, " solid alpha ", sol_uniforms.get("alpha"))
                    return false

                var sol_out := str(sol.get("outputs", {}).get("color", ""))
                if sol_out.is_empty() or vol_outputs.has(sol_out):
                    print("FAIL ", tag, " invalid solid output ", sol.get("outputs"), " vs ", vol_outputs)
                    return false

                var wblit_inputs: Dictionary = wblit.get("inputs", {})
                if wblit_inputs.get("src") != sol_out:
                    print("FAIL ", tag, " o0 write src != solid output ", wblit_inputs, " expected=", sol_out)
                    return false
                for vout in vol_outputs:
                    if wblit_inputs.values().has(vout):
                        print("FAIL ", tag, " o0 write leaked volume output ", vout, " ", wblit_inputs)
                        return false

                if textures_key != "":
                    var tex_map: Dictionary = graph.get(textures_key, {})
                    var sol_spec: Dictionary = tex_map.get(sol_out, {})
                    if sol_spec.get("width") != "screen" or sol_spec.get("height") != "screen":
                        print("FAIL ", tag, " solid output texture not screen-sized ", sol_spec)
                        return false

                return true

            func _init() -> void:
                var reg := EffectRegistry.new()
                reg.load_all()

                var src := "search synth, synth3d\\nnoise3d(volumeSize: x16).solid(color: #00ff00).write(o0)\\nrender(o0)"

                # Compiler path (Lexer -> Parser -> Validator -> Expander)
                var p := Parser.new()
                var ast := p.parse_tokens(Lexer.lex(src))
                var v := Validator.new(reg).validate(ast)
                if not v["diagnostics"].is_empty():
                    print("FAIL validator diagnostics ", v["diagnostics"])
                    quit(1); return
                var expanded := Expander.new(reg).expand(v)
                if not _check_solid_replaces_volume("expander", expanded, "effectFunc", ""):
                    quit(1); return

                # Host orchestrator path (Orchestrator.build_graph)
                var orch := Orchestrator.new(reg)
                var host_graph := orch.build_graph(src)
                if not _check_solid_replaces_volume("orchestrator", host_graph, "func", "textures"):
                    quit(1); return

                # Contrast control: render3d after noise3d binds the upstream volumeCache input
                var ctrl_src := "search synth, synth3d, render\\nnoise3d(volumeSize: x16).render3d().write(o0)\\nrender(o0)"
                var ctrl_graph := orch.build_graph(ctrl_src)
                if ctrl_graph.has("compileError"):
                    print("FAIL control compileError ", ctrl_graph["compileError"])
                    quit(1); return
                var ctrl_vol_out := ""
                var ctrl_r3d_in := ""
                for cp in ctrl_graph.get("passes", []):
                    if cp.get("func") == "noise3d":
                        ctrl_vol_out = str(cp.get("outputs", {}).get("color", ""))
                    elif cp.get("func") == "render3d":
                        ctrl_r3d_in = str(cp.get("inputs", {}).get("volumeCache", ""))
                if ctrl_vol_out.is_empty() or ctrl_r3d_in != ctrl_vol_out:
                    print("FAIL control render3d did not bind volumeCache ", ctrl_vol_out, " vs ", ctrl_r3d_in)
                    quit(1); return

                print("INLINE_SOLID_REPLACES_VOLUME: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("INLINE_SOLID_REPLACES_VOLUME: PASS", res.stdout)


    def test_inline_starter_positional_and_double_authored_binding(self):
        script = """
            extends SceneTree

            const Lexer := preload("res://addons/noisemaker/compiler/lang/lexer.gd")
            const Parser := preload("res://addons/noisemaker/compiler/lang/parser.gd")
            const Validator := preload("res://addons/noisemaker/compiler/lang/validator.gd")
            const Expander := preload("res://addons/noisemaker/compiler/graph/expander.gd")
            const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")

            func _expand(src: String, reg) -> Dictionary:
                var v := Validator.new(reg).validate(Parser.new().parse_tokens(Lexer.lex(src)))
                if not v["diagnostics"].is_empty():
                    print("FAIL diags ", v["diagnostics"])
                return Expander.new(reg).expand(v)

            func _init() -> void:
                var reg := EffectRegistry.new()
                reg.load_all()
                reg._register_effect({
                    "name": "starterTwoSurf", "func": "starterTwoSurf", "namespace": "user", "starter": true,
                    "globals": {
                        "firstTex": {"type": "surface", "default": "none", "colorModeUniform": "firstActive"},
                        "secondTex": {"type": "surface", "default": "none", "colorModeUniform": "secondActive"},
                    },
                    "passes": [
                        {"name": "p", "program": "main", "inputs": {"a": "firstTex", "b": "secondTex"}, "outputs": {"fragColor": "outputTex"}},
                    ],
                })

                # Positional surface arg fills firstTex; upstream then binds only secondTex
                var p4: Dictionary = _expand("search synth, user\\nnoise().starterTwoSurf(read(o1)).write(o0)\\nrender(o0)", reg)["passes"][1]
                if p4["inputs"]["a"] != "global_o1" or p4["inputs"]["b"] != "node_0_out":
                    print("FAIL positional binding ", p4)
                    quit(1); return

                # Both surfaces authored: upstream is not attached to either
                var p3: Dictionary = _expand("search synth, user\\nnoise().starterTwoSurf(firstTex: read(o1), secondTex: read(o2)).write(o0)\\nrender(o0)", reg)["passes"][1]
                if p3["inputs"]["a"] != "global_o1" or p3["inputs"]["b"] != "global_o2":
                    print("FAIL double authored ", p3)
                    quit(1); return

                print("INLINE_STARTER_BOUNDARIES: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("INLINE_STARTER_BOUNDARIES: PASS", res.stdout)


if __name__ == "__main__":
    unittest.main()
