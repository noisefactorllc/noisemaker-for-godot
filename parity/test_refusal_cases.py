#!/usr/bin/env python3
"""Headless Godot tests: the port refuses each program in parity/refusal-cases.json as the reference does.

A refusal case is a parity program that the reference refuses at the pinned revision. It is not a
rendered case. The golden mint (parity/export-and-render.mjs) checks that the reference still refuses
it at the listed stage with the listed codes; this test checks that the port does too.
"""

import json
import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))
CASES = json.loads((REPO / "parity" / "refusal-cases.json").read_text())


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class RefusalCaseTests(unittest.TestCase):
    def test_port_refuses_each_listed_program_with_the_reference_codes(self):
        self.assertTrue(CASES)
        programs = {name: (REPO / "parity" / "programs" / f"{name}.dsl").read_text() for name in CASES}
        script = textwrap.dedent("""
            extends SceneTree

            const Lexer := preload("res://addons/noisemaker/compiler/lang/lexer.gd")
            const Parser := preload("res://addons/noisemaker/compiler/lang/parser.gd")
            const Validator := preload("res://addons/noisemaker/compiler/lang/validator.gd")
            const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
            const Orchestrator := preload("res://addons/noisemaker/compiler/graph/orchestrator.gd")

            func _init() -> void:
                var reg := EffectRegistry.new()
                reg.load_all()
                var programs: Dictionary = JSON.parse_string(%s)
                var out := {}
                for name in programs:
                    var graph: Dictionary = Orchestrator.new(reg).build_graph(programs[name])
                    var ast = Parser.new().parse_tokens(Lexer.lex(programs[name]))
                    var codes := {}
                    for d in Validator.new(reg).validate(ast).get("diagnostics", []):
                        codes[d["code"]] = true
                    out[name] = {
                        "stage": graph["compileError"]["stage"] if graph.has("compileError") else null,
                        "codes": codes.keys(),
                    }
                print("REFUSALS:", JSON.stringify(out))
                quit(0)
        """) % json.dumps(json.dumps(programs))
        with tempfile.TemporaryDirectory(prefix="nm-godot-refusal-") as tmp:
            script_path = Path(tmp) / "refusal_test.gd"
            script_path.write_text(script)
            result = subprocess.run(
                [str(GODOT), "--headless", "--path", str(REPO / "godot"), "--script", str(script_path)],
                capture_output=True,
                text=True,
                timeout=60,
            )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        line = next((l for l in result.stdout.splitlines() if l.startswith("REFUSALS:")), None)
        self.assertIsNotNone(line, output)
        got = json.loads(line[len("REFUSALS:"):])
        for name, case in CASES.items():
            with self.subTest(program=name):
                self.assertEqual(got[name]["stage"], case["stage"], output)
                self.assertEqual(sorted(got[name]["codes"]), sorted(case["codes"]), output)


if __name__ == "__main__":
    unittest.main()
