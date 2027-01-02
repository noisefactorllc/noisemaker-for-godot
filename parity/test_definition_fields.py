#!/usr/bin/env python3
"""Headless Godot tests for 2.x effect definition fields, inheritsSeed, and Portable v2 version validation."""

import json
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))


def palette_keys():
    source = (REPO / "godot" / "addons" / "noisemaker" / "compiler" / "lang" / "enums.gd").read_text()
    block = source.split("const PALETTE_KEYS := [", 1)[1].split("]", 1)[0]
    return re.findall(r'"([^"]+)"', block)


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
                        "radius": {"type": "float", "default": 2.0, "uniform": "radius"},
                        "shape": {"type": "int", "default": 0, "uniform": "shape", "choices": {"Round:": None, "circle": 0, "oval": 1, "Sharp:": None, "square": 2}, "displayOrder": ["Sharp:", "square", "Round:", "oval", "circle"]},
                        "palette": {"type": "palette", "default": 0, "uniform": "palette", "enum": "palette", "displayOrder": PALETTE_ORDER},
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

            func _display_order(order) -> Dictionary:
                var d := _make_v2("badOrder")
                d["globals"]["shape"]["displayOrder"] = order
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

                # Positive authoritative samplingRadius expressions and tiling: "none" with state
                var good_tiling := [
                    _make_v2("goodPx", {"samplingRadius": {"px": 8, "renderScale": true}}),
                    _make_v2("goodParam", {"samplingRadius": {"param": "radius", "scale": 2.0, "add": 1.0, "min": 0, "max": 32, "abs": true, "renderScale": false}}),
                    _make_v2("goodComb", {"samplingRadius": {"max": [{"px": 4}, {"sum": [{"param": "radius"}, {"prod": [{"px": 2}, 3]}]}]}}),
                ]
                var good_none := _make_v2("goodNoneState", {
                    "tiling": "none",
                    "tilingReason": "persistent simulation state",
                    "textures": {"stateTex": {"width": "screen", "height": "screen", "persistent": true}},
                })
                good_none.erase("samplingRadius")
                good_tiling.append(good_none)
                for g in good_tiling:
                    var gerr := EffectRegistry.validate_definition_fields(g)
                    if not gerr.is_empty():
                        print("FAIL expected valid for ", g["func"], " err=", gerr)
                        quit(1); return

                var deep_sr := {"px": 1}
                for _i in range(9):
                    deep_sr = {"max": [deep_sr]}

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
                    _make_v2("badExactBool", {"tiling": "exact", "samplingRadius": false}),
                    _make_v2("badSrMixed", {"samplingRadius": {"px": 2, "param": "radius"}}),
                    _make_v2("badSrPxKey", {"samplingRadius": {"px": 2, "extra": 1}}),
                    _make_v2("badSrUnknownParam", {"samplingRadius": {"param": "missingParam"}}),
                    _make_v2("badSrMinGtMax", {"samplingRadius": {"param": "radius", "min": 10, "max": 5}}),
                    _make_v2("badSrNegMin", {"samplingRadius": {"param": "radius", "min": -1}}),
                    _make_v2("badSrCombExtra", {"samplingRadius": {"max": [{"px": 1}], "scale": 2}}),
                    _make_v2("badSrCombEmpty", {"samplingRadius": {"sum": []}}),
                    _make_v2("badSrDeep", {"samplingRadius": deep_sr}),
                    _make_v2("badTilePersist", {"tiling": "exact", "samplingRadius": 0, "textures": {"st": {"width": "screen", "height": "screen", "persistent": true}}}),
                    _make_v2("badTileGlobal", {"tiling": "exact", "samplingRadius": 0, "textures": {"global_st": {"width": "screen", "height": "screen"}}}),
                    _make_v2("badTileFeedback", {"tiling": "exact", "samplingRadius": 0, "passes": {"main": {"program": "main", "inputs": {"p": "feedback"}, "outputs": {"fragColor": "outputTex"}}}}),
                    _make_v2("badTileDrawMode", {"tiling": "exact", "samplingRadius": 0, "passes": {"main": {"program": "main", "drawMode": "points", "inputs": {}, "outputs": {"fragColor": "outputTex"}}}}),
                    _display_order(1),
                    _display_order([]),
                    _display_order(["square", 2]),
                    _display_order(["square", "oval", "circle", "hexagon"]),
                    _display_order(["square", "square", "oval", "circle"]),
                    _display_order(["square", "oval"]),
                    _display_order([" :", "square", "oval", "circle"]),
                    _display_order(["A:", "square", "A:", "oval", "circle"]),
                    _display_order(["A:", "B:", "square", "oval", "circle"]),
                    _display_order(["square", "oval", "circle", "Tail:"]),
                    _make_v2("badOrderNoChoices", {"globals": {"r": {"type": "float", "default": 1.0, "displayOrder": ["a"]}}}),
                    _make_v2("badOrderEnum", {"globals": {"p": {"type": "palette", "default": 0, "enum": "palette", "displayOrder": ["none"]}}}),
                    _make_v2("badTileHistory", {"tiling": "exact", "samplingRadius": 0, "textures": {"buf": {"width": "screen", "height": "screen"}}, "passes": {"step": {"program": "main", "inputs": {"p": "buf"}, "outputs": {"fragColor": "buf"}}, "out": {"program": "main", "inputs": {"s": "buf"}, "outputs": {"fragColor": "outputTex"}}}}),
                ]
                for b in bad:
                    var err := EffectRegistry.validate_definition_fields(b)
                    reg._register_effect(b)
                    if err.is_empty() or reg.get_effect("user." + str(b["func"])) != null:
                        print("FAIL expected refusal for ", b["func"], " err=", err)
                        quit(1); return

                # Version boundaries: a declared format requires an exact integer version, and
                # formatVersion must be an exact int (bools are rejected despite int(true) == 1).
                var no_ver := _make_v2("badVersionMissing")
                no_ver.erase("version")
                var bool_ver := _make_v2("badVersionBool")
                bool_ver["version"] = true
                var bool_fver := _make_v2("badFormatVersionBool")
                bool_fver["formatVersion"] = true
                for b in [no_ver, bool_ver, bool_fver]:
                    var ver_err := EffectRegistry.validate_definition_fields(b)
                    reg._register_effect(b)
                    if ver_err.is_empty() or reg.get_effect("user." + str(b["func"])) != null:
                        print("FAIL expected version refusal for ", b["func"], " err=", ver_err)
                        quit(1); return

                print("DEFINITION_FIELDS: PASS")
                quit(0)
        """
        # A palette displayOrder names every std palette, in any order (here reversed).
        palette_order = list(reversed(palette_keys()))
        script = script.replace("None", "null").replace("PALETTE_ORDER", json.dumps(palette_order))
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("DEFINITION_FIELDS: PASS", res.stdout)


if __name__ == "__main__":
    unittest.main()
