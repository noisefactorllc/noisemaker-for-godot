#!/usr/bin/env python3
"""Headless Godot tests for the 2.x `shaders` 1.x edition pragma at all three precisions and P014."""

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class ShadersPragmaTests(unittest.TestCase):
    def _run_godot_script(self, script: str):
        with tempfile.TemporaryDirectory(prefix="nm-godot-pragma-") as tmp:
            script_path = Path(tmp) / "pragma_test.gd"
            script_path.write_text(textwrap.dedent(script))
            return subprocess.run(
                [str(GODOT), "--headless", "--path", str(REPO / "godot"), "--script", str(script_path)],
                capture_output=True,
                text=True,
                timeout=30,
            )

    def test_three_precisions_and_p014_rejections(self):
        script = """
            extends SceneTree

            const Lexer := preload("res://addons/noisemaker/compiler/lang/lexer.gd")
            const Parser := preload("res://addons/noisemaker/compiler/lang/parser.gd")
            const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
            const Orchestrator := preload("res://addons/noisemaker/compiler/graph/orchestrator.gd")

            func _init() -> void:
                var reg := EffectRegistry.new()
                reg.load_all()
                var orch := Orchestrator.new(reg)

                var cases := [
                    ["1", "major", "/1/"],
                    ["1.0", "minor", "/1.0/"],
                    ["1.0.353", "patch", "/1.0.353/"],
                ]
                for c in cases:
                    var src := "shaders %s\\nsearch synth\\nnoise().write(o0)\\nrender(o0)" % c[0]
                    var graph := orch.build_graph(src)
                    if graph.has("compileError"):
                        print("FAIL valid pragma ", c[0], " ", graph)
                        quit(1); return
                    var sh: Dictionary = graph.get("shaders", {})
                    if sh.get("raw") != c[0] or sh.get("precision") != c[1] or sh.get("cdnPrefix") != c[2] or int(sh.get("major", 0)) != 1:
                        print("FAIL pragma metadata ", c, " got=", sh)
                        quit(1); return

                # Absent pragma omits `shaders` key
                var plain := orch.build_graph("search synth\\nnoise().write(o0)\\nrender(o0)")
                if plain.has("shaders"):
                    print("FAIL plain program should not have shaders key")
                    quit(1); return

                # Invalid pragmas emit P014
                var bad_programs := [
                    "search synth\\nshaders 1\\nnoise().write(o0)\\nrender(o0)",
                    "shaders 1\\nshaders 1.0\\nsearch synth\\nnoise().write(o0)\\nrender(o0)",
                    "shaders 2\\nsearch synth\\nnoise().write(o0)\\nrender(o0)",
                    "shaders 1.0.01\\nsearch synth\\nnoise().write(o0)\\nrender(o0)",
                    "shaders 1. 0\\nsearch synth\\nnoise().write(o0)\\nrender(o0)",
                    "shaders\\nsearch synth\\nnoise().write(o0)\\nrender(o0)",
                ]
                for bad in bad_programs:
                    var p := Parser.new()
                    p.parse_tokens(Lexer.lex(bad))
                    if p.last_diagnostic == null or p.last_diagnostic.get("code") != "P014":
                        print("FAIL expected P014 for: ", bad, " got=", p.last_diagnostic)
                        quit(1); return

                print("SHADERS_PRAGMA: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("SHADERS_PRAGMA: PASS", res.stdout)


if __name__ == "__main__":
    unittest.main()
