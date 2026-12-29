#!/usr/bin/env python3
"""Headless Godot tests for 2.x particle emitter heightTex/diffuseTex forwarding."""

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class ParticleSurfacesTests(unittest.TestCase):
    def _run_godot_script(self, script: str):
        with tempfile.TemporaryDirectory(prefix="nm-godot-particles-") as tmp:
            script_path = Path(tmp) / "particle_test.gd"
            script_path.write_text(textwrap.dedent(script))
            return subprocess.run(
                [str(GODOT), "--headless", "--path", str(REPO / "godot"), "--script", str(script_path)],
                capture_output=True,
                text=True,
                timeout=30,
            )

    def test_emitter_forwards_surfaces_isolates_overrides_and_resets(self):
        script = """
            extends SceneTree

            const Lexer := preload("res://addons/noisemaker/compiler/lang/lexer.gd")
            const Parser := preload("res://addons/noisemaker/compiler/lang/parser.gd")
            const Validator := preload("res://addons/noisemaker/compiler/lang/validator.gd")
            const Expander := preload("res://addons/noisemaker/compiler/graph/expander.gd")
            const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")

            func _expand(src: String, reg) -> Dictionary:
                var p := Parser.new()
                var v := Validator.new(reg).validate(p.parse_tokens(Lexer.lex(src)))
                return Expander.new(reg).expand(v)

            func _init() -> void:
                var reg := EffectRegistry.new()
                reg.load_all()

                reg._register_effect({
                    "name": "emitSurf", "func": "emitSurf", "namespace": "user", "starter": true,
                    "cooperatingGroups": [{"group": "particles", "role": "owner", "resources": {"global_xyz": "read-write"}}],
                    "textures": {"global_xyz": {"width": 64, "height": 64, "format": "rgba32f"}},
                    "globals": {
                        "heightTex": {"type": "surface", "default": "none", "colorModeUniform": "fieldActive"},
                        "diffuseTex": {"type": "surface", "default": "none", "colorModeUniform": "diffuseActive"},
                    },
                    "passes": [
                        {"name": "emit", "program": "main", "inputs": {"h": "heightTex", "d": "diffuseTex"}, "outputs": {"fragColor": "global_xyz"}},
                        {"name": "out", "program": "main", "inputs": {"xyz": "global_xyz"}, "outputs": {"fragColor": "outputTex"}},
                    ],
                })
                reg._register_effect({
                    "name": "behaveSurf", "func": "behaveSurf", "namespace": "user", "starter": false,
                    "cooperatingGroups": [{"group": "particles", "role": "reader-writer", "resources": {"global_xyz": "read-write"}}],
                    "globals": {
                        "heightTex": {"type": "surface", "default": "none", "colorModeUniform": "fieldActive"},
                        "diffuseTex": {"type": "surface", "default": "none", "colorModeUniform": "diffuseActive"},
                    },
                    "passes": [
                        {"name": "step", "program": "main", "inputs": {"inputTex": "inputTex", "xyz": "global_xyz", "h": "heightTex", "d": "diffuseTex"}, "outputs": {"fragColor": "global_xyz"}},
                        {"name": "out", "program": "main", "inputs": {"xyz": "global_xyz"}, "outputs": {"fragColor": "outputTex"}},
                    ],
                })

                # Forwarding + local override isolation: behave1 overrides heightTex:none without clearing behave2
                var e := _expand("search user\\nemitSurf(heightTex: read(o1), diffuseTex: read(o2)).behaveSurf(heightTex: none).behaveSurf().write(o0)\\nrender(o0)", reg)
                var steps := []
                for p in e["passes"]:
                    if p.get("effectFunc") == "behaveSurf" and p.get("name") == "step":
                        steps.append(p)
                if steps.size() != 2:
                    print("FAIL steps count ", steps.size())
                    quit(1); return
                if steps[0]["inputs"]["h"] != "none" or steps[0]["uniforms"]["fieldActive"] != 0 or steps[0]["inputs"]["d"] != "global_o2" or steps[0]["uniforms"]["diffuseActive"] != 1:
                    print("FAIL step0 override ", steps[0])
                    quit(1); return
                if steps[1]["inputs"]["h"] != "global_o1" or steps[1]["uniforms"]["fieldActive"] != 1 or steps[1]["inputs"]["d"] != "global_o2" or steps[1]["uniforms"]["diffuseActive"] != 1:
                    print("FAIL step1 inherit ", steps[1])
                    quit(1); return

                # shaders 1 opts out of forwarding
                var e1x := _expand("search user\\nshaders 1\\nemitSurf(heightTex: read(o1)).behaveSurf().write(o0)\\nrender(o0)", reg)
                var s1x := []
                for p in e1x["passes"]:
                    if p.get("effectFunc") == "behaveSurf" and p.get("name") == "step":
                        s1x.append(p)
                if s1x[0]["inputs"]["h"] != "none" or s1x[0]["uniforms"]["fieldActive"] != 0:
                    print("FAIL shaders 1 opt-out ", s1x[0])
                    quit(1); return

                print("PARTICLE_SURFACES: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("PARTICLE_SURFACES: PASS", res.stdout)

    def test_labelled_emitter_binds_life_and_points_render(self):
        script = """
            extends SceneTree

            const Lexer := preload("res://addons/noisemaker/compiler/lang/lexer.gd")
            const Parser := preload("res://addons/noisemaker/compiler/lang/parser.gd")
            const Validator := preload("res://addons/noisemaker/compiler/lang/validator.gd")
            const Expander := preload("res://addons/noisemaker/compiler/graph/expander.gd")
            const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")

            func _expand(src: String, reg) -> Dictionary:
                var p := Parser.new()
                var v := Validator.new(reg).validate(p.parse_tokens(Lexer.lex(src)))
                if not v["diagnostics"].is_empty():
                    return {"_diag": v["diagnostics"]}
                return Expander.new(reg).expand(v)

            func _collect_chain(graph: Dictionary) -> Dictionary:
                var emit_init = null
                var life_base = null
                var life_agent = null
                var render_diffuse = null
                var deposits: Array = []
                for p in graph.get("passes", []):
                    var func_name := str(p.get("effectFunc", ""))
                    var pass_name := str(p.get("name", ""))
                    if func_name == "pointsEmit" and pass_name == "init":
                        emit_init = p
                    elif func_name == "life" and pass_name == "baseColor":
                        life_base = p
                    elif func_name == "life" and pass_name == "agent":
                        life_agent = p
                    elif func_name == "pointsRender" and pass_name == "diffuse":
                        render_diffuse = p
                    elif func_name == "pointsRender" and pass_name.begins_with("deposit_"):
                        deposits.append(p)
                return {
                    "emit_init": emit_init,
                    "life_base": life_base,
                    "life_agent": life_agent,
                    "render_diffuse": render_diffuse,
                    "deposits": deposits,
                }

            func _verify_chain(label: String, graph: Dictionary, expected_xyz: String, expected_vel: String, expected_rgba: String, expected_state_id) -> bool:
                if graph.has("_diag"):
                    print("FAIL ", label, " diagnostics ", graph["_diag"])
                    return false
                if not graph.get("errors", []).is_empty():
                    print("FAIL ", label, " expander errors ", graph["errors"])
                    return false
                var c := _collect_chain(graph)
                var emit_init = c["emit_init"]
                var life_base = c["life_base"]
                var life_agent = c["life_agent"]
                var render_diffuse = c["render_diffuse"]
                var deposits: Array = c["deposits"]
                if emit_init == null or life_base == null or life_agent == null or render_diffuse == null or deposits.is_empty():
                    print("FAIL ", label, " missing passes ", c)
                    return false
                if emit_init.get("stateId") != expected_state_id:
                    print("FAIL ", label, " emit stateId=", emit_init.get("stateId"), " expected=", expected_state_id)
                    return false
                if emit_init["inputs"].get("xyzTex") != expected_xyz or emit_init["inputs"].get("velTex") != expected_vel or emit_init["inputs"].get("rgbaTex") != expected_rgba:
                    print("FAIL ", label, " emit inputs ", emit_init["inputs"])
                    return false
                if emit_init["outputs"].get("outXYZ") != expected_xyz or emit_init["outputs"].get("outVel") != expected_vel or emit_init["outputs"].get("outRGBA") != expected_rgba:
                    print("FAIL ", label, " emit outputs ", emit_init["outputs"])
                    return false
                if life_base["inputs"].get("xyzTex") != expected_xyz or life_base["inputs"].get("rgbaTex") != expected_rgba:
                    print("FAIL ", label, " life baseColor inputs ", life_base["inputs"])
                    return false
                if life_base["inputs"].get("baseColorTex") != "global_life_base_color_chain_0" or life_base["outputs"].get("fragColor") != "global_life_base_color_chain_0":
                    print("FAIL ", label, " life baseColor chain scope ", life_base)
                    return false
                if life_agent["inputs"].get("xyzTex") != expected_xyz or life_agent["inputs"].get("velTex") != expected_vel or life_agent["inputs"].get("rgbaTex") != expected_rgba:
                    print("FAIL ", label, " life agent inputs ", life_agent["inputs"])
                    return false
                if life_agent["outputs"].get("outXYZ") != expected_xyz or life_agent["outputs"].get("outVel") != expected_vel or life_agent["outputs"].get("outRGBA") != expected_rgba:
                    print("FAIL ", label, " life agent outputs ", life_agent["outputs"])
                    return false
                if life_agent["inputs"].get("dataTex") != "global_life_data_chain_0" or life_agent["outputs"].get("outData") != "global_life_data_chain_0" or life_agent["inputs"].get("baseColorTex") != "global_life_base_color_chain_0":
                    print("FAIL ", label, " life agent chain scope ", life_agent)
                    return false
                if render_diffuse["inputs"].get("trailTex") != "global_points_trail_chain_0" or render_diffuse["outputs"].get("fragColor") != "global_points_trail_chain_0":
                    print("FAIL ", label, " pointsRender trail scope ", render_diffuse)
                    return false
                for dep in deposits:
                    if dep["inputs"].get("xyzTex") != expected_xyz or dep["inputs"].get("rgbaTex") != expected_rgba or dep["outputs"].get("fragColor") != "global_points_trail_chain_0":
                        print("FAIL ", label, " deposit pass ", dep)
                        return false
                var specs: Dictionary = graph.get("textureSpecs", {})
                for key in [expected_xyz, expected_vel, expected_rgba, "global_life_data_chain_0", "global_life_base_color_chain_0", "global_points_trail_chain_0"]:
                    if not specs.has(key):
                        print("FAIL ", label, " missing textureSpec ", key)
                        return false
                return true

            func _init() -> void:
                var reg := EffectRegistry.new()
                reg.load_all()

                var labelled_src := 'search synth, points, render\\nseed 7\\nnoise().pointsEmit(_id: "emit").life().pointsRender().write(o0)\\nrender(o0)'
                var control_src := 'search synth, points, render\\nseed 7\\nnoise().pointsEmit().life().pointsRender().write(o0)\\nrender(o0)'

                var expected_scope := "id_emit@render.pointsEmit"
                var labelled_xyz := "global_xyz_" + expected_scope
                var labelled_vel := "global_vel_" + expected_scope
                var labelled_rgba := "global_rgba_" + expected_scope

                var g_labelled := _expand(labelled_src, reg)
                if not _verify_chain("labelled", g_labelled, labelled_xyz, labelled_vel, labelled_rgba, expected_scope):
                    quit(1); return
                var elem_keys: Dictionary = g_labelled.get("elementKeys", {})
                var emit_meta = elem_keys.get("emit")
                if not (emit_meta is Dictionary) or emit_meta.get("key") != expected_scope or emit_meta.get("op") != "render.pointsEmit":
                    print("FAIL labelled elementKeys.emit ", emit_meta)
                    quit(1); return
                var emit_state = emit_meta.get("state")
                if not (emit_state is Dictionary) or emit_state.get("global_xyz") != labelled_xyz or emit_state.get("global_vel") != labelled_vel or emit_state.get("global_rgba") != labelled_rgba:
                    print("FAIL labelled elementKeys.emit.state ", emit_state)
                    quit(1); return

                var ctrl_xyz := "global_xyz_node_1"
                var ctrl_vel := "global_vel_node_1"
                var ctrl_rgba := "global_rgba_node_1"
                var g_control := _expand(control_src, reg)
                if not _verify_chain("control", g_control, ctrl_xyz, ctrl_vel, ctrl_rgba, null):
                    quit(1); return
                if not g_control.get("elementKeys", {}).is_empty():
                    print("FAIL control elementKeys should be empty ", g_control.get("elementKeys"))
                    quit(1); return
                if labelled_xyz == ctrl_xyz or labelled_vel == ctrl_vel or labelled_rgba == ctrl_rgba:
                    print("FAIL labelled and control keys must differ")
                    quit(1); return

                print("LABELLED_EMITTER_LIFE: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("LABELLED_EMITTER_LIFE: PASS", res.stdout)


if __name__ == "__main__":
    unittest.main()
