#!/usr/bin/env python3
"""Headless Godot tests for 2.x effect definition fields, inheritsSeed, and Portable v2 version validation."""

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class DefinitionFieldsTests(unittest.TestCase):
    def _run_godot_script(self, script: str):
        with tempfile.TemporaryDirectory(prefix="nm-godot-defs-") as tmp:
            script_path = Path(tmp) / "defs_test.gd"
            script_path.write_text(textwrap.dedent(script))
            return subprocess.run(
                [str(GODOT), "--headless", "--path", str(REPO / "godot"), "--script", str(script_path)],
                capture_output=True,
                text=True,
                timeout=30,
            )

    def test_portable_v2_fields_and_version_refusal(self):
        script = """
            extends SceneTree

            const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")

            func _make_v2(fn_name: String, overrides: Dictionary = {}) -> Dictionary:
                var d := {
                    "format": EffectRegistry.PORTABLE_FORMAT,
                    "version": EffectRegistry.PORTABLE_VERSION,
                    "namespace": "user",
                    "name": fn_name,
                    "func": fn_name,
                    "loopLevel": "exact",
                    "tiling": "overlap",
                    "samplingRadius": {"param": "radius", "scale": 1.0},
                    "includes": ["shared/hash.glsl"],
                    "globals": {
                        "radius": {"type": "float", "default": 2.0, "uniform": "radius", "displayOrder": 1},
                        "noiseSeed": {"type": "int", "default": 1, "uniform": "noiseSeed", "inheritsSeed": true},
                        "maskTex": {"type": "surface", "default": "none", "unset": "black"},
                    },
                    "passes": {
                        "main": {"program": "main", "inputs": {}, "outputs": {"fragColor": "outputTex"}},
                    },
                }
                for k in overrides:
                    d[k] = overrides[k]
                return d

            func _init() -> void:
                var reg := EffectRegistry.new()
                reg.load_all()

                if reg.has_method("register_portable_effect"):
                    print("FAIL unexpected register_portable_effect public API")
                    quit(1); return

                var valid_def := _make_v2("v2Valid")
                if not EffectRegistry.validate_definition_fields(valid_def).is_empty():
                    print("FAIL valid v2 ", EffectRegistry.validate_definition_fields(valid_def))
                    quit(1); return
                reg._register_effect(valid_def)
                var def = reg.get_effect("user.v2Valid")
                if def == null:
                    print("FAIL _register_effect did not register valid v2")
                    quit(1); return
                if EffectRegistry.effective_loop_level(def) != "exact" or EffectRegistry.effective_loop_level({}) != "noise":
                    print("FAIL loopLevel")
                    quit(1); return
                if not EffectRegistry.is_seed_param("seed") or not EffectRegistry.is_seed_param("noiseSeed", def["globals"]["noiseSeed"]) or EffectRegistry.is_seed_param("radius", def["globals"]["radius"]):
                    print("FAIL inheritsSeed")
                    quit(1); return
                if def["passes"].size() != 1 or def["passes"][0]["name"] != "main":
                    print("FAIL named passes normalization")
                    quit(1); return

                # Unsupported versions / format / fields must fail closed at _register_effect
                var bad := [
                    _make_v2("badV3", {"version": 3}),
                    _make_v2("badV1", {"version": 1}),
                    _make_v2("badFmt", {"format": "other"}),
                    _make_v2("badFV3", {"formatVersion": 3}),
                    _make_v2("badFV0", {"formatVersion": 0}),
                    _make_v2("badLoop", {"loopLevel": "periodic"}),
                    _make_v2("badTiling", {"tiling": "mirrored"}),
                    _make_v2("badNoneReason", {"tiling": "none", "tilingReason": "  "}),
                    _make_v2("badInc", {"includes": ["../escape.glsl"]}),
                    _make_v2("badSeedFalse", {"globals": {"s": {"type": "int", "default": 1, "inheritsSeed": false}}}),
                    _make_v2("badUnsetType", {"globals": {"x": {"type": "float", "default": 1.0, "unset": "black"}}}),
                    _make_v2("badUnsetVal", {"globals": {"x": {"type": "surface", "default": "none", "unset": "bad"}}}),
                ]
                for b in bad:
                    var err := EffectRegistry.validate_definition_fields(b)
                    reg._register_effect(b)
                    if err.is_empty() or reg.get_effect("user." + str(b["func"])) != null:
                        print("FAIL expected refusal for ", b["func"], " err=", err)
                        quit(1); return

                print("DEFINITION_FIELDS: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("DEFINITION_FIELDS: PASS", res.stdout)


if __name__ == "__main__":
    unittest.main()
