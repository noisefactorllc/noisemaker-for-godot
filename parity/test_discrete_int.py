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

    def test_validate_clamped_result_and_negative_zero_preservation(self):
        script = """
            extends SceneTree

            const DiscreteInt := preload("res://addons/noisemaker/compiler/lang/discrete_int.gd")
            const Lexer := preload("res://addons/noisemaker/compiler/lang/lexer.gd")
            const Parser := preload("res://addons/noisemaker/compiler/lang/parser.gd")
            const Validator := preload("res://addons/noisemaker/compiler/lang/validator.gd")
            const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")

            static func is_neg_zero(v) -> bool:
                return typeof(v) == TYPE_FLOAT and v == 0.0 and (1.0 / v) == -INF

            func _init() -> void:
                # validate_clamped_result=true checks |clamped| < 2^24 after clamping
                var neg_clamped := DiscreteInt.coerce_discrete_int(-DiscreteInt.DISCRETE_INT_LIMIT, -10, null, true)
                if not neg_clamped["ok"] or neg_clamped["value"] != -10 or not neg_clamped["out_of_range"]:
                    print("FAIL neg clamped ", neg_clamped)
                    quit(1); return
                var huge_clamped := DiscreteInt.coerce_discrete_int(1e30, -10, 10, true)
                if not huge_clamped["ok"] or huge_clamped["value"] != 10:
                    print("FAIL huge clamped ", huge_clamped)
                    quit(1); return
                var unbounded := DiscreteInt.coerce_discrete_int(DiscreteInt.DISCRETE_INT_LIMIT, null, null, true)
                if unbounded["ok"]:
                    print("FAIL unbounded 2^24 accepted ", unbounded)
                    quit(1); return
                var inf_res := DiscreteInt.coerce_discrete_int(INF, null, 10, true)
                if inf_res["ok"] or inf_res["reason"] != "non-finite":
                    print("FAIL INF accepted ", inf_res)
                    quit(1); return
                if DiscreteInt.is_valid_discrete_int_bound(1e30):
                    print("FAIL huge bound accepted")
                    quit(1); return

                # Negative zero survives parser, validator _clone, and let substitution on floats
                var reg := EffectRegistry.new()
                reg.load_all()
                var v := Validator.new(reg)
                var cloned = v._clone({"a": -0.0, "b": [-0.0]})
                if not is_neg_zero(cloned["a"]) or not is_neg_zero(cloned["b"][0]):
                    print("FAIL _clone lost -0.0")
                    quit(1); return
                var ast := Parser.new().parse_tokens(Lexer.lex(
                    "search synth, filter\\nlet x = -0\\nsolid().grade(exposure: x).write(o0)\\nrender(o0)"))
                var res := v.validate(ast)
                var exp_arg = res["plans"][0]["chain"][1]["args"].get("exposure")
                var exp_val = exp_arg.get("value") if exp_arg is Dictionary else exp_arg
                if not is_neg_zero(exp_val):
                    print("FAIL validator lost -0.0 on float param: ", exp_arg)
                    quit(1); return

                # Integer params still canonicalize -0.0 to +0
                var int_ast := Parser.new().parse_tokens(Lexer.lex(
                    "search synth\\nlet z = -0\\nnoise(speed: z).write(o0)\\nrender(o0)"))
                var int_res := Validator.new(reg).validate(int_ast)
                var spd_arg = int_res["plans"][0]["chain"][0]["args"].get("speed")
                var spd_val = spd_arg.get("value") if spd_arg is Dictionary else spd_arg
                if typeof(spd_val) != TYPE_INT or spd_val != 0:
                    print("FAIL int param did not canonicalize -0: ", spd_arg)
                    quit(1); return

                print("CLAMPED_AND_NEG_ZERO: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("CLAMPED_AND_NEG_ZERO: PASS", res.stdout)

    def test_runtime_integer_functions_seed_directive_and_short_circuit(self):
        script = """
            extends SceneTree

            const DiscreteInt := preload("res://addons/noisemaker/compiler/lang/discrete_int.gd")
            const Lexer := preload("res://addons/noisemaker/compiler/lang/lexer.gd")
            const Parser := preload("res://addons/noisemaker/compiler/lang/parser.gd")
            const Orchestrator := preload("res://addons/noisemaker/compiler/graph/orchestrator.gd")
            const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
            const FuncExpr := preload("res://addons/noisemaker/runtime/func_expr.gd")
            const Backend := preload("res://addons/noisemaker/runtime/nm_backend.gd")

            func _init() -> void:
                # FuncExpr short-circuit & JS semantics
                var r1 := FuncExpr.evaluate("1 || missing_var", {"frame": 3})
                if not r1["ok"] or float(r1["value"]) != 1.0:
                    print("FAIL || short-circuit ", r1)
                    quit(1); return
                var r2 := FuncExpr.evaluate("0 && missing_var", {"frame": 3})
                if not r2["ok"] or float(r2["value"]) != 0.0:
                    print("FAIL && short-circuit ", r2)
                    quit(1); return
                var r3 := FuncExpr.evaluate("0 || frame", {"frame": 3})
                if not r3["ok"] or float(r3["value"]) != 3.0:
                    print("FAIL || fallback ", r3)
                    quit(1); return
                var r4 := FuncExpr.evaluate("1 && frame", {"frame": 3})
                if not r4["ok"] or float(r4["value"]) != 3.0:
                    print("FAIL && rhs ", r4)
                    quit(1); return
                var r5 := FuncExpr.evaluate("1 ? 7 : missing_var", {})
                if not r5["ok"] or float(r5["value"]) != 7.0:
                    print("FAIL ternary true ", r5)
                    quit(1); return
                var r6 := FuncExpr.evaluate("0 ? missing_var : 9", {})
                if not r6["ok"] or float(r6["value"]) != 9.0:
                    print("FAIL ternary false ", r6)
                    quit(1); return
                var r7 := FuncExpr.evaluate("Math.floor(frame / 2) + 1", {"frame": 3})
                if not r7["ok"] or float(r7["value"]) != 2.0:
                    print("FAIL Math.floor ", r7)
                    quit(1); return
                var r8 := FuncExpr.evaluate("true + 1", {})
                if r8["ok"]:
                    print("FAIL bool arithmetic accepted ", r8)
                    quit(1); return
                var r9 := FuncExpr.evaluate("-true", {})
                if r9["ok"]:
                    print("FAIL unary -true accepted ", r9)
                    quit(1); return
                var r10 := FuncExpr.evaluate("1 / 0", {})
                if not r10["ok"] or not is_inf(float(r10["value"])):
                    print("FAIL 1/0 ", r10)
                    quit(1); return

                # P011 validation for invalid seed directives
                for bad_dsl in [
                    "seed 5\\nsearch synth\\nsolid().write(o0)\\nrender(o0)",
                    "search synth\\nseed 5\\nseed 6\\nsolid().write(o0)\\nrender(o0)",
                    "search synth\\nseed 4294967296\\nsolid().write(o0)\\nrender(o0)",
                    "search synth\\nsolid().write(o0)\\nseed 5\\nrender(o0)",
                ]:
                    var p := Parser.new()
                    p.parse_tokens(Lexer.lex(bad_dsl))
                    if p.last_diagnostic == null or p.last_diagnostic.get("code") != "P011":
                        print("FAIL expected P011 for ", bad_dsl, " got ", p.last_diagnostic)
                        quit(1); return

                var reg := EffectRegistry.new()
                reg.load_all()
                var orch := Orchestrator.new(reg)
                var cases := [
                    ["frame", 3, 10],
                    ["() => frame + 0.5", 4, 10],
                    ["seed", 5, 5],
                    ["() => seed + 1", 6, 6],
                ]
                for c in cases:
                    var expr: String = c[0]
                    var first_val: int = c[1]
                    var next_val: int = c[2]
                    var dsl := "search synth, filter\\nseed 5\\nsolid().seamless(repeat: %s).write(o0)\\nrender(o0)" % expr
                    var graph := orch.build_graph(dsl)
                    if graph.has("compileError"):
                        print("FAIL compile ", expr, " ", graph["compileError"])
                        quit(1); return
                    if int(graph.get("seed", -1)) != 5:
                        print("FAIL graph seed ", graph.get("seed"))
                        quit(1); return
                    var pass_data: Dictionary = {}
                    for p in graph["passes"]:
                        if p.get("func") == "seamless":
                            pass_data = p
                            break
                    if pass_data.is_empty():
                        print("FAIL no seamless pass for ", expr)
                        quit(1); return
                    var authored = pass_data["uniforms"]["repeat"]
                    var backend := Backend.new()
                    backend.apply_legacy_edition(graph)
                    backend._frame_index = 3
                    var resolved1 := backend.resolve_pass_uniforms(pass_data)
                    if not backend.last_resolve_error.is_empty() or resolved1["repeat"] != first_val:
                        print("FAIL first ", expr, " got=", resolved1.get("repeat"), " err=", backend.last_resolve_error)
                        quit(1); return
                    backend._frame_index = DiscreteInt.DISCRETE_INT_LIMIT
                    var resolved2 := backend.resolve_pass_uniforms(pass_data)
                    if not backend.last_resolve_error.is_empty() or resolved2["repeat"] != next_val:
                        print("FAIL next ", expr, " got=", resolved2.get("repeat"), " err=", backend.last_resolve_error)
                        quit(1); return
                    # Authored pass uniform is never mutated across frames
                    if pass_data["uniforms"]["repeat"] != authored:
                        print("FAIL authored uniform mutated for ", expr)
                        quit(1); return
                    # UBO packing uploads the evaluated integer cleanly
                    var layout := {"repeat": {"slot": 0, "components": "x"}}
                    var globals := {"repeat": {"type": "int", "default": 1, "min": 1, "max": 10, "uniform": "repeat"}}
                    var bytes: PackedByteArray = backend.pack_with_layout(layout, globals, pass_data)
                    if bytes.size() != 16 or not backend.last_pack_error.is_empty():
                        print("FAIL pack ", expr, " err=", backend.last_pack_error)
                        quit(1); return
                    if bytes.to_float32_array()[0] != float(next_val):
                        print("FAIL packed float ", expr, " got=", bytes.to_float32_array()[0])
                        quit(1); return

                    # Legacy 1.x edition skips runtime integer function evaluation
                    if backend.is_runtime_integer_function(authored, pass_data["uniformSpecs"]["repeat"], {"shaders": "1"}):
                        print("FAIL legacy 1.x admitted runtime integer function")
                        quit(1); return

                print("RUNTIME_INT_FUNCTIONS: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("RUNTIME_INT_FUNCTIONS: PASS", res.stdout)

    def test_authored_allocation_dimension_remains_scoped_to_particle_textures(self):
        script = """
            extends SceneTree

            const Orchestrator := preload("res://addons/noisemaker/compiler/graph/orchestrator.gd")
            const EffectRegistry := preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
            const Backend := preload("res://addons/noisemaker/runtime/nm_backend.gd")

            func _init() -> void:
                var dsl := (
                    "search synth, filter, render, points, mixer\\n"
                    + "perlin(scale: 35, colorMode: rgb).write(o1)\\n"
                    + "noise(scaleX: 80, scaleY: 80, seed: 5, speed: 30)"
                    + ".subchain(name: \\"agents\\", id: \\"agbasecolor\\") {"
                    + " .pointsEmit(stateSize: () => 128)"
                    + " .physarum(diffuseTex: read(o1))"
                    + " .pointsRender(density: 50, intensity: 80)"
                    + " }.write(o0)\\n"
                    + "render(o0)\\n"
                )
                var reg := EffectRegistry.new()
                reg.load_all()
                var graph := Orchestrator.new(reg).build_graph(dsl)
                if graph.has("compileError"):
                    print("FAIL compile stateSize program: ", graph["compileError"])
                    quit(1); return

                var emitter: Dictionary = {}
                var consumers: Array = []
                for p in graph["passes"]:
                    if p.get("func") == "pointsEmit" and emitter.is_empty():
                        emitter = p
                    if bool(p.get("inheritsStateSize", false)) and p.get("func") == "pointsRender":
                        consumers.append(p)
                if emitter.is_empty() or consumers.is_empty():
                    print("FAIL missing emitter or consumers ", emitter.size(), " ", consumers.size())
                    quit(1); return
                var authored = emitter["uniforms"].get("stateSize")
                if not (authored is Dictionary) or str(authored.get("_ast", {}).get("src", "")) != "128":
                    print("FAIL unexpected authored stateSize: ", authored)
                    quit(1); return

                var backend := Backend.new()
                backend.apply_legacy_edition(graph)

                # GAP-048: allocation-time resolution evaluates the function
                # once into the emitter's uniforms and every pass scoped to it.
                backend._resolve_graph_texture_size_functions(graph)
                var scoped_name := str(emitter["scopedParams"]["stateSize"])
                if emitter["uniforms"].get("stateSize") != 128 \
                        or emitter["uniforms"].get(scoped_name) != 128:
                    print("FAIL emitter stateSize not evaluated at allocation: ",
                        emitter["uniforms"].get("stateSize"), " ",
                        emitter["uniforms"].get(scoped_name))
                    quit(1); return
                for p in consumers:
                    if p["uniforms"].get(scoped_name) != 128:
                        print("FAIL consumer ", p.get("program"),
                            " did not inherit the evaluated stateSize: ",
                            p["uniforms"].get(scoped_name))
                        quit(1); return
                    if bool(p.get("inheritsStateSize", false)) \
                            and p["uniforms"].has("stateSize") \
                            and p["uniforms"].get("stateSize") != 128:
                        print("FAIL inheriting consumer ", p.get("program"),
                            " kept a stale unscoped stateSize: ",
                            p["uniforms"].get("stateSize"))
                        quit(1); return

                var check_passes: Array = [emitter]
                check_passes.append_array(consumers)
                for p in check_passes:
                    var resolved := backend.resolve_pass_uniforms(p)
                    if not backend.last_resolve_error.is_empty():
                        print("FAIL resolve error on ", p.get("program"), ": ", backend.last_resolve_error)
                        quit(1); return
                    if resolved.get("stateSize") != 128:
                        print("FAIL stateSize not evaluated on ", p.get("program"), ": ", resolved.get("stateSize"))
                        quit(1); return
                    var layout := {"stateSize": {"slot": 0, "components": "x"}}
                    var globals := {"stateSize": {"type": "int", "default": 64, "min": 16, "max": 2048, "uniform": "stateSize"}}
                    var bytes: PackedByteArray = backend.pack_with_layout(layout, globals, p)
                    if bytes.size() != 16 or not backend.last_pack_error.is_empty():
                        print("FAIL pack stateSize on ", p.get("program"), ": ", backend.last_pack_error)
                        quit(1); return

                var merged := backend._merge_uniforms(graph)
                if merged.get("stateSize") != 128:
                    print("FAIL _merge_uniforms stateSize not evaluated: ", merged.get("stateSize"))
                    quit(1); return

                print("ALLOCATION_DIMENSION_SCOPE: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("ALLOCATION_DIMENSION_SCOPE: PASS", res.stdout)

    def test_texture_size_function_resolution_raises_clamps_and_evaluates_once(self):
        script = """
            extends SceneTree

            const Backend := preload("res://addons/noisemaker/runtime/nm_backend.gd")

            func _zoom_graph(src: String, min_val: int = 1, max_val: int = 2048) -> Dictionary:
                return {"passes": [{
                    "uniforms": {"zoom": {
                        "_ast": {"type": "Func", "src": src},
                    }},
                    "uniformSpecs": {"zoom": {"type": "int", "min": min_val, "max": max_val}},
                    "scopedParams": {"zoom": "zoom_node_0"},
                }]}

            func _statesize_graph(src: String, min_val: int = 16) -> Dictionary:
                return {"passes": [{
                    "uniforms": {"stateSize": {
                        "_ast": {"type": "Func", "src": src},
                    }},
                    "uniformSpecs": {"stateSize": {"type": "int", "min": min_val, "max": 2048}},
                    "scopedParams": {"stateSize": "state_node_0"},
                }]}

            func _init() -> void:
                var backend := Backend.new()

                # A non-finite result raises an error and stays unresolved
                # (reference RangeError). Both NaN and the infinities are
                # non-finite.
                var bad := _zoom_graph("0.0/0.0")
                backend._resolve_graph_texture_size_functions(bad)
                if backend.last_resolve_error.is_empty():
                    print("FAIL non-finite zoom raised no error")
                    quit(1); return
                var bad_uniform = bad["passes"][0]["uniforms"]["zoom"]
                if not (bad_uniform is Dictionary):
                    print("FAIL non-finite zoom replaced the wrapper: ", bad_uniform)
                    quit(1); return
                var inf := _zoom_graph("1.0/0.0")
                backend._resolve_graph_texture_size_functions(inf)
                if backend.last_resolve_error.is_empty():
                    print("FAIL infinite zoom raised no error")
                    quit(1); return
                var inf_uniform = inf["passes"][0]["uniforms"]["zoom"]
                if not (inf_uniform is Dictionary):
                    print("FAIL infinite zoom replaced the wrapper: ", inf_uniform)
                    quit(1); return

                # The result is coerced into the parameter's min and max
                # (reference coerceDiscreteInt with the spec's bounds).
                var small := _zoom_graph("4", 16)
                backend._resolve_graph_texture_size_functions(small)
                if small["passes"][0]["uniforms"]["zoom"] != 16:
                    print("FAIL zoom 4 did not clamp to min 16: ", small["passes"][0]["uniforms"]["zoom"])
                    quit(1); return

                # stateSize is in the same scope list: its function result
                # coerces into the parameter's bounds identically.
                var state_small := _statesize_graph("4")
                backend._resolve_graph_texture_size_functions(state_small)
                if state_small["passes"][0]["uniforms"]["stateSize"] != 16:
                    print("FAIL stateSize 4 did not clamp to min 16: ", state_small["passes"][0]["uniforms"]["stateSize"])
                    quit(1); return

                # The max side clamps too: a result above the spec's max
                # resolves to the max, as the reference coerces into bounds.
                var large := _zoom_graph("9999", 1)
                backend._resolve_graph_texture_size_functions(large)
                if large["passes"][0]["uniforms"]["zoom"] != 2048:
                    print("FAIL zoom 9999 did not clamp to max 2048: ", large["passes"][0]["uniforms"]["zoom"])
                    quit(1); return

                # With bounds inside the exact range, the reference clamps
                # first (validateClampedResult), so a huge value resolves to
                # the bound. The raise fires only when no valid bound
                # contains the result: a spec max at or beyond 2^24 is not a
                # valid bound, the value stays unclamped and the magnitude
                # error raises (reference coerceDiscreteInt).
                var bounded := _zoom_graph("20000000", 1)
                backend._resolve_graph_texture_size_functions(bounded)
                if bounded["passes"][0]["uniforms"]["zoom"] != 2048:
                    print("FAIL zoom 20000000 did not clamp to max 2048: ", bounded["passes"][0]["uniforms"]["zoom"])
                    quit(1); return
                var huge := _zoom_graph("20000000", 1, 16777216)
                backend._resolve_graph_texture_size_functions(huge)
                if backend.last_resolve_error.is_empty():
                    print("FAIL zoom 20000000 with an invalid max bound raised no magnitude error")
                    quit(1); return
                var huge_uniform = huge["passes"][0]["uniforms"]["zoom"]
                if not (huge_uniform is Dictionary):
                    print("FAIL zoom 20000000 replaced the wrapper: ", huge_uniform)
                    quit(1); return

                # One evaluation per allocation: a later frame's time does not
                # re-evaluate the resolved integer; the next allocation that
                # re-authors the function does.
                var timed := _zoom_graph("time * 8")
                backend._time = 0.25
                backend._resolve_graph_texture_size_functions(timed)
                var pass_data: Dictionary = timed["passes"][0]
                if pass_data["uniforms"]["zoom"] != 2:
                    print("FAIL zoom(floor(time * 8)) at t=0.25: ", pass_data["uniforms"]["zoom"])
                    quit(1); return
                backend._time = 0.75
                var per_frame := backend.resolve_pass_uniforms(pass_data)
                if not backend.last_resolve_error.is_empty():
                    print("FAIL per-frame resolve error: ", backend.last_resolve_error)
                    quit(1); return
                if per_frame.get("zoom") != 2:
                    print("FAIL zoom re-evaluated outside allocation: ", per_frame.get("zoom"))
                    quit(1); return
                pass_data["uniforms"]["zoom"] = {
                    "_ast": {"type": "Func", "src": "time * 8"},
                }
                backend._resolve_graph_texture_size_functions(timed)
                if pass_data["uniforms"]["zoom"] != 6:
                    print("FAIL zoom did not re-evaluate at the next allocation: ", pass_data["uniforms"]["zoom"])
                    quit(1); return

                print("TEXTURE_SIZE_FUNCTION_RESOLUTION: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("TEXTURE_SIZE_FUNCTION_RESOLUTION: PASS", res.stdout)

    def test_authored_precision_reported_before_clamping_against_upper_bound(self):
        script = """
            extends SceneTree

            const DiscreteInt := preload("res://addons/noisemaker/compiler/lang/discrete_int.gd")
            const Backend := preload("res://addons/noisemaker/runtime/nm_backend.gd")

            func _init() -> void:
                # Authored values are checked for f32 exactness BEFORE any clamp.
                var authored_hi := DiscreteInt.coerce_discrete_int(16777215.5, null, 10, false)
                if authored_hi["ok"] or authored_hi["reason"] != "out-of-exact-range":
                    print("FAIL authored +16777215.5 under max 10 was not a precision error: ", authored_hi)
                    quit(1); return
                if authored_hi["value"] != null or authored_hi["out_of_range"]:
                    print("FAIL authored +16777215.5 reported a clamp instead of precision: ", authored_hi)
                    quit(1); return

                # A clamp that would have rescued the value must not mask the precision error.
                var authored_hi_min := DiscreteInt.coerce_discrete_int(16777215.5, 1, 10, false)
                if authored_hi_min["ok"] or authored_hi_min["reason"] != "out-of-exact-range":
                    print("FAIL authored +16777215.5 with a min bound was rescued by clamping: ", authored_hi_min)
                    quit(1); return
                var authored_limit := DiscreteInt.coerce_discrete_int(-DiscreteInt.DISCRETE_INT_LIMIT, -10, null, false)
                if authored_limit["ok"] or authored_limit["reason"] != "out-of-exact-range":
                    print("FAIL authored -2^24 with a max bound was rescued by clamping: ", authored_limit)
                    quit(1); return

                # The evaluated route clamps first, so it succeeds and flags the clamp.
                var eval_hi := DiscreteInt.coerce_discrete_int(16777215.5, null, 10, true)
                if not eval_hi["ok"] or eval_hi["value"] != 10 or not eval_hi["out_of_range"]:
                    print("FAIL evaluated +16777215.5 under max 10 did not clamp: ", eval_hi)
                    quit(1); return
                if eval_hi["rounded"] != 16777216:
                    print("FAIL evaluated +16777215.5 lost the pre-clamp rounded value: ", eval_hi)
                    quit(1); return

                # The negative half is still exactly representable, so authored reports no error.
                var authored_lo := DiscreteInt.coerce_discrete_int(-16777215.5, null, 10, false)
                if not authored_lo["ok"] or authored_lo["value"] != -16777215:
                    print("FAIL authored -16777215.5 was not precision-valid: ", authored_lo)
                    quit(1); return
                var eval_lo := DiscreteInt.coerce_discrete_int(-16777215.5, null, 10, true)
                if not eval_lo["ok"] or eval_lo["value"] != -16777215:
                    print("FAIL evaluated -16777215.5 under max 10: ", eval_lo)
                    quit(1); return
                # Precision-valid but out of a min-bounded range: clamps up, still no precision error.
                var eval_lo_min := DiscreteInt.coerce_discrete_int(-16777215.5, 1, 10, true)
                if not eval_lo_min["ok"] or eval_lo_min["value"] != 1 or not eval_lo_min["out_of_range"]:
                    print("FAIL evaluated -16777215.5 under min 1 did not clamp to the bound: ", eval_lo_min)
                    quit(1); return
                if eval_lo_min["rounded"] != -16777215:
                    print("FAIL evaluated -16777215.5 lost the pre-clamp rounded value: ", eval_lo_min)
                    quit(1); return

                # Signed zero stays canonical on the integer path and is never a clamp.
                var neg_zero := DiscreteInt.coerce_discrete_int(-0.0, null, 10, false)
                if not neg_zero["ok"] or neg_zero["out_of_range"] or typeof(neg_zero["value"]) != TYPE_INT or neg_zero["value"] != 0:
                    print("FAIL signed zero authored: ", neg_zero)
                    quit(1); return
                if not (1.0 / DiscreteInt._round_discrete_float(-0.0)) > 0.0:
                    print("FAIL signed zero rounding kept a negative sign")
                    quit(1); return

                # End to end: authored function 16777215.5 on an int uniform bounded to 10.
                var backend := Backend.new()
                var pass_data := {
                    "uniforms": {"repeat": {"_ast": {"type": "Func", "src": "16777215.5"}}},
                    "uniformSpecs": {"repeat": {"type": "int", "min": 1, "max": 10}},
                }
                var authored_before = pass_data["uniforms"]["repeat"].duplicate(true)
                var resolved := backend.resolve_pass_uniforms(pass_data)
                if not backend.last_resolve_error.is_empty() or resolved.get("repeat") != 10:
                    print("FAIL resolved integer: ", resolved.get("repeat"), " err=", backend.last_resolve_error)
                    quit(1); return
                if str(pass_data["uniforms"]["repeat"]) != str(authored_before):
                    print("FAIL evaluated route mutated the authored uniform")
                    quit(1); return
                var globals := {"repeat": {"type": "int", "default": 1, "min": 1, "max": 10, "uniform": "repeat"}}
                var bytes: PackedByteArray = backend.pack_with_layout({"repeat": {"slot": 0, "components": "x"}}, globals, pass_data)
                if bytes.size() != 16 or not backend.last_pack_error.is_empty() or bytes.to_float32_array()[0] != 10.0:
                    print("FAIL packed ", bytes.size(), " err=", backend.last_pack_error)
                    quit(1); return

                print("AUTHORED_PRECISION_BEFORE_CLAMP: PASS")
                quit(0)
        """
        res = self._run_godot_script(script)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("AUTHORED_PRECISION_BEFORE_CLAMP: PASS", res.stdout)


if __name__ == "__main__":
    unittest.main()
