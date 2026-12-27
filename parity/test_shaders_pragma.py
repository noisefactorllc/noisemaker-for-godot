#!/usr/bin/env python3
"""Headless Godot tests for the 2.x `shaders` 1.x edition pragma, P014, and authentic pinned bundles."""

import json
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

    def test_gamut_header_and_graph(self):
        script = r"""
            extends SceneTree

            const Lexer := preload("res://addons/noisemaker/compiler/lang/lexer.gd")
            const Parser := preload("res://addons/noisemaker/compiler/lang/parser.gd")
            const Validator := preload("res://addons/noisemaker/compiler/lang/validator.gd")
            const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
            const Orchestrator := preload("res://addons/noisemaker/compiler/graph/orchestrator.gd")

            func _init() -> void:
                var parser := Parser.new()
                var head := "search synth\n"
                var body := "noise().write(o0)\nrender(o0)"
                var src := head + "// color\ngamut p3;; seed 7\n" + body
                var ast := parser.parse_tokens(Lexer.lex(src))
                if parser.last_diagnostic != null or ast.get("gamut") != {"value": "p3", "loc": {"line": 3, "col": 1}}:
                    print("FAIL gamut AST ", parser.last_diagnostic)
                    quit(1); return
                if ast.get("directiveComments", {}).get("gamut") != ["// color"]:
                    print("FAIL gamut comments")
                    quit(1); return
                var reg := EffectRegistry.new()
                reg.load_all()
                var validated := Validator.new(reg).validate(ast)
                var orch := Orchestrator.new(reg)
                var graph := orch.build_graph(src)
                if validated.get("gamut") != "p3" or graph.get("gamut") != "p3" or graph.get("seed") != 7:
                    print("FAIL gamut pass-through ", graph.get("compileError"))
                    quit(1); return
                var plain := parser.parse_tokens(Lexer.lex(head + body))
                if plain.has("gamut") or Validator.new(reg).validate(plain).has("gamut") or orch.build_graph(head + body).get("gamut") != null:
                    print("FAIL gamut leaked into another program")
                    quit(1); return
                for stmt in ["gamut().write(o0)", "gamut.noise().write(o0)"]:
                    parser.parse_tokens(Lexer.lex(head + stmt))
                    if parser.last_diagnostic != null and parser.last_diagnostic.code == "P012":
                        print("FAIL directive lookahead ", stmt)
                        quit(1); return
                for item in [
                    ["gamut p3\n" + head + body, 1, 1],
                    [head + "gamut srgb\n" + body, 2, 7],
                    [head + "gamut 3\n" + body, 2, 7],
                    [head + "gamut\n" + body, 3, 1],
                    [head + "gamut p3\ngamut p3\n" + body, 3, 1],
                    [head + "let x = 1\ngamut p3\n" + body, 3, 1],
                    [head + "camera()\ngamut p3\n" + body, 3, 1],
                    [head + "noise().write(o0)\ngamut p3\nrender(o0)", 3, 1],
                ]:
                    parser.parse_tokens(Lexer.lex(item[0]))
                    var d = parser.last_diagnostic
                    if d == null or d.code != "P012" or d.location != {"line": item[1], "column": item[2]}:
                        print("FAIL P012 ", item, " ", d)
                        quit(1); return
                print("PASS gamut")
                quit(0)
        """
        result = self._run_godot_script(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("PASS gamut", result.stdout)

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

                # Syntax parses major, minor, and patch forms (including unbundled ones at parse time).
                var syntax_cases := [
                    ["1", "major", "/1/"],
                    ["1.0", "minor", "/1.0/"],
                    ["1.0.351", "patch", "/1.0.351/"],
                    ["1.5", "minor", "/1.5/"],
                    ["1.5.46", "patch", "/1.5.46/"],
                    ["1.12.400", "patch", "/1.12.400/"],
                ]
                for c in syntax_cases:
                    var src := "search synth\\nshaders %s\\nnoise().write(o0)\\nrender(o0)" % c[0]
                    var p := Parser.new()
                    var ast := p.parse_tokens(Lexer.lex(src))
                    if p.last_diagnostic != null:
                        print("FAIL parse pragma ", c[0], " ", p.last_diagnostic)
                        quit(1); return
                    var sh: Dictionary = ast.get("shaders", {})
                    if sh.get("raw") != c[0] or sh.get("precision") != c[1] or sh.get("cdnPrefix") != c[2] or int(sh.get("major", 0)) != 1:
                        print("FAIL pragma metadata ", c, " got=", sh)
                        quit(1); return

                # Bundled authentic 1.x releases compile on the default path.
                for ver in ["1", "1.0", "1.0.351", "1.5", "1.5.46"]:
                    var g := orch.build_graph("search synth\\nshaders %s\\nnoise().write(o0)\\nrender(o0)" % ver)
                    if g.has("compileError"):
                        print("FAIL default bundled compile ", ver, " ", g)
                        quit(1); return

                # Absent pragma omits `shaders` key
                var plain := orch.build_graph("search synth\\nnoise().write(o0)\\nrender(o0)")
                if plain.has("shaders") or plain.has("legacyEdition"):
                    print("FAIL plain program should not have shaders/legacyEdition keys")
                    quit(1); return

                # Invalid pragmas emit P014
                var bad_programs := [
                    "shaders 1\\nsearch synth\\nnoise().write(o0)\\nrender(o0)",
                    "search synth\\nshaders 1\\nshaders 1.0\\nnoise().write(o0)\\nrender(o0)",
                    "search synth\\nshaders 2\\nnoise().write(o0)\\nrender(o0)",
                    "search synth\\nshaders 99\\nnoise().write(o0)\\nrender(o0)",
                    "search synth\\nshaders 1.0.01\\nnoise().write(o0)\\nrender(o0)",
                    "search synth\\nshaders 1. 0\\nnoise().write(o0)\\nrender(o0)",
                    "search synth\\nshaders\\nnoise().write(o0)\\nrender(o0)",
                ]
                for bad in bad_programs:
                    var p := Parser.new()
                    p.parse_tokens(Lexer.lex(bad))
                    if p.last_diagnostic == null or p.last_diagnostic.get("code") != "P014":
                        print("FAIL expected P014 for: ", bad, " got=", p.last_diagnostic)
                        quit(1); return

                # Unsupported edition fails at the version token: line 2 (after `search`), col 9.
                var pe := Parser.new()
                pe.parse_tokens(Lexer.lex("search synth\\nshaders 99\\nnoise().write(o0)\\nrender(o0)"))
                var pe_diag = pe.last_diagnostic
                if pe_diag == null or pe_diag.get("code") != "P014" or pe_diag.get("location") != {"line": 2, "column": 9}:
                    print("FAIL expected P014 at version token for shaders 99 got=", pe_diag)
                    quit(1); return

                print("SHADERS_PRAGMA: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("SHADERS_PRAGMA: PASS", res.stdout)

    def test_default_bundled_pinned_releases_isolated_fail_closed_and_f11_opt_out(self):
        legacy_root = REPO / "godot" / "addons" / "noisemaker" / "legacy_shaders"
        r10351 = legacy_root / "releases" / "1.0.351"
        r1546 = legacy_root / "releases" / "1.5.46"

        with tempfile.TemporaryDirectory(prefix="nm-godot-empty-") as empty_tmp:
            script = f"""
                extends SceneTree

                const Lexer := preload("res://addons/noisemaker/compiler/lang/lexer.gd")
                const Parser := preload("res://addons/noisemaker/compiler/lang/parser.gd")
                const Validator := preload("res://addons/noisemaker/compiler/lang/validator.gd")
                const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
                const ShadersPragma := preload("res://addons/noisemaker/compiler/lang/shaders_pragma.gd")
                const Orchestrator := preload("res://addons/noisemaker/compiler/graph/orchestrator.gd")
                const Backend := preload("res://addons/noisemaker/runtime/nm_backend.gd")

                func _sha256_file(path: String) -> String:
                    var ctx := HashingContext.new()
                    ctx.start(HashingContext.HASH_SHA256)
                    var bytes := FileAccess.get_file_as_bytes(path)
                    ctx.update(bytes)
                    return ctx.finish().hex_encode()

                func _init() -> void:
                    var reg := EffectRegistry.new()
                    reg.load_all()
                    var baseline_ops := reg.ops_table().size()
                    var orch := Orchestrator.new(reg)
                    var backend := Backend.new()

                    # Real pinned Noisemaker 1.0.351 (b631fc2c) vs 1.5.46 (0c96a71a):
                    # render3d in 1.0.351 binds `analyticalGeo` in its render pass; 1.5.46 dropped it.
                    # renderLandscape3d/landscape.glsl has distinct authentic SHA-256 per release.
                    var sha_10351 := "d47aad436a6a1b7a9e34c3b38a8c59ebf43978c9ce4ca0e841d46acd2318d12a"
                    var sha_1546 := "6b7b1dfaa5a46a957c4bc8a2b6dee35a198946efe37a72fd60dd692814bf33f1"
                    var cases := [
                        ["1", "major", "/1/", "1.5.46", "0c96a71abdf2808309865741390d8dec71b87ba4", false, sha_1546],
                        ["1.5", "minor", "/1.5/", "1.5.46", "0c96a71abdf2808309865741390d8dec71b87ba4", false, sha_1546],
                        ["1.5.46", "patch", "/1.5.46/", "1.5.46", "0c96a71abdf2808309865741390d8dec71b87ba4", false, sha_1546],
                        ["1.0", "minor", "/1.0/", "1.0.351", "b631fc2c37d75f4cedbdc5e760486f7ecd3a2ca8", true, sha_10351],
                        ["1.0.351", "patch", "/1.0.351/", "1.0.351", "b631fc2c37d75f4cedbdc5e760486f7ecd3a2ca8", true, sha_10351],
                    ]
                    var seen_roots := {{}}
                    for c in cases:
                        var ver: String = c[0]
                        var prec: String = c[1]
                        var prefix: String = c[2]
                        var resolved_ver: String = c[3]
                        var expected_rev: String = c[4]
                        var expect_geo: bool = c[5]
                        var expected_sha: String = c[6]

                        var src := "search synth3d, render\\nshaders %s\\nnoise3d().render3d().write(o0)\\nrender(o0)" % ver
                        var graph := orch.build_graph(src)
                        if graph.has("compileError"):
                            print("FAIL default bundled build ", ver, " ", graph)
                            quit(1); return
                        var le: Dictionary = graph.get("legacyEdition", {{}})
                        if le.get("version") != ver or le.get("resolvedVersion") != resolved_ver or le.get("noisemakerRevision") != expected_rev or le.get("precision") != prec or le.get("cdnPrefix") != prefix:
                            print("FAIL legacyEdition metadata ", ver, " got=", le)
                            quit(1); return
                        var shd_dir := str(le.get("shadersDir", ""))
                        if shd_dir == "res://addons/noisemaker/shaders" or shd_dir.is_empty():
                            print("FAIL shadersDir must not be rolling built-in ", ver, " got=", shd_dir)
                            quit(1); return
                        seen_roots[resolved_ver] = shd_dir

                        var found_r3d := false
                        for p in graph["passes"]:
                            if p.get("func") == "render3d":
                                found_r3d = true
                                var has_geo: bool = (p.get("inputs", {{}}) as Dictionary).has("analyticalGeo")
                                if has_geo != expect_geo:
                                    print("FAIL render3d analyticalGeo mismatch for ", ver, " expected=", expect_geo, " got=", p["inputs"])
                                    quit(1); return
                        if not found_r3d:
                            print("FAIL missing render3d pass for ", ver)
                            quit(1); return

                        # Backend resolves real pinned shader bytes from the selected edition directory.
                        backend.apply_legacy_edition(graph)
                        var lpath := backend._effective_shaders_dir().path_join("effects/render/renderLandscape3d/landscape.glsl")
                        var got_sha := _sha256_file(lpath)
                        if got_sha != expected_sha:
                            print("FAIL landscape.glsl sha for ", ver, " expected=", expected_sha, " got=", got_sha)
                            quit(1); return
                        var loaded_def := backend._load_effect_def("render", "render3d")
                        var def_passes: Array = loaded_def.get("passes", [])
                        var def_has_geo := not def_passes.is_empty() and (def_passes[0].get("inputs", {{}}) as Dictionary).has("analyticalGeo")
                        if def_has_geo != expect_geo:
                            print("FAIL backend def analyticalGeo for ", ver)
                            quit(1); return

                        # 2.x registry must remain completely unmutated.
                        if reg.ops_table().size() != baseline_ops:
                            print("FAIL 2.x registry mutated by ", ver)
                            quit(1); return

                    if seen_roots["1.0.351"] == seen_roots["1.5.46"]:
                        print("FAIL 1.0.351 and 1.5.46 resolved to same shadersDir")
                        quit(1); return

                    # Host-supplied providers using real pinned release directories.
                    var providers := {{
                        "1": "{str(r1546)}",
                        "/1.0/": {{"root": "{str(r10351)}"}},
                        "1.0.351": func(_v, _p): return {{
                            "effectsDir": "{str(r10351 / 'effects')}",
                            "shadersDir": "{str(r10351 / 'shaders')}",
                        }},
                    }}
                    var g_p1 := orch.build_graph("search synth3d, render\\nshaders 1\\nnoise3d().render3d().write(o0)\\nrender(o0)", {{"legacyProviders": providers}})
                    var g_p10 := orch.build_graph("search synth3d, render\\nshaders 1.0\\nnoise3d().render3d().write(o0)\\nrender(o0)", {{"legacyProviders": providers}})
                    var g_p10351 := orch.build_graph("search synth3d, render\\nshaders 1.0.351\\nnoise3d().render3d().write(o0)\\nrender(o0)", {{"legacyProviders": providers}})
                    if g_p1.has("compileError") or g_p10.has("compileError") or g_p10351.has("compileError"):
                        print("FAIL host providers ", g_p1, g_p10, g_p10351)
                        quit(1); return

                    # Unavailable exact versions MUST fail closed on the default path (no builtin relabeling).
                    for missing_ver in ["1.12.400", "1.0.353", "1.0.999", "1.2"]:
                        var res_missing := orch.build_graph("search synth\\nshaders %s\\nnoise().write(o0)\\nrender(o0)" % missing_ver)
                        if not res_missing.has("compileError") or not str(res_missing["compileError"]).contains("ERR_LEGACY_EDITION_UNAVAILABLE"):
                            print("FAIL expected fail-closed for ", missing_ver, " got=", res_missing)
                            quit(1); return

                    # Definitions-only provider MUST fail closed (never silently default to rolling shaders).
                    var parsed_1546 := ShadersPragma.parse_shaders_edition("1.5.46")
                    var def_only := ShadersPragma.resolve_edition_source(parsed_1546, {{
                        "legacyProviders": {{"1.5.46": {{"effectsDir": "{str(r1546 / 'effects')}"}}}}
                    }})
                    if bool(def_only.get("ok", false)) or def_only.get("code") != "ERR_LEGACY_EDITION_UNAVAILABLE":
                        print("FAIL definitions-only provider must fail closed got=", def_only)
                        quit(1); return

                    var bad_shd := ShadersPragma.resolve_edition_source(parsed_1546, {{
                        "legacyProviders": {{"1.5.46": {{"effectsDir": "{str(r1546 / 'effects')}", "shadersDir": "{str(Path(empty_tmp) / 'missing_shaders')}"}}}}
                    }})
                    if bool(bad_shd.get("ok", false)) or bad_shd.get("code") != "ERR_LEGACY_EDITION_UNAVAILABLE":
                        print("FAIL missing shadersDir provider must fail closed got=", bad_shd)
                        quit(1); return

                    # Empty legacyProviders fails closed.
                    var missing_prov := orch.build_graph("search synth\\nshaders 1\\nnoise().write(o0)\\nrender(o0)", {{"legacyProviders": {{}}}})
                    if not missing_prov.has("compileError") or not str(missing_prov["compileError"]).contains("ERR_LEGACY_EDITION_UNAVAILABLE"):
                        print("FAIL expected fail-closed for empty providers got=", missing_prov)
                        quit(1); return

                    # 2.x emits S016 for out-of-range discrete int; shaders 1 opts out and clamps with S002.
                    var p2 := Parser.new()
                    var v2 := Validator.new(reg).validate(p2.parse_tokens(Lexer.lex("search synth\\nnoise(seed: 16777216).write(o0)\\nrender(o0)")))
                    var has_s016_2x := false
                    for d in v2["diagnostics"]:
                        if d.get("code") == "S016":
                            has_s016_2x = true
                    if not has_s016_2x:
                        print("FAIL expected S016 in 2.x got=", v2["diagnostics"])
                        quit(1); return

                    var p1 := Parser.new()
                    var v1 := Validator.new(reg).validate(p1.parse_tokens(Lexer.lex("search synth\\nshaders 1\\nnoise(seed: 16777216).write(o0)\\nrender(o0)")))
                    var has_s016_1x := false
                    var has_s002_1x := false
                    for d in v1["diagnostics"]:
                        if d.get("code") == "S016":
                            has_s016_1x = true
                        if d.get("code") == "S002":
                            has_s002_1x = true
                    if has_s016_1x or not has_s002_1x:
                        print("FAIL expected S002 without S016 in 1.x got=", v1["diagnostics"])
                        quit(1); return

                    # Subsequent 2.x compilation sees untouched default catalog.
                    var plain := orch.build_graph("search synth\\nnoise().write(o0)\\nrender(o0)")
                    if plain.has("compileError") or plain.has("legacyEdition") or plain["passes"][0]["func"] != "noise":
                        print("FAIL post-1x 2.x compile got=", plain)
                        quit(1); return

                    print("SHADERS_PRAGMA_ISOLATION: PASS")
                    quit(0)
            """
            res = self._run_godot_script(script)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("SHADERS_PRAGMA_ISOLATION: PASS", res.stdout)


if __name__ == "__main__":
    unittest.main()
