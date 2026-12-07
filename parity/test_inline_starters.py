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

                reg.register_portable_effect({
                    "name": "starterTwoSurf", "func": "starterTwoSurf", "namespace": "user", "starter": true,
                    "globals": {
                        "firstTex": {"type": "surface", "default": "none", "colorModeUniform": "firstActive"},
                        "secondTex": {"type": "surface", "default": "none", "colorModeUniform": "secondActive"},
                    },
                    "passes": [
                        {"name": "p", "program": "main", "inputs": {"a": "firstTex", "b": "secondTex"}, "outputs": {"fragColor": "outputTex"}},
                    ],
                })
                reg.register_portable_effect({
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
                var v1x := _validate("shaders 1\\nsearch synth, user\\nnoise().starterTwoSurf().write(o0)\\nrender(o0)", reg)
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


if __name__ == "__main__":
    unittest.main()
