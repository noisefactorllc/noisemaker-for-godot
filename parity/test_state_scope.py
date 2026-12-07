#!/usr/bin/env python3
"""Headless Godot tests for 2.x state scope isolation, cooperatingGroups, and _id keying."""

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class StateScopeTests(unittest.TestCase):
    def _run_godot_script(self, script: str):
        with tempfile.TemporaryDirectory(prefix="nm-godot-scope-") as tmp:
            script_path = Path(tmp) / "scope_test.gd"
            script_path.write_text(textwrap.dedent(script))
            return subprocess.run(
                [str(GODOT), "--headless", "--path", str(REPO / "godot"), "--script", str(script_path)],
                capture_output=True,
                text=True,
                timeout=30,
            )

    def test_private_globals_isolate_cooperating_groups_share_and_id_keys_state(self):
        script = """
            extends SceneTree

            const Lexer := preload("res://addons/noisemaker/compiler/lang/lexer.gd")
            const Parser := preload("res://addons/noisemaker/compiler/lang/parser.gd")
            const Validator := preload("res://addons/noisemaker/compiler/lang/validator.gd")
            const Expander := preload("res://addons/noisemaker/compiler/graph/expander.gd")
            const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")

            func _expand(src: String, reg) -> Dictionary:
                var p := Parser.new()
                var ast := p.parse_tokens(Lexer.lex(src))
                var v := Validator.new(reg).validate(ast)
                if not v["diagnostics"].is_empty():
                    return {"_diag": v["diagnostics"]}
                return Expander.new(reg).expand(v)

            func _init() -> void:
                var reg := EffectRegistry.new()
                reg.load_all()

                # Two different effects naming the same global_ca_state isolate on 2.x, share under shaders 1.
                var r1 := reg.register_portable_effect({
                    "name": "ca2d", "func": "ca2d", "namespace": "user", "starter": true,
                    "textures": {"global_ca_state": {"width": 64, "height": 64, "format": "rgba16f"}},
                    "globals": {},
                    "passes": [
                        {"name": "step", "program": "main", "inputs": {"s": "global_ca_state"}, "outputs": {"fragColor": "global_ca_state"}},
                        {"name": "out", "program": "main", "inputs": {"s": "global_ca_state"}, "outputs": {"fragColor": "outputTex"}},
                    ],
                })
                var r2 := reg.register_portable_effect({
                    "name": "ca3d", "func": "ca3d", "namespace": "user", "starter": false,
                    "textures": {"global_ca_state": {"width": 64, "height": 64, "format": "rgba16f"}},
                    "globals": {},
                    "passes": [
                        {"name": "step", "program": "main", "inputs": {"inputTex": "inputTex", "s": "global_ca_state"}, "outputs": {"fragColor": "global_ca_state"}},
                        {"name": "out", "program": "main", "inputs": {"s": "global_ca_state"}, "outputs": {"fragColor": "outputTex"}},
                    ],
                })
                if not r1["ok"] or not r2["ok"]:
                    print("FAIL register ca2d/ca3d ", r1, r2)
                    quit(1); return

                var e2x := _expand("search user\\nca2d().ca3d().write(o0)\\nrender(o0)", reg)
                if e2x.has("_diag") or e2x["passes"][0]["outputs"]["fragColor"] != "global_ca_state_chain_0" or e2x["passes"][2]["outputs"]["fragColor"] != "global_ca_state_chain_0_node_1":
                    print("FAIL 2.x isolation ", e2x)
                    quit(1); return

                var e1x := _expand("shaders 1\\nsearch user\\nca2d().ca3d().write(o0)\\nrender(o0)", reg)
                if e1x.has("_diag") or e1x["passes"][0]["outputs"]["fragColor"] != "global_ca_state_chain_0" or e1x["passes"][2]["outputs"]["fragColor"] != "global_ca_state_chain_0":
                    print("FAIL 1.x fallback ", e1x)
                    quit(1); return

                # Cooperating groups share and key by owner's _id:
                reg.register_portable_effect({
                    "name": "fieldOwner", "func": "fieldOwner", "namespace": "user", "starter": true,
                    "cooperatingGroups": [{"group": "flowField", "role": "owner", "resources": {"global_flow": "read-write"}}],
                    "textures": {"global_flow": {"width": {"param": "grid", "default": 64}, "height": 64, "format": "rgba16f"}},
                    "globals": {"grid": {"type": "int", "default": 64, "uniform": "grid"}},
                    "passes": [
                        {"name": "write", "program": "main", "inputs": {}, "outputs": {"fragColor": "global_flow"}},
                        {"name": "out", "program": "main", "inputs": {"f": "global_flow"}, "outputs": {"fragColor": "outputTex"}},
                    ],
                })
                reg.register_portable_effect({
                    "name": "fieldReader", "func": "fieldReader", "namespace": "user", "starter": false,
                    "cooperatingGroups": [{"group": "flowField", "role": "reader", "resources": {"global_flow": "read"}}],
                    "globals": {},
                    "passes": [
                        {"name": "read", "program": "main", "inputs": {"inputTex": "inputTex", "f": "global_flow"}, "outputs": {"fragColor": "outputTex"}},
                    ],
                })
                var ecoop := _expand('search user\\nfieldOwner(_id: "sim").fieldReader().write(o0)\\nrender(o0)', reg)
                var exp_key := "id_sim@user.fieldOwner"
                var exp_tex := "global_flow_" + exp_key
                if ecoop.has("_diag") or ecoop["passes"][0]["outputs"]["fragColor"] != exp_tex or ecoop["passes"][2]["inputs"]["f"] != exp_tex or ecoop["passes"][0].get("stateId") != exp_key:
                    print("FAIL coop _id ", ecoop)
                    quit(1); return
                if ecoop.get("cooperatingBindings", []).size() != 1:
                    print("FAIL cooperatingBindings ", ecoop.get("cooperatingBindings"))
                    quit(1); return

                # Backend mesh texture helper strips _id_ scope as well as _chain_
                var backend_script = load("res://addons/noisemaker/runtime/nm_backend.gd")
                var backend = backend_script.new()
                if "global_mesh0_positions_id_m0@render.meshLoader".get_slice("_chain_", 0).get_slice("_id_", 0) != "global_mesh0_positions":
                    print("FAIL mesh _id_ strip")
                    quit(1); return

                print("STATE_SCOPE: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("STATE_SCOPE: PASS", res.stdout)


if __name__ == "__main__":
    unittest.main()
