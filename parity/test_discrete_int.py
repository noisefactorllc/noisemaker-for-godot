#!/usr/bin/env python3
"""Headless Godot tests for 2.x exact f32 discrete integer coercion, S016, and UBO packing."""

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class DiscreteIntTests(unittest.TestCase):
    def _run_godot_script(self, script: str):
        with tempfile.TemporaryDirectory(prefix="nm-godot-int-") as tmp:
            script_path = Path(tmp) / "int_test.gd"
            script_path.write_text(textwrap.dedent(script))
            return subprocess.run(
                [str(GODOT), "--headless", "--path", str(REPO / "godot"), "--script", str(script_path)],
                capture_output=True,
                text=True,
                timeout=30,
            )

    def test_math_round_bounds_and_s016_validator(self):
        script = """
            extends SceneTree

            const DiscreteInt := preload("res://addons/noisemaker/compiler/lang/discrete_int.gd")
            const Lexer := preload("res://addons/noisemaker/compiler/lang/lexer.gd")
            const Parser := preload("res://addons/noisemaker/compiler/lang/parser.gd")
            const Validator := preload("res://addons/noisemaker/compiler/lang/validator.gd")
            const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")

            func _compile(src: String, reg) -> Dictionary:
                var p := Parser.new()
                var ast := p.parse_tokens(Lexer.lex(src))
                return Validator.new(reg).validate(ast)

            func _init() -> void:
                # Math.round tie-breaking: -2.5 -> -2, 2.5 -> 3
                if DiscreteInt.round_discrete_canonical(-2.5) != -2:
                    print("FAIL -2.5")
                    quit(1); return
                if DiscreteInt.round_discrete_canonical(2.5) != 3:
                    print("FAIL 2.5")
                    quit(1); return
                if DiscreteInt.round_discrete_canonical(0.49999999999999994) != 0:
                    print("FAIL 0.49999999999999994")
                    quit(1); return
                if DiscreteInt.round_discrete_canonical(-0.5000000000000001) != -1:
                    print("FAIL -0.5000000000000001")
                    quit(1); return
                var hi_half := DiscreteInt.coerce_discrete_int(16777215.5)
                if hi_half["ok"]:
                    print("FAIL 16777215.5 accepted")
                    quit(1); return
                var lo_half := DiscreteInt.coerce_discrete_int(-16777215.5)
                if not lo_half["ok"] or lo_half["value"] != -16777215:
                    print("FAIL -16777215.5 ", lo_half)
                    quit(1); return
                var bool_res := DiscreteInt.coerce_discrete_int(true)
                if bool_res["ok"] or bool_res["reason"] != "non-finite":
                    print("FAIL bool accepted ", bool_res)
                    quit(1); return
                if not DiscreteInt.is_valid_discrete_int_bound(16777215):
                    print("FAIL bound 2^24-1")
                    quit(1); return
                if DiscreteInt.is_valid_discrete_int_bound(16777216):
                    print("FAIL bound 2^24 accepted")
                    quit(1); return

                var reg := EffectRegistry.new()
                reg.load_all()

                # Valid rounding on int param: noise(speed: 2.5) -> 3, noise(speed: -2.5) -> -2
                var res_pos := _compile("search synth\\nnoise(speed: 2.5).write(o0)\\nrender(o0)", reg)
                if not res_pos["diagnostics"].is_empty() or res_pos["plans"][0]["chain"][0]["args"]["speed"] != 3:
                    print("FAIL speed 2.5 ", res_pos["diagnostics"], res_pos["plans"][0]["chain"][0]["args"]["speed"])
                    quit(1); return
                var res_neg := _compile("search synth\\nnoise(speed: -2.5).write(o0)\\nrender(o0)", reg)
                if not res_neg["diagnostics"].is_empty() or res_neg["plans"][0]["chain"][0]["args"]["speed"] != -2:
                    print("FAIL speed -2.5 ", res_neg["diagnostics"], res_neg["plans"][0]["chain"][0]["args"]["speed"])
                    quit(1); return

                # S016 on magnitude >= 2^24
                var res_hi := _compile("search synth\\nnoise(loopOffset: 16777216).write(o0)\\nrender(o0)", reg)
                var has_s016 := false
                for d in res_hi["diagnostics"]:
                    if d.get("code") == "S016":
                        has_s016 = true
                if not has_s016:
                    print("FAIL expected S016 on 2^24 ", res_hi["diagnostics"])
                    quit(1); return

                # S016 on negative 2^24
                var res_lo := _compile("search synth\\nnoise(loopOffset: -16777216).write(o0)\\nrender(o0)", reg)
                var has_neg_s016 := false
                for d in res_lo["diagnostics"]:
                    if d.get("code") == "S016":
                        has_neg_s016 = true
                if not has_neg_s016:
                    print("FAIL expected S016 on -2^24 ", res_lo["diagnostics"])
                    quit(1); return

                print("DISCRETE_INT_VALIDATOR: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("DISCRETE_INT_VALIDATOR: PASS", res.stdout)

    def test_backend_ubo_packing_rounds_clamps_and_refuses_overflow(self):
        script = """
            extends SceneTree

            func _init() -> void:
                var backend_script = load("res://addons/noisemaker/runtime/nm_backend.gd")
                var backend = backend_script.new()
                var layout := {"seed": {"slot": 0, "components": "x"}, "speed": {"slot": 0, "components": "y"}}
                var globals := {
                    "seed": {"type": "int", "default": 1, "min": 1, "max": 100, "uniform": "seed"},
                    "speed": {"type": "int", "default": 0, "min": -10, "max": 10, "uniform": "speed"},
                }
                var bytes: PackedByteArray = backend.pack_with_layout(layout, globals, {"uniforms": {"seed": 2.5, "speed": -2.5}})
                if bytes.size() != 16 or not backend.last_pack_error.is_empty():
                    print("FAIL pack valid ", bytes.size(), " err=", backend.last_pack_error)
                    quit(1); return
                var packed := bytes.to_float32_array()
                if packed[0] != 3.0 or packed[1] != -2.0:
                    print("FAIL packed values ", packed)
                    quit(1); return

                # Clamp after rounding: 12.6 -> 13 -> clamped to 10
                var clamped_bytes: PackedByteArray = backend.pack_with_layout(layout, globals, {"uniforms": {"seed": 1, "speed": 12.6}})
                var clamped := clamped_bytes.to_float32_array()
                if clamped[1] != 10.0:
                    print("FAIL clamped value ", clamped[1])
                    quit(1); return

                # Magnitude >= 2^24 is refused
                var bad: PackedByteArray = backend.pack_with_layout(layout, globals, {"uniforms": {"seed": 16777216, "speed": 0}})
                if bad.size() != 0 or backend.last_pack_error.is_empty():
                    print("FAIL expected refusal for 2^24")
                    quit(1); return

                print("DISCRETE_INT_UBO: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("DISCRETE_INT_UBO: PASS", res.stdout)


if __name__ == "__main__":
    unittest.main()
