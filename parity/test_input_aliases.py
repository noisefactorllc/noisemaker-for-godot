#!/usr/bin/env python3
"""Headless Godot tests for 2.x renamed inputs, ALIAS_EOL_DATE (2028-06-01), MIGRATION_ENTRIES, and draw keys."""

import os
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class InputAliasesTests(unittest.TestCase):
    def _run_godot_script(self, script: str):
        with tempfile.TemporaryDirectory(prefix="nm-godot-alias-") as tmp:
            script_path = Path(tmp) / "alias_test.gd"
            script_path.write_text(textwrap.dedent(script))
            return subprocess.run(
                [str(GODOT), "--headless", "--path", str(REPO / "godot"), "--script", str(script_path)],
                capture_output=True,
                text=True,
                timeout=30,
            )

    def test_migration_entries_draw_keys_and_2028_alias_eol(self):
        script = """
            extends SceneTree

            const Migration := preload("res://addons/noisemaker/compiler/lang/migration.gd")
            const Lexer := preload("res://addons/noisemaker/compiler/lang/lexer.gd")
            const Parser := preload("res://addons/noisemaker/compiler/lang/parser.gd")
            const Validator := preload("res://addons/noisemaker/compiler/lang/validator.gd")
            const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")

            func _init() -> void:
                if Migration.ALIAS_EOL_DATE != "2028-06-01" or Validator.ALIAS_EOL_DATE != "2028-06-01":
                    print("FAIL ALIAS_EOL_DATE")
                    quit(1); return
                if Migration.MIGRATION_REVISION != 5 or Migration.MIGRATION_ENTRIES.size() != 55:
                    print("FAIL MIGRATION_ENTRIES count=", Migration.MIGRATION_ENTRIES.size())
                    quit(1); return
                if Migration.draw_key_effect_name("mixer.coalesce") != "classicNoisedeck.coalesce":
                    print("FAIL draw_key_effect_name")
                    quit(1); return
                if Migration.moved_effect_target("classicNoisedeck.refract") != "filter.refract":
                    print("FAIL moved_effect_target")
                    quit(1); return
                if Migration.draw_key_param_name("mixer.coalesce", "blendTex") != "tex":
                    print("FAIL draw_key_param_name coalesce")
                    quit(1); return
                if Migration.draw_key_param_name("filter.lighting", "heightTex") != "heightMap":
                    print("FAIL draw_key_param_name lighting")
                    quit(1); return
                if Migration.draw_key_param_name("mixer.mashup", "baseTex") != "source":
                    print("FAIL draw_key_param_name mashup")
                    quit(1); return
                if Migration.draw_key_param_name("synth3d.cellularAutomata3d", "seedVol") != "source":
                    print("FAIL draw_key_param_name ca3d")
                    quit(1); return

                # Alias resolution in validator emits S007 with 2028-06-01 and remaps to canonical input
                var reg := EffectRegistry.new()
                reg.load_all()
                reg._param_aliases["filter.lighting"] = {"heightMap": "heightTex"}
                var p := Parser.new()
                var ast := p.parse_tokens(Lexer.lex("search synth, filter\\nnoise().lighting(heightMap: read(o1)).write(o0)\\nrender(o0)"))
                var v := Validator.new(reg).validate(ast)
                var has_s007 := false
                for d in v["diagnostics"]:
                    if d.get("code") == "S007" and str(d.get("message", "")).contains("2028-06-01"):
                        has_s007 = true
                if not has_s007:
                    print("FAIL expected S007 with 2028-06-01 ", v["diagnostics"])
                    quit(1); return

                print("INPUT_ALIASES: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("INPUT_ALIASES: PASS", res.stdout)


if __name__ == "__main__":
    unittest.main()
