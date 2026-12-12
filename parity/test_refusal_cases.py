#!/usr/bin/env python3
"""Check the current and legacy refusals using the edition selected by the compiler."""

import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))
CASES = json.loads((REPO / "parity" / "refusal-cases.json").read_text())


def refusal_programs(names):
    programs = {}
    for name in names:
        source = (REPO / "parity" / "programs" / f"{name}.dsl").read_text()
        lines = source.splitlines(keepends=True)
        start = next(i for i, line in enumerate(lines) if line.lstrip().startswith("search ")) + 1
        for form in ("current", "legacy"):
            directive = CASES[name][form]["directive"]
            programs[f"{name}:{form}"] = "".join(lines[:start] + [directive + "\n"] + lines[start:])
    return programs


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class RefusalCaseTests(unittest.TestCase):
    def test_port_refuses_each_listed_program_with_the_reference_codes(self):
        self.check_port(refusal_programs(CASES))

    def check_port(self, programs):
        self.assertTrue(programs)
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
                    var compiler := Orchestrator.new(reg)
                    var graph: Dictionary = compiler.build_graph(programs[name])
                    var ast = Parser.new().parse_tokens(Lexer.lex(programs[name]))
                    var active = reg
                    # The bundled edition is resolved and cached by this build_graph call.
                    var editions: Array = compiler._legacy_registry_cache.values()
                    if editions.size() != (1 if name.ends_with(":legacy") else 0):
                        push_error("Unexpected edition for " + name)
                        quit(1)
                        return
                    if not editions.is_empty():
                        active = editions[0]
                    var codes := {}
                    var errors := {}
                    for d in Validator.new(active).validate(ast).get("diagnostics", []):
                        codes[d["code"]] = true
                        if d["severity"] == "error":
                            errors[d["code"]] = true
                    out[name] = {
                        "stage": graph["compileError"]["stage"] if graph.has("compileError") else null,
                        "codes": codes.keys(),
                        "errors": errors.keys(),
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
        self.assertEqual(set(got), set(programs), output)
        for key in programs:
            name, form = key.split(":")
            expected = CASES[name][form]
            self.assertEqual(got[key]["stage"], expected["stage"], output)
            for field in ("codes", "errors"):
                self.assertEqual(sorted(got[key][field]), sorted(expected[field]), output)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--check-reference"]:
        programs = refusal_programs(sys.argv[2:])
        subprocess.run(["node", str(REPO / "parity/refusal-parity.mjs")],
                       input=json.dumps(programs), text=True, timeout=90, check=True)
        RefusalCaseTests().check_port(programs)
        print("Verified reference and Godot refusals:", ", ".join(programs))
    else:
        unittest.main()
