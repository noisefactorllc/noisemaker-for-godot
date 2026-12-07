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

                reg.register_portable_effect({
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
                reg.register_portable_effect({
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
                var e1x := _expand("shaders 1\\nsearch user\\nemitSurf(heightTex: read(o1)).behaveSurf().write(o0)\\nrender(o0)", reg)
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


if __name__ == "__main__":
    unittest.main()
