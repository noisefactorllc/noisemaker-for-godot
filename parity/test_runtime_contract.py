#!/usr/bin/env python3
"""GPU-free Godot regression tests for runtime contracts."""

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
class RuntimeContractTests(unittest.TestCase):
    def _run_godot_script(self, script):
        with tempfile.TemporaryDirectory(prefix="nm-godot-runtime-") as tmp:
            script_path = Path(tmp) / "runtime_test.gd"
            script_path.write_text(textwrap.dedent(script))
            return subprocess.run(
                [str(GODOT), "--headless", "--path", str(REPO / "godot"), "--script", str(script_path)],
                capture_output=True,
                text=True,
                timeout=30,
            )

    def test_feedback_keeps_current_half_across_recompile(self):
        result = self._run_godot_script(r'''
            extends SceneTree
            const Registry = preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
            const Compiler = preload("res://addons/noisemaker/compiler/graph/orchestrator.gd")

            class Device:
                var next := 1
                var images := {}
                var freed := []
                func texture_create(spec, _view):
                    var rid = rid_from_int64(next)
                    next += 1
                    images[rid] = Image.create(spec.width, spec.height, false, Image.FORMAT_RGBAH)
                    return rid
                func texture_clear(rid, color, _mip, _levels, _layer, _layers):
                    images[rid].fill(color)
                func texture_get_data(rid, _layer):
                    return images[rid].get_data()
                func free_rid(rid):
                    images.erase(rid)
                    freed.append(rid)

            class Sink:
                var received := RID()
                func configure(_descriptor): pass
                func close(): pass
                func submit(texture, _timestamp):
                    received = texture
                    return true

            func _init():
                var registry = Registry.new()
                registry.load_all()
                var graph = Compiler.new(registry).build_graph(
                    "search filter\nread(o0).adjust(brightness: 0.1).write(o0)\nrender(o0)\n")
                var script = GDScript.new()
                var source = FileAccess.get_file_as_string("res://addons/noisemaker/runtime/nm_backend.gd")
                script.source_code = source.replace("var rd: RenderingDevice", "var rd").replace(" := ", " = ")
                if script.reload() != OK or graph.has("compileError") or graph.textures.has("global_o0"):
                    quit(1)
                    return
                var b = script.new()
                b.rd = Device.new()
                b.screen = Vector2i(2, 2)
                b._state_node_re = RegEx.create_from_string("^xyz_node_")
                b.allocate_textures(graph)
                b._begin_frame()
                var previous = b.render_surface_texture()
                var written = b._textures["global_o0_write"]
                b.rd.images[written].fill(Color.RED)
                b._update_frame_bindings({"outputs": {"color": "global_o0"}})
                b._end_frame()
                var checks = {"swapped": previous != written and b.render_surface_texture() == written}
                b.allocate_textures(graph.duplicate(true))
                b._begin_frame()
                checks["retained"] = b.render_surface_texture() == written and b._textures[b._frame_write.o0] == previous
                checks["format"] = b._tex_fmt.global_o0 == RenderingDevice.DATA_FORMAT_R16G16B16A16_SFLOAT
                var sink = Sink.new()
                b.add_sink(sink)
                b._submit_render_surface(10.0)
                checks["sink"] = sink.received == written
                checks["snapshot"] = b._snapshot_surface().get_pixel(0, 0) == Color.RED
                var path = get_script().resource_path.get_base_dir().path_join("frame.png")
                var png = Image.new()
                checks["save"] = b.save_surface_png(path) and png.load_png_from_buffer(
                    FileAccess.get_file_as_bytes(path)) == OK and png.get_pixel(0, 0) == Color.RED
                b.screen = Vector2i(3, 2)
                b.allocate_textures(graph)
                checks["resize"] = b.rd.images[b.render_surface_texture()].get_size() == b.screen \
                    and b.rd.freed.count(previous) == 1 and b.rd.freed.count(written) == 1
                var resized = b.render_surface_texture()
                b._tex_fmt.global_o0 = RenderingDevice.DATA_FORMAT_R8G8B8A8_UNORM
                b.allocate_textures(graph)
                checks["new_format"] = b.render_surface_texture() != resized and b.rd.freed.count(resized) == 1
                var intact = b.render_surface_texture()
                b._free_owned(b._textures.global_o0_write)
                b._textures.erase("global_o0_write")
                b.allocate_textures(graph)
                checks["incomplete"] = b.render_surface_texture() != intact and b._textures.global_o0_write.is_valid()
                var pair = [b._textures.global_o0_read, b._textures.global_o0_write]
                b.allocate_textures({"renderSurface": "o0", "passes": [{"outputs": {"color": "global_o0"}}]})
                checks["flat"] = b.render_surface_texture() == b._textures.global_o0 \
                    and b.rd.freed.count(pair[0]) == 1 and b.rd.freed.count(pair[1]) == 1
                var simulation = Compiler.new(registry).build_graph(
                    "search synth\nreactionDiffusion(seed: 1).write(o0)\nrender(o0)\n")
                b.screen = Vector2i(64, 32)
                b.allocate_textures(simulation)
                var declared = b._pingpong_surfaces(simulation).keys().filter(
                    func(t): return simulation.textures.has(t))
                if declared.size() != 1:
                    quit(2)
                    return
                var state = declared[0]
                var bare = b._pingpong[state]
                b._begin_frame()
                var first = b._textures[b._frame_read[bare]]
                var second = b._textures[b._frame_write[bare]]
                b.rd.images[second].fill(Color.BLUE)
                b._update_frame_bindings({"outputs": {"fragColor": state}})
                b._end_frame()
                b.allocate_textures(simulation.duplicate(true))
                b._begin_frame()
                var active = b._textures[b._frame_read[bare]]
                checks["declared_order"] = active == second and b._textures[b._frame_write[bare]] == first
                checks["declared_contents"] = b.rd.images[active].get_pixel(0, 0) == Color.BLUE
                simulation.textures[state]["mipmaps"] = true
                b.allocate_textures(simulation)
                var mip_read = b._textures[b._surfaces[bare].read]
                var mip_write = b._textures[b._surfaces[bare].write]
                checks["declared_new_mips"] = b._tex_mip[b._surfaces[bare].read] > 1 \
                    and b.rd.freed.count(first) == 1 and b.rd.freed.count(second) == 1
                b.allocate_textures(simulation.duplicate(true))
                checks["declared_same_mips"] = b._textures[b._surfaces[bare].read] == mip_read \
                    and b._textures[b._surfaces[bare].write] == mip_write
                simulation.textures[state]["width"] = 17
                b.allocate_textures(simulation)
                checks["declared_resize"] = b._tex_dims[state].x == 17 \
                    and b.rd.freed.count(mip_read) == 1 and b.rd.freed.count(mip_write) == 1
                print("PAIR_RESULT:", JSON.stringify(checks))
                quit(0)
        ''')
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertNotIn("SCRIPT ERROR", output, output)
        checks = json.loads(next(s.split(":", 1)[1] for s in result.stdout.splitlines() if s.startswith("PAIR_RESULT:")))
        for name, passed in checks.items():
            with self.subTest(name=name):
                self.assertTrue(passed, output)

    def test_invalid_uniform_set_stops_draw_and_releases_transients(self):
        result = self._run_godot_script('''
            extends SceneTree

            class Device:
                var freed := []
                var draws := 0
                var copies := 0
                var sets := 0
                var accept := false
                func framebuffer_create(_attachments):
                    return rid_from_int64(1)
                func framebuffer_get_format(_fb):
                    return 0
                func uniform_buffer_create(_size, _bytes):
                    return rid_from_int64(2)
                func uniform_set_create(_bindings, _shader, _set):
                    sets += 1
                    return rid_from_int64(8) if accept else RID()
                func free_rid(handle):
                    freed.append(handle.get_id())
                func draw_list_begin(_fb, _flags, _clears):
                    draws += 1
                    return 0
                func draw_list_bind_render_pipeline(_dl, _pipeline): pass
                func draw_list_bind_uniform_set(_dl, _set, _index): pass
                func draw_list_bind_vertex_array(_dl, _vertex): pass
                func draw_list_draw(_dl, _indices, _count): pass
                func draw_list_end(): pass
                func texture_copy(_src, _dst, _a, _b, _size, _c, _d, _e, _f):
                    copies += 1

            func _init():
                # The native RenderingDevice cannot be constructed headlessly.
                # Relax its type and dependent type inference in memory only.
                var script = GDScript.new()
                var source = FileAccess.get_file_as_string("res://addons/noisemaker/runtime/nm_backend.gd")
                script.source_code = source.replace("var rd: RenderingDevice", "var rd").replace(" := ", " = ")
                if script.reload() != OK:
                    quit(1)
                    return
                var cases = {}
                for kind in ["effect", "blit", "resize", "mip", "ok"]:
                    var b = script.new()
                    var device = Device.new()
                    device.accept = kind == "ok"
                    b.rd = device
                    var key = "blit" if kind == "blit" else "synth/solid/solid"
                    b._textures["out"] = rid_from_int64(3)
                    b._tex_dims["out"] = Vector2i(2, 2)
                    b._tex_fmt["out"] = 0
                    b._shaders[key] = rid_from_int64(4)
                    b._samplers[key] = []
                    b._pipelines["%s:0:1:%d:rep:false" % [key, RenderingDevice.RENDER_PRIMITIVE_TRIANGLES]] = rid_from_int64(5)
                    b._mip_shader = rid_from_int64(4)
                    b._mip_pipelines[0] = rid_from_int64(5)
                    b._mip_scratch[Vector3i(1, 1, 0)] = rid_from_int64(6)
                    var ok = false
                    if kind == "resize":
                        b._resample_tex(b._textures["out"], rid_from_int64(7), Vector2i(2, 2), Vector2i.ONE, 0)
                    elif kind == "mip":
                        b._mip_targets.append("out")
                        b._tex_mip["out"] = 2
                        b._generate_mipmaps()
                    else:
                        ok = b.execute_pass({"passType": "effect" if device.accept else kind, "namespace": "synth", "func": "solid", "outputs": {"color": "out"}})
                    cases[kind] = [ok, device.sets, device.draws, device.copies, device.freed, b.last_shader_diagnostic]
                print("SET_RESULT:", JSON.stringify(cases))
                quit()
        ''')
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertNotIn("SCRIPT ERROR", output)
        cases = json.loads(next(line.split(":", 1)[1] for line in result.stdout.splitlines() if line.startswith("SET_RESULT:")))
        self.assertEqual(cases["ok"][:4], [True, 1, 1, 0])
        self.assertCountEqual(cases["ok"][4], [1, 2, 8])
        for kind, key in [("effect", "synth/solid/solid"), ("blit", "blit"), ("resize", "__mip"), ("mip", "__mip")]:
            with self.subTest(kind=kind):
                ok, sets, draws, copies, freed, diag = cases[kind]
                self.assertEqual([ok, sets, draws, copies], [False, 1, 0, 0])
                self.assertCountEqual(freed, [1] if kind == "blit" else [1, 2])
                self.assertEqual(diag["code"], "ERR_PIPELINE_CREATE")
                self.assertEqual(diag["stage"], "uniform-set")
                self.assertEqual(diag["program"], key)
                self.assertIn("uniform_set_create", diag["detail"])

    def test_let_bound_colors_keep_components_through_keyword_overrides(self):
        result = self._run_godot_script('''
            extends SceneTree
            const Registry = preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
            const Lexer = preload("res://addons/noisemaker/compiler/lang/lexer.gd")
            const Parser = preload("res://addons/noisemaker/compiler/lang/parser.gd")
            const Validator = preload("res://addons/noisemaker/compiler/lang/validator.gd")
            func _init():
                var reg = Registry.new()
                reg.load_all()
                reg._register_effect({"namespace": "synth", "func": "rgbprobe", "globals": {
                    "r": {"type": "float", "default": 0.0},
                    "g": {"type": "float", "default": 0.0},
                    "b": {"type": "float", "default": 0.0},
                    "a": {"type": "float", "default": 0.9}},
                    "passes": [{"program": "main", "inputs": {"inputTex": "inputTex"}}]})
                var cases = {}
                for call in ["t()", "t(_skip: false)", 't(_id: "x")', "t(r: 0.25)", "t(g: 0.25)", "t(b: 0.25)"]:
                    var source = "search synth\\nlet t = rgbprobe(#804020)\\nnoise()." + call + ".write(o0)\\nrender(o0)"
                    cases[call] = Validator.new(reg).validate(Parser.new().parse_tokens(Lexer.lex(source)))
                var extra = {
                    "nested": "let t = rgbprobe(#804020)\\nlet u = t(g: 0.25)\\nnoise().u()",
                    "indexed": 'let t = rgbprobe(#804020, 0.5, 0.6, 0.7)\\nnoise().t(_id: "x")',
                    "boundary": "let t = rgbprobe(g: 0.25)\\nnoise().t(#804020)"}
                for label in extra:
                    var source = "search synth\\n" + extra[label] + ".write(o0)\\nrender(o0)"
                    cases[label] = Validator.new(reg).validate(Parser.new().parse_tokens(Lexer.lex(source)))
                print("COLOR_TEST:", JSON.stringify(cases))
                quit(0)
        ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        line = next(line for line in result.stdout.splitlines() if line.startswith("COLOR_TEST:"))
        for call, output in json.loads(line.removeprefix("COLOR_TEST:")).items():
            if call == "boundary":
                self.assertEqual([diag["code"] for diag in output["diagnostics"]], ["S002"], call)
            else:
                self.assertEqual(output["diagnostics"], [], call)
            args = next(step["args"] for step in output["plans"][0]["chain"] if step["op"] == "synth.rgbprobe")
            expected = [0x80 / 255, 0x40 / 255, 0x20 / 255]
            if call in ["t(r: 0.25)", "t(g: 0.25)", "t(b: 0.25)"]:
                expected[["r", "g", "b"].index(call[2])] = 0.25
            elif call == "nested":
                expected[1] = 0.25
            elif call == "boundary":
                expected = [0, 0.25, 0]
            for component, value in zip(["r", "g", "b"], expected):
                self.assertAlmostEqual(args[component], value, msg=call)
            self.assertAlmostEqual(args["a"], 0.7 if call == "indexed" else 0.9, msg=call)

    def test_storage_texture_targets_are_scoped_and_allocated(self):
        result = self._run_godot_script('''
            extends SceneTree
            const Registry = preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
            const Orchestrator = preload("res://addons/noisemaker/compiler/graph/orchestrator.gd")
            func _init():
                var reg = Registry.new()
                reg.load_all()
                var cases = {}
                for target in ["work", "outputTex"]:
                    var definition = {"namespace": "synth", "func": "storageProbe", "starter": true,
                        "globals": {}, "passes": [{"program": "fill", "type": "compute",
                        "storageTextures": {"outputBuffer": target}}]}
                    if target == "work":
                        definition["textures"] = {"work": {"width": "100%", "height": "100%", "format": "rgba8unorm"}}
                        definition["outputTex"] = "work"
                    reg._register_effect(definition)
                    for suffix in ["", ".invert()"]:
                        cases[target + suffix] = Orchestrator.new(reg).build_graph("search synth, filter\\nstorageProbe()" + suffix + ".write(o0)\\nrender(o0)")
                print("STORAGE_TEST:", JSON.stringify(cases))
                quit(0)
        ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        line = next(line for line in result.stdout.splitlines() if line.startswith("STORAGE_TEST:"))
        for label, graph in json.loads(line.removeprefix("STORAGE_TEST:")).items():
            self.assertNotIn("compileError", graph, label)
            first = graph["passes"][0]
            target = first["storageTextures"]["outputBuffer"]
            expected = "node_0_work" if label.startswith("work") else "node_0_out" if label.endswith("invert()") else "global_o0"
            self.assertEqual(target, expected, label)
            self.assertEqual(first["outputs"], first["storageTextures"])
            if not target.startswith("global_"):
                self.assertIn("storage", graph["textures"][target]["usage"], label)
            if label.endswith("invert()"):
                self.assertIn(target, graph["passes"][1]["inputs"].values(), label)

    def test_simulation_clock_runs_the_reference_grid_steps(self):
        # Expected values come from the reference SimulationClock at the pin.
        result = self._run_godot_script(r"""
            extends SceneTree
            const SimulationClock = preload("res://addons/noisemaker/runtime/simulation_clock.gd")
            func _init():
                var sequences = {
                    "constant": [0.25, 0.25, 0.25, 0.25],
                    "advancing": [0.25, 0.25 + 1 / 600.0, 0.25 + 2 / 600.0],
                    "wrap": [598 / 600.0, 599 / 600.0, 0.0, 1 / 600.0],
                    "jumps": [0.25, 0.25 + 3 / 600.0, 0.5, 0.2, 0.2 + 1e-9, 0.9],
                }
                var out = {}
                for name in sequences:
                    var clock = SimulationClock.new()
                    var rows = []
                    for t in sequences[name]:
                        var r = clock.advance(t, true)
                        var times = []
                        for g in r["steps"]:
                            times.append(clock.step_time(g))
                        rows.append([r["steps"], r["start"], r["discontinuity"], r["deltaTime"],
                            times, clock.steps_since_start()])
                    out[name] = rows
                print("CLOCK_TEST:", JSON.stringify(out))
                quit(0)
        """)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        line = next(line for line in result.stdout.splitlines() if line.startswith("CLOCK_TEST:"))
        actual = json.loads(line.removeprefix("CLOCK_TEST:"))
        step = 1 / 600
        expected = {
            "constant": [([150], True, False, 0, 1)] + [([], False, False, 0, 1)] * 3,
            "advancing": [([150], True, False, 0, 1), ([151], False, False, step, 2),
                          ([152], False, False, step, 3)],
            "wrap": [([598], True, False, 0, 1), ([599], False, False, step, 2),
                     ([600], False, False, step, 3), ([601], False, False, step, 4)],
            "jumps": [([150], True, False, 0, 1), ([151, 152, 153], False, False, 3 * step, 4),
                      ([300], False, True, 0, 1), ([120], False, True, 0, 1),
                      ([], False, False, 1e-9, 1), ([540], False, True, 0, 1)],
        }
        for name, rows in expected.items():
            self.assertEqual(len(actual[name]), len(rows), name)
            for row, (steps, start, discontinuity, delta, since) in zip(actual[name], rows):
                self.assertEqual([int(g) for g in row[0]], steps, name)
                self.assertEqual((row[1], row[2], int(row[5])), (start, discontinuity, since), name)
                self.assertAlmostEqual(row[3], delta, places=12, msg=name)
                self.assertEqual(len(row[4]), len(steps), name)
                for time, g in zip(row[4], steps):
                    self.assertAlmostEqual(time, (g % 600) / 600, places=12, msg=name)

    def test_simulation_graphs_step_once_per_due_grid_step(self):
        # Step passes and state keys are the reference analyzeSimulation()
        # results for the same programs at the pin.
        result = self._run_godot_script(r"""
            extends SceneTree
            const Backend = preload("res://addons/noisemaker/runtime/nm_backend.gd")
            const EffectRegistry = preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
            const Orchestrator = preload("res://addons/noisemaker/compiler/graph/orchestrator.gd")
            func _keys(d):
                var keys = d.keys()
                keys.sort()
                return keys
            func _init():
                var registry = EffectRegistry.new()
                registry.load_all()
                var programs = {
                    "motionBlur": "search synth, filter\nnoise(seed: 1, scaleX: 50, scaleY: 50).motionBlur().write(o0)\nrender(o0)\n",
                    "reactionDiffusion": "search synth\nreactionDiffusion(seed: 1).write(o0)\nrender(o0)\n",
                    "adjust": "search synth, filter\nnoise(seed: 1, scaleX: 50, scaleY: 50).adjust().write(o0)\nrender(o0)\n",
                }
                var out = {}
                for name in programs:
                    var graph = Orchestrator.new(registry).build_graph(programs[name])
                    var backend = Backend.new()
                    backend.screen = Vector2i(256, 256)
                    var plan = backend.analyze_simulation(graph)
                    var renders = {}
                    for mode in ["constant", "advancing"]:
                        backend._simulation_clock.reset()
                        var rows = []
                        for frame in 8:
                            var t = 0.25 if mode == "constant" else 0.25 + frame / 600.0
                            rows.append(backend.simulation_schedule(plan, graph["passes"].size(), t, frame))
                        renders[mode] = rows
                    out[name] = {"steps": _keys(plan["stepPasses"]), "state": _keys(plan["stateKeys"]),
                        "simulation": backend.has_simulation(graph, plan),
                        "passes": graph["passes"].size(), "renders": renders}
                print("SIM_TEST:", JSON.stringify(out))
                quit(0)
        """)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        line = next(line for line in result.stdout.splitlines() if line.startswith("SIM_TEST:"))
        actual = json.loads(line.removeprefix("SIM_TEST:"))
        expected = {
            "motionBlur": ([0, 1, 2], ["node_1__selfTex"]),
            "reactionDiffusion": ([0], ["global:rd_state_chain_0"]),
            "adjust": ([], []),
        }
        step = 1 / 600
        for name, (steps, state) in expected.items():
            case = actual[name]
            self.assertEqual([int(i) for i in case["steps"]], steps, name)
            self.assertEqual(case["state"], state, name)
            self.assertEqual(case["simulation"], bool(steps), name)
            if not steps:
                continue
            draws = [i for i in range(case["passes"]) if i not in steps]
            for mode, rows in case["renders"].items():
                for frame, schedule in enumerate(rows):
                    stepped = mode == "advancing" or frame == 0
                    expected_rows = []
                    if stepped:
                        expected_rows += [(i, 0.25 + frame * step if mode == "advancing" else 0.25, step, frame)
                                          for i in steps]
                    delta = step if mode == "advancing" and frame > 0 else 0
                    time = 0.25 + frame * step if mode == "advancing" else 0.25
                    expected_rows += [(i, time, delta, frame) for i in draws]
                    self.assertEqual(len(schedule), len(expected_rows), (name, mode, frame))
                    for row, (index, at, dt, fr) in zip(schedule, expected_rows):
                        self.assertEqual((int(row[0]), int(row[3])), (index, fr), (name, mode, frame))
                        self.assertAlmostEqual(row[1], at, places=12, msg=(name, mode, frame))
                        self.assertAlmostEqual(row[2], dt, places=12, msg=(name, mode, frame))

    def test_normalized_frame_delta_handles_zero_and_loop_seams(self):
        result = self._run_godot_script('''
            extends SceneTree
            const Backend = preload("res://addons/noisemaker/runtime/nm_backend.gd")
            func _init():
                var backend = Backend.new()
                if not backend.has_method("_update_render_time"):
                    print("FRAME_TIME_TEST: missing normalized frame clock")
                    quit(1)
                    return
                var deltas = []
                for time in [0.0, 0.1, 0.95, 0.025, 0.025, 0.0]:
                    backend._update_render_time(time)
                    deltas.append(backend._engine_value("deltaTime")[0])
                print("FRAME_TIME_TEST:", JSON.stringify(deltas))
                quit(0)
        ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        line = next(line for line in result.stdout.splitlines() if line.startswith("FRAME_TIME_TEST:"))
        actual = json.loads(line.removeprefix("FRAME_TIME_TEST:"))
        expected = [0, 0.1, 0.85, 0.075, 0, 0.975]
        self.assertEqual(len(actual), len(expected))
        for value, target in zip(actual, expected):
            self.assertAlmostEqual(value, target)

    def test_boolean_definition_defines_emit_glsl_bool_literals(self):
        script = textwrap.dedent(
            """
            extends SceneTree

            func read_definition(path: String) -> Dictionary:
                var file := FileAccess.open(path, FileAccess.READ)
                var parsed = JSON.parse_string(file.get_as_text())
                file.close()
                return parsed

            func _init() -> void:
                var backend_script = load("res://addons/noisemaker/runtime/nm_backend.gd")
                if backend_script == null or not backend_script.can_instantiate():
                    print("DEFINE_TEST: backend failed to load")
                    quit(1)
                    return
                var backend = backend_script.new()
                if not backend.has_method("_format_define_value"):
                    print("DEFINE_TEST: missing definition-aware formatter")
                    quit(1)
                    return
                var noise3d := read_definition("res://addons/noisemaker/effects/synth3d/noise3d.json")
                var render3d := read_definition("res://addons/noisemaker/effects/render/render3d.json")
                var curl := read_definition("res://addons/noisemaker/effects/synth/curl.json")
                var noise_source := FileAccess.get_file_as_string("res://addons/noisemaker/shaders/effects/synth3d/noise3d/precompute.glsl")
                var render_source := FileAccess.get_file_as_string("res://addons/noisemaker/shaders/effects/render/render3d/render3d.glsl")
                var curl_source := FileAccess.get_file_as_string("res://addons/noisemaker/shaders/effects/synth/curl/curl.glsl")
                var actual := [
                    backend.call("_format_define_value", "RIDGES", 0.0, noise3d, noise_source),
                    backend.call("_format_define_value", "RIDGES", 1.0, noise3d, noise_source),
                    backend.call("_format_define_value", "INVERT", 0.0, render3d, render_source),
                    backend.call("_format_define_value", "FILTERING", 0.0, render3d, render_source),
                    backend.call("_format_define_value", "OCTAVES", 4.0, noise3d, noise_source),
                    backend.call("_format_define_value", "RIDGES", 1.0, curl, curl_source),
                    backend.call("_format_define_value", "RIDGES", 1.0, curl, "// if (RIDGES)\\nif (RIDGES != 0) {}"),
                ]
                # curl's source tests RIDGES as a bool, as the reference GLSL does; the
                # inline source tests it as an int.
                var expected := ["false", "true", "false", "0", "4", "true", "1"]
                if actual == expected:
                    print("DEFINE_TEST: PASS")
                    quit(0)
                else:
                    print("DEFINE_TEST: expected=", expected, " actual=", actual)
                    quit(1)
            """
        )
        result = self._run_godot_script(script)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("DEFINE_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_parameterized_texture_dimension_applies_power(self):
        script = """
            extends SceneTree

            func _init() -> void:
                var backend_script = load("res://addons/noisemaker/runtime/nm_backend.gd")
                if backend_script == null or not backend_script.can_instantiate():
                    print("DIMENSION_TEST: backend failed to load")
                    quit(1)
                    return
                var backend = backend_script.new()
                var power_spec := {"param": "volumeSize_chain_0", "power": 2, "default": 4096}
                var multiply_spec := {"param": "volumeSize_chain_0", "multiply": 2, "default": 128}
                var actual := [
                    backend.call("_resolve_dim", power_spec, 256, {"volumeSize_chain_0": 64}),
                    backend.call("_resolve_dim", power_spec, 256, {}),
                    backend.call("_resolve_dim", multiply_spec, 256, {"volumeSize_chain_0": 32}),
                ]
                var expected := [4096, 4096, 64]
                if actual == expected:
                    print("DIMENSION_TEST: PASS")
                    quit(0)
                else:
                    print("DIMENSION_TEST: expected=", expected, " actual=", actual)
                    quit(1)
        """
        result = self._run_godot_script(script)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("DIMENSION_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_base_color_memory_sizes_like_points_emit_state_when_state_size_is_a_function(self):
        # Upstream 32d8d3e6: the runtime does not evaluate a function-valued
        # stateSize, so each texture falls back to its spec's own default.
        # pointsEmit's state and the behaviors' base color memory are
        # attachments of one agent pass, so both must fall back to the same
        # size; numeric values resolve exactly as before.
        script = """
            extends SceneTree

            func read_definition(path: String) -> Dictionary:
                var file := FileAccess.open(path, FileAccess.READ)
                var parsed = JSON.parse_string(file.get_as_text())
                file.close()
                return parsed

            func _init() -> void:
                var backend = load("res://addons/noisemaker/runtime/nm_backend.gd").new()
                var flow := read_definition("res://addons/noisemaker/effects/points/flow.json")
                var points_emit := read_definition("res://addons/noisemaker/effects/render/pointsEmit.json")
                var flow_spec: Dictionary = flow["textures"]["global_flow_base_color"]["width"]
                var state_spec: Dictionary = points_emit["textures"]["global_xyz"]["width"]
                var func_value := {"type": "Func", "src": "128"}
                var by_function := [
                    backend.call("_resolve_dim", flow_spec, 512, {"stateSize": func_value}),
                    backend.call("_resolve_dim", state_spec, 512, {"stateSize": func_value}),
                ]
                var by_number := [
                    backend.call("_resolve_dim", flow_spec, 512, {"stateSize": 128}),
                    backend.call("_resolve_dim", state_spec, 512, {"stateSize": 128}),
                ]
                if by_function == [256, 256] and by_number == [128, 128]:
                    print("BASE_COLOR_SIZE_TEST: PASS")
                    quit(0)
                else:
                    print("BASE_COLOR_SIZE_TEST: by_function=", by_function, " by_number=", by_number)
                    quit(1)
        """
        result = self._run_godot_script(script)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("BASE_COLOR_SIZE_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_volume_uniforms_clamp_power_of_two_to_texture_limit(self):
        script = """
            extends SceneTree

            func graph_with_volume_size(value: int) -> Dictionary:
                return {
                    "passes": [{
                        "uniforms": {
                            "volumeSize": value,
                            "volumeSize_chain_0": value,
                            "volumeSize_node_0": value,
                            "unrelated": value,
                        },
                    }],
                    "textures": {},
                }

            func _init() -> void:
                var backend_script = load("res://addons/noisemaker/runtime/nm_backend.gd")
                var backend = backend_script.new()
                if not backend.has_method("_clamp_graph_volume_sizes"):
                    print("VOLUME_LIMIT_TEST: missing clamp method")
                    quit(1)
                    return
                var constrained := graph_with_volume_size(128)
                var exact_fit := graph_with_volume_size(128)
                backend.call("_clamp_graph_volume_sizes", constrained, 8192)
                backend.call("_clamp_graph_volume_sizes", exact_fit, 16384)
                var constrained_uniforms: Dictionary = constrained["passes"][0]["uniforms"]
                var exact_uniforms: Dictionary = exact_fit["passes"][0]["uniforms"]
                var constrained_ok: bool = constrained_uniforms == {
                    "volumeSize": 64,
                    "volumeSize_chain_0": 64,
                    "volumeSize_node_0": 64,
                    "unrelated": 128,
                }
                var exact_ok: bool = exact_uniforms["volumeSize"] == 128 \
                    and exact_uniforms["volumeSize_chain_0"] == 128 \
                    and exact_uniforms["volumeSize_node_0"] == 128
                if constrained_ok and exact_ok:
                    print("VOLUME_LIMIT_TEST: PASS")
                    quit(0)
                else:
                    print("VOLUME_LIMIT_TEST: constrained=", constrained_uniforms, " exact=", exact_uniforms)
                    quit(1)
        """
        result = self._run_godot_script(script)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("VOLUME_LIMIT_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_mrt_budget_demotes_trailing_float_attachment_only_when_needed(self):
        script = """
            extends SceneTree

            func graph_with_mrt() -> Dictionary:
                return {
                    "passes": [{
                        "id": "pointsEmit:init",
                        "outputs": {"xyzOut": "xyz", "velOut": "vel", "rgbaOut": "rgba"},
                    }],
                    "textures": {
                        "xyz": {"format": "rgba32f"},
                        "vel": {"format": "rgba32float"},
                        "rgba": {"format": "rgba8"},
                    },
                }

            func _init() -> void:
                var backend_script = load("res://addons/noisemaker/runtime/nm_backend.gd")
                var backend = backend_script.new()
                if not backend.has_method("_apply_mrt_format_budget"):
                    print("MRT_BUDGET_TEST: missing budget method")
                    quit(1)
                    return
                var constrained := graph_with_mrt()
                var desktop := graph_with_mrt()
                backend.call("_apply_mrt_format_budget", constrained, 32)
                backend.call("_apply_mrt_format_budget", desktop, 64)
                var constrained_textures: Dictionary = constrained["textures"]
                var desktop_textures: Dictionary = desktop["textures"]
                var constrained_ok: bool = constrained_textures["xyz"]["format"] == "rgba32f" \
                    and constrained_textures["vel"]["format"] == "rgba16f" \
                    and constrained_textures["rgba"]["format"] == "rgba8"
                var desktop_ok: bool = desktop_textures["xyz"]["format"] == "rgba32f" \
                    and desktop_textures["vel"]["format"] == "rgba32float" \
                    and desktop_textures["rgba"]["format"] == "rgba8"
                if constrained_ok and desktop_ok:
                    print("MRT_BUDGET_TEST: PASS")
                    quit(0)
                else:
                    print("MRT_BUDGET_TEST: constrained=", constrained_textures, " desktop=", desktop_textures)
                    quit(1)
        """
        result = self._run_godot_script(script)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("MRT_BUDGET_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_audio_samples_pack_into_declared_scope_and_spectrum_slots(self):
        script = """
            extends SceneTree

            func _init() -> void:
                var backend_script = load("res://addons/noisemaker/runtime/nm_backend.gd")
                var backend = backend_script.new()
                if not backend.has_method("set_audio_samples"):
                    print("AUDIO_PACK_TEST: missing audio sample API")
                    quit(1)
                    return
                var waveform := PackedFloat32Array()
                waveform.resize(128)
                waveform[0] = 0.25
                waveform[1] = 0.5
                waveform[2] = 0.75
                waveform[3] = 1.0
                var spectrum := PackedFloat32Array()
                spectrum.resize(128)
                spectrum[0] = 1.0
                spectrum[1] = 0.75
                spectrum[2] = 0.5
                spectrum[3] = 0.25
                backend.call("set_audio_samples", waveform, spectrum)
                var layout := {
                    "audioWaveform_0": {"slot": 4, "components": "xyzw"},
                    "audioSpectrum_0": {"slot": 5, "components": "xyzw"},
                }
                var packed: PackedByteArray = backend.call("pack_with_layout", layout, {}, {})
                var values := packed.to_float32_array()
                var expected := PackedFloat32Array()
                expected.resize(24)
                expected[16] = 0.25
                expected[17] = 0.5
                expected[18] = 0.75
                expected[19] = 1.0
                expected[20] = 1.0
                expected[21] = 0.75
                expected[22] = 0.5
                expected[23] = 0.25
                if values == expected:
                    print("AUDIO_PACK_TEST: PASS")
                    quit(0)
                else:
                    print("AUDIO_PACK_TEST: expected=", expected, " actual=", values)
                    quit(1)
        """
        result = self._run_godot_script(script)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("AUDIO_PACK_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_nested_oscillator_uniform_is_seekable_and_scaled_when_packed(self):
        script = """
            extends SceneTree

            func _init() -> void:
                var backend_script = load("res://addons/noisemaker/runtime/nm_backend.gd")
                var backend = backend_script.new()
                if not backend.has_method("resolve_uniform_value"):
                    print("NESTED_AUTOMATION_TEST: missing runtime automation resolver")
                    quit(1)
                    return
                var rate := {
                    "type": "Oscillator", "oscType": 0,
                    "min": 0.0, "max": 1.0, "speed": 1.0, "offset": 0.0, "seed": 1.0,
                }
                var carrier := {
                    "type": "Oscillator", "oscType": 2,
                    "min": 0.0, "max": 1.0, "speed": rate, "offset": 0.0, "seed": 1.0,
                }
                var quarter = backend.call("resolve_uniform_value", carrier, 0.25, {"min": 2.0, "max": 6.0})
                var later = backend.call("resolve_uniform_value", carrier, 0.75, null)
                backend.call("resolve_uniform_value", carrier, 0.12, null)
                var repeated = backend.call("resolve_uniform_value", carrier, 0.75, null)
                var expected_quarter = 2.0 + 4.0 * fposmod(-20.0 / TAU, 1.0)
                var expected_later = fposmod(20.0 / TAU, 1.0)
                var layout := {"amount": {"slot": 0, "components": "x"}}
                var pass_data := {
                    "uniforms": {"amount": carrier},
                    "uniformSpecs": {"amount": {"min": 2.0, "max": 6.0}},
                }
                backend.set("_time", 0.25)
                var packed: PackedByteArray = backend.call("pack_with_layout", layout, {}, pass_data)
                var packed_amount = packed.to_float32_array()[0]
                var ok: bool = abs(quarter - expected_quarter) <= 1e-8 \
                    and abs(later - expected_later) <= 1e-8 \
                    and repeated == later \
                    and abs(packed_amount - expected_quarter) <= 1e-6
                if ok:
                    print("NESTED_AUTOMATION_TEST: PASS")
                    quit(0)
                else:
                    print("NESTED_AUTOMATION_TEST: quarter=", quarter, " later=", later,
                        " repeated=", repeated, " packed=", packed_amount)
                    quit(1)
        """
        result = self._run_godot_script(script)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("NESTED_AUTOMATION_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_unwritten_volume_surfaces_default_to_the_native_atlas(self):
        # Reference Pipeline.createSurfaces: an undeclared vol0..vol7 surface is a
        # 64x4096 atlas, every other undeclared surface is screen-sized.
        script = """
            extends SceneTree

            func _init() -> void:
                var Backend = load("res://addons/noisemaker/runtime/nm_backend.gd")
                var screen := Vector2i(192, 128)
                var ok: bool = Backend.default_surface_dims("global_vol0", screen) == Vector2i(64, 4096) \\
                    and Backend.default_surface_dims("global_vol7", screen) == Vector2i(64, 4096) \\
                    and Backend.default_surface_dims("global_vol8", screen) == screen \\
                    and Backend.default_surface_dims("global_geo0", screen) == screen \\
                    and Backend.default_surface_dims("global_o0", screen) == screen \\
                    and Backend.default_surface_dims("global_volume", screen) == screen
                print("VOLUME_DEFAULT_TEST: PASS" if ok else "VOLUME_DEFAULT_TEST: FAIL")
                quit(0 if ok else 1)
        """
        result = self._run_godot_script(script)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("VOLUME_DEFAULT_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_noise2d_oscillator_matches_reference_values(self):
        # [seed, speed, offset, normalized time, value] from the reference
        # Pipeline.resolveUniformValue with oscType 6, min 0.2, max 0.8.
        script = """
            extends SceneTree

            const CASES := [
                [42, 2, 0.25, 0.0, 0.37153569520483143], [42, 2, 0.25, 0.3, 0.31638284142277284],
                [42, 2, 0.25, 0.5, 0.4834248291826898], [42, 2, 0.25, 0.77, 0.2441733454840882],
                [42, 2, 0.25, 1.0, 0.37153569520483143], [7, 3.5, 0.25, 0.0, 0.5021116825577986],
                [7, 3.5, 0.25, 0.3, 0.7944889412958036], [7, 3.5, 0.25, 0.5, 0.4980402094216433],
                [7, 3.5, 0.25, 0.77, 0.41896092436175547], [123, 1, 0.0, 0.0, 0.20384239895850184],
                [123, 1, 0.0, 0.3, 0.7744775704767435], [123, 1, 0.0, 0.77, 0.7842602836739287],
                [-5, 2, 0.0, 0.0, 0.4238210856688446], [-5, 2, 0.0, 0.3, 0.417655658636201],
                [-5, 2, 0.0, 0.5, 0.5555454405731577], [-5, 2, 0.0, 0.77, 0.49712068751569827],
            ]

            func _init() -> void:
                var backend = load("res://addons/noisemaker/runtime/nm_backend.gd").new()
                var failures := []
                for case in CASES:
                    var config := {
                        "type": "Oscillator", "oscType": 6, "min": 0.2, "max": 0.8,
                        "speed": float(case[1]), "offset": float(case[2]), "seed": float(case[0]),
                    }
                    var actual = backend.call("resolve_uniform_value", config, float(case[3]), null)
                    if abs(actual - float(case[4])) > 1e-9:
                        failures.append([case, actual])
                if failures.is_empty():
                    print("NOISE2D_OSC_TEST: PASS")
                    quit(0)
                else:
                    print("NOISE2D_OSC_TEST: ", failures)
                    quit(1)
        """
        result = self._run_godot_script(script)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("NOISE2D_OSC_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_external_inputs_drive_nested_rate_and_capture_requirements_recurse(self):
        script = """
            extends SceneTree

            func oscillator(kind: int, speed) -> Dictionary:
                return {
                    "type": "Oscillator", "oscType": kind,
                    "min": 0.0, "max": 1.0, "speed": speed, "offset": 0.0, "seed": 1.0,
                }

            func _init() -> void:
                var backend = load("res://addons/noisemaker/runtime/nm_backend.gd").new()
                if not backend.has_method("get_audio_input_requirements"):
                    print("EXTERNAL_AUTOMATION_TEST: missing capture requirements")
                    quit(1)
                    return
                var midi_rate := {
                    "type": "Midi", "channel": 1, "mode": 2,
                    "min": 0.0, "max": 1.0, "sensitivity": 1.0,
                }
                var audio_rate := {
                    "type": "Audio", "band": 4,
                    "min": 0.0, "max": 1.0, "_invalid": false,
                }
                backend.call("set_midi_state", {
                    "channels": {1: {"key": 60, "velocity": 127, "gate": 1, "time": 0}},
                })
                backend.call("set_audio_state", {"raw": 1.0, "rawReady": true})
                var midi_forward = backend.call("resolve_uniform_value", oscillator(2, midi_rate), 0.0125, null)
                var audio_forward = backend.call("resolve_uniform_value", oscillator(2, audio_rate), 0.0125, null)
                backend.call("set_midi_state", {
                    "channels": {1: {"key": 60, "velocity": 0, "gate": 1, "time": 0}},
                })
                backend.call("set_audio_state", {"raw": -1.0, "rawReady": true})
                var midi_reverse = backend.call("resolve_uniform_value", oscillator(2, midi_rate), 0.0125, null)
                var audio_reverse = backend.call("resolve_uniform_value", oscillator(2, audio_rate), 0.0125, null)

                var inner := {
                    "type": "Audio", "band": 4, "min": 0.0, "max": 1.0, "_invalid": false,
                    "channel": 2, "name": "Inner Interface", "id": "inner-id",
                }
                var outer := {
                    "type": "Audio", "band": 0, "min": inner, "max": 1.0, "_invalid": false,
                    "channel": 1, "name": "Outer Interface", "id": "outer-id",
                }
                var requirements: Dictionary = backend.call("get_audio_input_requirements", {
                    "passes": [
                        {"uniforms": {"amount": outer}},
                        {
                            "effectKey": "synth.scope", "namespace": "synth", "func": "scope",
                            "uniforms": {},
                        },
                    ],
                })
                var ids := []
                for requirement in requirements["selected"]:
                    ids.append(requirement["id"])
                ids.sort()
                var invalid_outer := {
                    "type": "Audio", "band": 0, "min": inner, "max": 1.0, "_invalid": true,
                }
                var invalid_requirements: Dictionary = backend.call("get_audio_input_requirements", {
                    "passes": [{"uniforms": {"amount": invalid_outer}}],
                })
                var invalid_value = backend.call("resolve_uniform_value", invalid_outer, 0.5, null)

                backend.call("set_audio_state", {
                    "devices": {
                        "actual-id": {
                            "name": "Shared Name", "connected": true,
                            "channels": {1: {"low": 0.8}},
                        },
                    },
                })
                var missing_id := {
                    "type": "Audio", "band": 0, "min": 0.0, "max": 1.0, "_invalid": false,
                    "channel": 1, "name": "Shared Name", "id": "missing-id",
                }
                var missing_id_value = backend.call("resolve_uniform_value", missing_id, 0.5, null)
                var cyclic := oscillator(0, 1.0)
                cyclic["speed"] = cyclic
                var cyclic_value = backend.call("resolve_uniform_value", cyclic, 0.25, null)
                var ok: bool = abs(midi_forward - 0.25) <= 1e-8 \
                    and abs(audio_forward - 0.25) <= 1e-8 \
                    and abs(midi_reverse - 0.75) <= 1e-8 \
                    and abs(audio_reverse - 0.75) <= 1e-8 \
                    and ids == ["inner-id", "outer-id"] \
                    and requirements["needsLegacy"] \
                    and invalid_requirements["selected"].is_empty() \
                    and invalid_value == 0.0 \
                    and missing_id_value == 0.0 \
                    and cyclic_value == 0.0
                if ok:
                    print("EXTERNAL_AUTOMATION_TEST: PASS")
                    quit(0)
                else:
                    print("EXTERNAL_AUTOMATION_TEST: midi=", midi_forward, "/", midi_reverse,
                        " audio=", audio_forward, "/", audio_reverse, " ids=", ids,
                        " invalid=", invalid_requirements, "/", invalid_value,
                        " missing-id=", missing_id_value, " cyclic=", cyclic_value)
                    quit(1)
        """
        result = self._run_godot_script(script)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("EXTERNAL_AUTOMATION_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_midi_expression_modes_and_default_audio_selection(self):
        script = """
            extends SceneTree

            class MidiState extends RefCounted:
                var channel := {"key": 60, "gate": 0, "velocity": 100,
                    "cc": {74: 127}, "cc14": {31: 16383}, "nrpn": {1234: 8192},
                    "pitchBend": 0, "pressure": 127, "polyPressure": {60: 64}}
                func get_channel(_number):
                    return channel
                func get_zone_voice(_config):
                    return {"channel": channel, "key": 60, "velocity": 100, "time": 0}

            class AudioState extends RefCounted:
                func get_device_channel_state(config):
                    return {"raw": 1, "rawReady": true} if config.get("channel") == 32 else null

            func _init() -> void:
                var backend = load("res://addons/noisemaker/runtime/nm_backend.gd").new()
                backend.set_midi_state(MidiState.new())
                backend.set_audio_state(AudioState.new())
                var cases := [[5, {"cc": 74}, 1.0], [6, {"cc": 31}, 1.0],
                    [7, {"nrpn": 1234}, 8192.0 / 16383.0], [8, {}, 0.0],
                    [9, {}, 1.0], [10, {}, 64.0 / 127.0]]
                for item in cases:
                    for selector in [{"channel": 2}, {"zone": 0, "members": 5}]:
                        var value := {"type": "Midi", "mode": item[0], "min": 0.25, "max": 0.75}
                        value.merge(item[1]); value.merge(selector)
                        var actual = backend.resolve_uniform_value(value, 0, null)
                        if abs(actual - (0.25 + item[2] * 0.5)) > 1e-12:
                            print("EXPRESSION_TEST: mismatch ", value, " actual=", actual)
                            quit(1); return
                var audio := {"type": "Audio", "band": 4, "channel": 32, "min": 0.25, "max": 0.75}
                if backend.resolve_uniform_value(audio, 0, null) != 0.75:
                    quit(2); return
                var requirements = backend.get_audio_input_requirements({"passes": [{"uniforms": {"amount": audio}}]})
                if requirements["selected"].size() != 1 or requirements["selected"][0]["name"] != null:
                    print("EXPRESSION_TEST: requirements ", requirements)
                    quit(3); return
                for selector in [{"channel": 33}, {"name": "Input"}, {"channel": 32, "id": "missing-name"}]:
                    var invalid := {"type": "Audio", "band": 4, "min": 0.25, "max": 0.75}
                    invalid.merge(selector)
                    if backend.resolve_uniform_value(invalid, 0, null) != 0.25:
                        quit(4); return
                print("EXPRESSION_TEST: PASS")
                quit(0)
        """
        result = self._run_godot_script(script)
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("EXPRESSION_TEST: PASS", result.stdout)

    def test_blend_factor_names_accept_definition_json_casing(self):
        script = """
            extends SceneTree

            func _init() -> void:
                var backend_script = load("res://addons/noisemaker/runtime/nm_backend.gd")
                var backend = backend_script.new()
                var upper = backend.call("_blend_factor", "ONE")
                var lower = backend.call("_blend_factor", "one")
                if upper == lower and upper == RenderingDevice.BLEND_FACTOR_ONE:
                    print("BLEND_CASE_TEST: PASS")
                    quit(0)
                else:
                    print("BLEND_CASE_TEST: upper=", upper, " lower=", lower)
                    quit(1)
        """
        result = self._run_godot_script(script)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("BLEND_CASE_TEST: PASS", result.stdout, result.stdout + result.stderr)
        self.assertNotIn("unknown blend factor", result.stdout + result.stderr)

    def test_blend_factor_pairs_preserve_zero_and_color_aliases(self):
        result = self._run_godot_script('''
            extends SceneTree
            const Backend = preload("res://addons/noisemaker/runtime/nm_backend.gd")
            func _init():
                var backend = Backend.new()
                var factors = {
                    "ONE": RenderingDevice.BLEND_FACTOR_ONE,
                    "ZERO": RenderingDevice.BLEND_FACTOR_ZERO,
                    "SRC_COLOR": RenderingDevice.BLEND_FACTOR_SRC_COLOR,
                    "DST_COLOR": RenderingDevice.BLEND_FACTOR_DST_COLOR,
                    "ONE_MINUS_SRC_COLOR": RenderingDevice.BLEND_FACTOR_ONE_MINUS_SRC_COLOR,
                    "ONE_MINUS_DST_COLOR": RenderingDevice.BLEND_FACTOR_ONE_MINUS_DST_COLOR,
                    "SRC_ALPHA": RenderingDevice.BLEND_FACTOR_SRC_ALPHA,
                    "ONE_MINUS_SRC_ALPHA": RenderingDevice.BLEND_FACTOR_ONE_MINUS_SRC_ALPHA,
                    "DST_ALPHA": RenderingDevice.BLEND_FACTOR_DST_ALPHA,
                    "ONE_MINUS_DST_ALPHA": RenderingDevice.BLEND_FACTOR_ONE_MINUS_DST_ALPHA}
                for name in factors:
                    for spelling in [name, name.to_lower().replace("_", "-")]:
                        for slot in [0, 1]:
                            var pair = ["ZERO", "ZERO"]
                            pair[slot] = spelling
                            var resolved = backend._resolve_blend({"blend": pair})
                            var actual = [resolved.src, resolved.dst]
                            if not resolved.enable or actual[slot] != factors[name] or actual[1 - slot] != RenderingDevice.BLEND_FACTOR_ZERO:
                                print("BLEND_FACTORS_TEST: mismatch ", pair, " ", resolved)
                                quit(1); return
                print("BLEND_FACTORS_TEST: PASS")
                quit(0)
        ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("BLEND_FACTORS_TEST: PASS", result.stdout)
        self.assertNotIn("unknown blend factor", result.stdout + result.stderr)

    def test_triangle_screen_count_uses_mesh_or_one_triangle(self):
        result = self._run_godot_script('''
            extends SceneTree
            const Backend = preload("res://addons/noisemaker/runtime/nm_backend.gd")
            func _init():
                var backend = Backend.new()
                for dimensions in [{}, {"mesh": Vector2i(3, 2)}]:
                    backend._tex_dims = dimensions
                    for count in ["auto", "screen", "input"]:
                        var pass_spec = {"drawMode": "triangles", "count": count,
                            "inputs": {"meshPositions": "mesh"},
                            "countUniform": "vertices", "uniforms": {"vertices": 0}}
                        var actual = backend._resolve_count(pass_spec)
                        var expected = 3 if dimensions.is_empty() else 6
                        if actual != expected:
                            print("TRIANGLE_COUNT_TEST: ", count, " expected=", expected, " actual=", actual)
                            quit(1); return
                print("TRIANGLE_COUNT_TEST: PASS")
                quit(0)
        ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("TRIANGLE_COUNT_TEST: PASS", result.stdout)

    # reference pipeline.js getUniforms: with a tile context active,
    # fullResolution, invFullResolution and the aspect ratio describe the full
    # image, not the tile canvas. ZERO clears the tile context.
    def test_tiled_aspect_ratio_uses_full_resolution(self):
        result = self._run_godot_script('''
            extends SceneTree
            const Backend = preload("res://addons/noisemaker/runtime/nm_backend.gd")

            func check(failures: Array, label: String, actual: Array, expected: Array) -> void:
                if actual.size() != expected.size():
                    failures.append("%s: size %d != %d" % [label, actual.size(), expected.size()])
                    return
                for i in actual.size():
                    if absf(float(actual[i]) - float(expected[i])) > 1e-9:
                        failures.append("%s[%d]: %s != %s" % [label, i, actual[i], expected[i]])

            func _init() -> void:
                var failures := []
                var backend = Backend.new()
                backend.screen = Vector2i(256, 256)
                backend.set_tile_context(Vector2i(512, 256), Vector2.ZERO)
                # 256x256 tile of a 512x256 full image.
                check(failures, "tiled fullResolution", backend._engine_value("fullResolution"), [512.0, 256.0])
                check(failures, "tiled invFullResolution", backend._engine_value("invFullResolution"), [1.0 / 512.0, 1.0 / 256.0])
                check(failures, "tiled aspectRatio", backend._engine_value("aspectRatio"), [2.0])
                check(failures, "tiled aspectInv", backend._engine_value("aspectInv"), [0.5])
                check(failures, "tiled resolution", backend._engine_value("resolution"), [256.0, 256.0])
                var state: Dictionary = backend._frame_state()
                check(failures, "tiled frame aspectRatio", [state["aspectRatio"]], [2.0])
                check(failures, "tiled frame aspectInv", [state["aspectInv"]], [0.5])
                check(failures, "tiled frame fullResolution", state["fullResolution"], [512.0, 256.0])
                check(failures, "tiled frame invFullResolution", state["invFullResolution"], [1.0 / 512.0, 1.0 / 256.0])
                check(failures, "tiled frame resolution", state["resolution"], [256.0, 256.0])
                # ZERO clears the tile context: aspect follows screen again.
                backend.screen = Vector2i(256, 128)
                backend.set_tile_context(Vector2i.ZERO, Vector2.ZERO)
                check(failures, "untiled fullResolution", backend._engine_value("fullResolution"), [256.0, 128.0])
                check(failures, "untiled aspectRatio", backend._engine_value("aspectRatio"), [2.0])
                check(failures, "untiled aspectInv", backend._engine_value("aspectInv"), [0.5])
                state = backend._frame_state()
                check(failures, "untiled frame aspectRatio", [state["aspectRatio"]], [2.0])
                check(failures, "untiled frame aspectInv", [state["aspectInv"]], [0.5])
                if failures.is_empty():
                    print("TILED_ASPECT_TEST: PASS")
                    quit(0)
                else:
                    print("TILED_ASPECT_TEST: ", failures)
                    quit(1)
        ''')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("TILED_ASPECT_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_synthesized_mat3_uniform_uses_three_std140_columns(self):
        script = """
            extends SceneTree

            func _init() -> void:
                var backend_script = load("res://addons/noisemaker/runtime/nm_backend.gd")
                var backend = backend_script.new()
                var globals := {
                    "basis": {
                        "type": "mat3",
                        "uniform": "cubeBasis",
                        "default": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0],
                    }
                }
                var layout: Dictionary = backend.call("_synth_layout", "test", "mat3", globals)
                var header: String = backend.call("_synth_header", layout)
                var packed: PackedByteArray = backend.call("pack_with_layout", layout, globals, {})
                var values := packed.to_float32_array()
                var spec: Dictionary = layout.get("cubeBasis", {})
                var slot := int(spec.get("slot", -1))
                var matrix_ok: bool = spec.get("columns") == 3 \
                    and header.contains("mat3(data[%d].xyz, data[%d].xyz, data[%d].xyz)" % [slot, slot + 1, slot + 2]) \
                    and values[slot * 4] == 1.0 and values[slot * 4 + 2] == 3.0 \
                    and values[(slot + 1) * 4] == 4.0 and values[(slot + 2) * 4 + 2] == 9.0
                if matrix_ok:
                    print("MAT3_LAYOUT_TEST: PASS")
                    quit(0)
                else:
                    print("MAT3_LAYOUT_TEST: layout=", layout, " header=", header, " values=", values)
                    quit(1)
        """
        result = self._run_godot_script(script)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("MAT3_LAYOUT_TEST: PASS", result.stdout, result.stdout + result.stderr)

    # The reference's ViewContext.latch(width, height, tileRegion) then
    # writeGlobals(globals, 'webgl2') for the default program camera, at the
    # pinned reference commit. Matrices are column-major.
    VIEW_GLOBALS_REFERENCE = {
        "full": {
            "viewMatrix": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, -5, 1],
            "projectionMatrix": [1.7320507764816284, 0, 0, 0, 0, 1.7320507764816284, 0, 0, 0, 0, -1.0002000331878662, -1, 0, 0, -0.20002000033855438, 0],
            "inverseViewProjection": [0.5773502588272095, 0, 0, 0, 0, 0.5773502588272095, 0, 0, 0, 0, -24.99749183654785, -4.99949836730957, 0, 0, 24.002490997314453, 5.000498294830322],
            "viewPosition": [0, 0, 5],
            "viewNear": [0.1],
            "viewFar": [1000],
            "viewTanHalfFov": [0.5773502691896257],
            "viewOrthoHeight": [2],
        },
        "wide": {
            "viewMatrix": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, -5, 1],
            "projectionMatrix": [0.9742785692214966, 0, 0, 0, 0, 1.7320507764816284, 0, 0, 0, 0, -1.0002000331878662, -1, 0, 0, -0.20002000033855438, 0],
            "inverseViewProjection": [1.0264004468917847, 0, 0, 0, 0, 0.5773502588272095, 0, 0, 0, 0, -24.99749183654785, -4.99949836730957, 0, 0, 24.002490997314453, 5.000498294830322],
            "viewPosition": [0, 0, 5],
            "viewNear": [0.1],
            "viewFar": [1000],
            "viewTanHalfFov": [0.5773502691896257],
            "viewOrthoHeight": [2],
        },
        "tile": {
            "viewMatrix": [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, -5, 1],
            "projectionMatrix": [2.598076105117798, 0, 0, 0, 0, 5.196152210235596, 0, 0, 1, 0, -1.0002000331878662, -1, 0, 0, -0.20002000033855438, 0],
            "inverseViewProjection": [0.38490018248558044, 0, 0, 0, 0, 0.19245009124279022, 0, 0, -2.7755575615628914e-16, 0, -24.99749183654785, -4.99949836730957, 0.38490018248558044, 0, 24.002490997314453, 5.000498294830322],
            "viewPosition": [0, 0, 5],
            "viewNear": [0.1],
            "viewFar": [1000],
            "viewTanHalfFov": [0.5773502691896257],
            "viewOrthoHeight": [2],
        },
    }

    def test_synthesized_layout_packs_reference_view_globals(self):
        script = """
            extends SceneTree

            func _init() -> void:
                var backend = load("res://addons/noisemaker/runtime/nm_backend.gd").new()
                var cases: Dictionary = JSON.parse_string('__EXPECTED__')
                var geometry := {
                    "full": [Vector2i(1024, 1024), Vector2i.ZERO, Vector2.ZERO],
                    "wide": [Vector2i(640, 360), Vector2i.ZERO, Vector2.ZERO],
                    "tile": [Vector2i(512, 256), Vector2i(1024, 768), Vector2(512, 256)],
                }
                var layout: Dictionary = backend.call("_synth_layout", "test", "view", {})
                var header: String = backend.call("_synth_header", layout)
                var failures := []
                if not header.contains("#define viewMatrix mat4(") or not header.contains("#define viewOrthoHeight data["):
                    failures.append("header: " + header)
                for case_name in geometry:
                    backend.screen = geometry[case_name][0]
                    backend.call("set_tile_context", geometry[case_name][1], geometry[case_name][2])
                    var packed: PackedByteArray = backend.call("pack_with_layout", layout, {}, {})
                    var values := packed.to_float32_array()
                    var want: Dictionary = cases[case_name]
                    for uniform in want:
                        var spec: Dictionary = layout.get(uniform, {})
                        if spec.is_empty():
                            failures.append("%s: %s missing from the layout" % [case_name, uniform])
                            continue
                        var slot := int(spec["slot"])
                        var offsets: Array = backend.call("_comp_offsets", str(spec["components"]))
                        var expected_values: Array = want[uniform]
                        for i in expected_values.size():
                            var index := slot * 4 + (i if int(spec.get("columns", 1)) == 4 else int(offsets[i]))
                            var expected_value := PackedFloat32Array([float(expected_values[i])])[0]
                            # Within float32 precision: the host libm's tan() and JavaScript's
                            # Math.tan() can differ by an ulp, which leaves about 1e-16 where the
                            # reference rounds a tile frustum term to exactly 0.
                            if absf(values[index] - expected_value) > 1e-6 * maxf(1.0, absf(expected_value)):
                                failures.append("%s %s[%d]: %s != %s" % [case_name, uniform, i, values[index], expected_value])
                if failures.is_empty():
                    print("VIEW_GLOBALS_TEST: PASS")
                    quit(0)
                else:
                    print("VIEW_GLOBALS_TEST: ", failures)
                    quit(1)
        """.replace("__EXPECTED__", json.dumps(self.VIEW_GLOBALS_REFERENCE))
        result = self._run_godot_script(script)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("VIEW_GLOBALS_TEST: PASS", result.stdout, result.stdout + result.stderr)

    # math.js viewUp fallbacks for collinear and zero up, and view-context.js
    # resolveTile rejection of non-finite tile offsets.
    def test_view_context_up_fallbacks_and_finite_tile_offsets(self):
        script = """
            extends SceneTree

            const ViewContext = preload("res://addons/noisemaker/runtime/view_context.gd")

            func close(a: Array, b: Array) -> bool:
                if a.size() != b.size():
                    return false
                for i in a.size():
                    var av := float(a[i])
                    var bv := float(b[i])
                    if not is_finite(av) or absf(av - bv) > 1e-6 * maxf(1.0, absf(bv)):
                        return false
                return true

            func finite_and_nonzero(values: Array) -> bool:
                var nonzero := false
                for v in values:
                    var fv := float(v)
                    if not is_finite(fv):
                        return false
                    if fv != 0.0:
                        nonzero = true
                return nonzero

            func _init() -> void:
                var failures := []
                var top_expected := [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, -1.0, 0.0, 0.0, 0.0, 0.0, -5.0, 1.0]
                var top_look := ViewContext.look_at([0.0, 5.0, 0.0], [0.0, 0.0, 0.0], [0.0, 1.0, 0.0])
                if not close(top_look, top_expected):
                    failures.append("look_at top: %s" % [top_look])
                var top_globals: Dictionary = ViewContext.view_globals(
                    1024, 1024, Vector2.ZERO, Vector2i.ZERO,
                    {"pos": [0, 5, 0], "target": [0, 0, 0], "up": [0, 1, 0]}
                )
                if not close(top_globals["viewMatrix"], top_expected):
                    failures.append("view_globals top: %s" % [top_globals["viewMatrix"]])
                if not finite_and_nonzero(top_globals["inverseViewProjection"]):
                    failures.append("view_globals top invVP: %s" % [top_globals["inverseViewProjection"]])
                var zero_expected := [1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, -5.0, 1.0]
                var zero_look := ViewContext.look_at([0.0, 0.0, 5.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0])
                if not close(zero_look, zero_expected):
                    failures.append("look_at zero up: %s" % [zero_look])
                var zero_globals: Dictionary = ViewContext.view_globals(
                    1024, 1024, Vector2.ZERO, Vector2i.ZERO, {"up": [0, 0, 0]}
                )
                if not close(zero_globals["viewMatrix"], zero_expected):
                    failures.append("view_globals zero up: %s" % [zero_globals["viewMatrix"]])
                if not finite_and_nonzero(zero_globals["inverseViewProjection"]):
                    failures.append("view_globals zero up invVP: %s" % [zero_globals["inverseViewProjection"]])
                var untiled: Dictionary = ViewContext.view_globals(512, 256, Vector2.ZERO, Vector2i.ZERO)
                for offset in [Vector2(NAN, 0), Vector2(INF, 0), Vector2(0, NAN), Vector2(0, -INF)]:
                    var tile := ViewContext.resolve_tile(512, 256, offset, Vector2i(1024, 768))
                    if not tile.is_empty():
                        failures.append("resolve_tile %s: %s" % [offset, tile])
                    var globals: Dictionary = ViewContext.view_globals(512, 256, offset, Vector2i(1024, 768))
                    for uniform in ["projectionMatrix", "inverseViewProjection"]:
                        var values: Array = globals[uniform]
                        if not close(values, untiled[uniform]):
                            failures.append("view_globals %s %s: %s" % [offset, uniform, values])
                        for v in values:
                            if not is_finite(float(v)):
                                failures.append("view_globals %s %s non-finite: %s" % [offset, uniform, values])
                if failures.is_empty():
                    print("VIEW_CONTEXT_FALLBACK_TEST: PASS")
                    quit(0)
                else:
                    print("VIEW_CONTEXT_FALLBACK_TEST: ", failures)
                    quit(1)
        """
        result = self._run_godot_script(script)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("VIEW_CONTEXT_FALLBACK_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_lens_warp_packs_inherited_pipeline_speed_without_definition_drift(self):
        script = """
            extends SceneTree

            func _init() -> void:
                var backend_script = load("res://addons/noisemaker/runtime/nm_backend.gd")
                var backend = backend_script.new()
                var globals := {
                    "displacement": {"type": "float", "uniform": "displacement", "default": 0.0625},
                    "antialias": {"type": "boolean", "uniform": "antialias", "default": true},
                }
                var layout: Dictionary = backend.call("_synth_layout", "filter", "lensWarp", globals)
                var speed_spec: Dictionary = layout.get("speed", {})
                var packed: PackedByteArray = backend.call(
                    "pack_with_layout", layout, globals, {"uniforms": {"speed": 7.0}}
                )
                var values := packed.to_float32_array()
                var slot := int(speed_spec.get("slot", -1))
                var offsets: Array = backend.call("_comp_offsets", str(speed_spec.get("components", "")))
                var speed_ok: bool = slot >= 0 and offsets.size() == 1 \
                    and values[slot * 4 + int(offsets[0])] == 7.0
                if speed_ok:
                    print("LENS_WARP_SPEED_TEST: PASS")
                    quit(0)
                else:
                    print("LENS_WARP_SPEED_TEST: layout=", layout, " values=", values)
                    quit(1)
        """
        result = self._run_godot_script(script)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("LENS_WARP_SPEED_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_orchestrator_texture_specs_extracts_policy_and_pass_keys(self):
        script = """
            extends SceneTree

            func _init() -> void:
                var Orchestrator := load("res://addons/noisemaker/compiler/graph/orchestrator.gd")
                var orchestrator = Orchestrator.new(null)
                var texture_specs := {
                    "tex2d": {
                        "width": 128,
                        "height": 128,
                        "format": "rgba8",
                        "mipmaps": true,
                        "persistent": true
                    },
                    "tex3d": {
                        "width": 32,
                        "height": 32,
                        "depth": 32,
                        "is3D": true,
                        "filter": "linear"
                    }
                }
                var extracted: Dictionary = orchestrator.call("_extract_texture_specs", [], texture_specs)
                var t2 = extracted.get("tex2d", {})
                var t3 = extracted.get("tex3d", {})
                var ok: bool = t2.get("mipmaps") == true \
                    and t2.get("persistent") == true \
                    and t3.get("filter") == "linear" \
                    and t3.get("is3D") == true \
                    and t3.get("depth") == 32
                if ok:
                    print("TEXTURE_SPECS_TEST: PASS")
                    quit(0)
                else:
                    print("TEXTURE_SPECS_TEST: extracted=", extracted)
                    quit(1)
        """
        result = self._run_godot_script(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("TEXTURE_SPECS_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_expander_propagates_sampler_types_and_clear(self):
        script = """
            extends SceneTree

            func _init() -> void:
                var Expander := load("res://addons/noisemaker/compiler/graph/expander.gd")
                var EffectRegistry := load("res://addons/noisemaker/compiler/lang/effect_registry.gd")
                var reg = EffectRegistry.new()
                reg.call("_register_effect", {
                    "name": "mock",
                    "namespace": "mock",
                    "func": "synth",
                    "passes": [{
                        "program": "synth_prog",
                        "samplerTypes": {"noiseTex": "sampler3D"},
                        "clear": true,
                        "type": "render",
                        "inputs": {},
                        "outputs": {"color": "outputTex"}
                    }],
                    "globals": {}
                })
                var compilation_result := {
                    "plans": [{
                        "chain": [{
                            "op": "mock.synth",
                            "temp": 0,
                            "args": {}
                        }],
                        "write": "o0"
                    }],
                    "render": "o0"
                }
                var expander = Expander.new(reg)
                var expanded: Dictionary = expander.expand(compilation_result)
                var passes: Array = expanded.get("passes", [])
                var synth_pass = passes[0] if passes.size() > 0 else {}
                var ok: bool = synth_pass.get("samplerTypes", {}).get("noiseTex") == "sampler3D" \
                    and synth_pass.get("clear") == true \
                    and synth_pass.get("type") == "render"
                if ok:
                    print("EXPANDER_PASS_FIELDS_TEST: PASS")
                    quit(0)
                else:
                    print("EXPANDER_PASS_FIELDS_TEST: expanded=", expanded)
                    quit(1)
        """
        result = self._run_godot_script(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("EXPANDER_PASS_FIELDS_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_texture_pooling_plan_groups_and_guards(self):
        script = """
            extends SceneTree

            func _init() -> void:
                var Backend := load("res://addons/noisemaker/runtime/nm_backend.gd")
                var backend = Backend.new()
                var plain := {"width": 64, "height": 64, "format": "rgba16f"}
                var textures := {
                    "a": plain.duplicate(), "b": plain.duplicate(),
                    "c": plain.duplicate(), "d": plain.duplicate(),
                    "e": plain.duplicate(), "f": plain.duplicate(),
                    "g": plain.duplicate(), "h": plain.duplicate(),
                    "i": plain.duplicate(), "i2": plain.duplicate(),
                    "j": plain.duplicate(), "j2": plain.duplicate(),
                    "k": plain.duplicate(), "k2": plain.duplicate(),
                    "l3": plain.duplicate(), "l3b": plain.duplicate(),
                    "m": plain.duplicate(), "m2": plain.duplicate(),
                    "n": plain.duplicate(),
                }
                textures["j"]["persistent"] = true
                textures["j2"]["persistent"] = true
                textures["k"]["mipmaps"] = true
                textures["k2"]["mipmaps"] = true
                textures["l3"]["is3D"] = true
                textures["l3b"]["is3D"] = true
                textures["m2"]["width"] = 128
                var allocations := {
                    "a": "phys_0", "b": "phys_0",
                    "c": "phys_1", "d": "phys_1",
                    "e": "phys_2", "f": "phys_2",
                    "g": "phys_3", "h": "phys_3",
                    "i": "phys_4", "i2": "phys_4",
                    "j": "phys_5", "j2": "phys_5",
                    "k": "phys_6", "k2": "phys_6",
                    "l3": "phys_7", "l3b": "phys_7",
                    "m": "phys_8", "m2": "phys_8",
                    "n": "phys_9",
                    "global_o1": "phys_10", "global_tmp": "phys_10",
                }
                var passes := [
                    # a: plain write-only, but its group-mate b is guarded below
                    # -> the whole physical group falls back standalone
                    {"outputs": {"color": "a"}, "program": "p1"},
                    # c/d: written by later passes (c's first touch is a write,
                    # pass 3 reads c after pass 2 wrote it) -> poolable; the
                    # analyzer only groups non-overlapping live ranges
                    {"inputs": {"src": "b"}, "outputs": {"color": "c"}, "program": "p1"},
                    {"inputs": {"src": "c"}, "outputs": {"color": "d"}, "program": "p1"},
                    {"outputs": {"color": "d"}, "program": "p2"},
                    # e: written by a drawMode (scatter) pass -> partially written
                    {"outputs": {"color": "e"}, "drawMode": "points", "program": "p1"},
                    # f: written by a viewport pass without clear -> partially written
                    {"outputs": {"color": "f"}, "viewport": {"width": 32}, "program": "p1"},
                    # g: written by a full-clear viewport pass -> stays poolable
                    {"outputs": {"color": "g"}, "viewport": {"width": 64}, "clear": true, "program": "p1"},
                    # h: plain write-only -> pools with a
                    {"outputs": {"color": "h"}, "program": "p1"},
                    # i pair: pooled
                    {"outputs": {"color": "i"}, "program": "p3"},
                    {"outputs": {"color": "i2"}, "program": "p3"},
                    # j pair: persistent policy -> excluded
                    {"outputs": {"color": "j"}, "program": "p4"},
                    {"outputs": {"color": "j2"}, "program": "p4"},
                    # k pair: mipmaps policy -> excluded
                    {"outputs": {"color": "k"}, "program": "p5"},
                    {"outputs": {"color": "k2"}, "program": "p5"},
                    # l3 pair: 3D -> excluded
                    {"outputs": {"color": "l3"}, "program": "p6"},
                    {"outputs": {"color": "l3b"}, "program": "p6"},
                    # m pair: signature mismatch -> excluded
                    {"outputs": {"color": "m"}, "program": "p7"},
                    {"outputs": {"color": "m2"}, "program": "p7"},
                ]
                var plan: Dictionary = backend.call("build_texture_pooling_plan", allocations, textures, passes)
                # Guarded members fall back to STANDALONE textures: they get no
                # alias at all (reference skips them from the physical group, and
                # a group that shrinks below 2 members is not pooled either).
                var ok: bool = \\
                    not plan.has("a") and not plan.has("b") \\
                    and plan.get("c", "") == "c" and plan.get("d", "") == "c" \\
                    and not plan.has("e") \\
                    and not plan.has("f") \\
                    and plan.get("g", "") == "g" and plan.get("h", "") == "g" \\
                    and plan.get("i", "") == "i" and plan.get("i2", "") == "i" \\
                    and not plan.has("j") and not plan.has("j2") \\
                    and not plan.has("k") and not plan.has("k2") \\
                    and not plan.has("l3") and not plan.has("l3b") \\
                    and not plan.has("m") and not plan.has("m2") \\
                    and not plan.has("n") \\
                    and not plan.has("global_o1") and not plan.has("global_tmp")
                if ok:
                    print("POOLING_PLAN_TEST: PASS")
                    quit(0)
                else:
                    print("POOLING_PLAN_TEST: plan=", plan)
                    quit(1)
        """
        result = self._run_godot_script(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("POOLING_PLAN_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_texture_pooling_disabled_by_default(self):
        script = """
            extends SceneTree

            func _init() -> void:
                var Backend := load("res://addons/noisemaker/runtime/nm_backend.gd")
                var backend = Backend.new()
                if backend.texture_pooling != false:
                    print("POOLING_DEFAULT_TEST: pooling=", backend.texture_pooling)
                    quit(1)
                    return
                backend.set_texture_pooling(true)
                if backend.texture_pooling != true:
                    print("POOLING_DEFAULT_TEST: setter failed")
                    quit(1)
                    return
                backend.set_texture_pooling(false)
                var plain := {"width": 64, "height": 64, "format": "rgba16f"}
                var allocations := {"a": "phys_0", "b": "phys_0"}
                var passes := [
                    {"outputs": {"color": "a"}, "program": "p1"},
                    {"outputs": {"color": "b"}, "program": "p1"},
                ]
                var plan: Dictionary = backend.call("build_texture_pooling_plan",
                    allocations, {"a": plain.duplicate(), "b": plain.duplicate()}, passes)
                var ok: bool = plan.get("a", "") == "a" and plan.get("b", "") == "a" \\
                    and backend.texture_pooling == false
                if ok:
                    print("POOLING_DEFAULT_TEST: PASS")
                    quit(0)
                else:
                    print("POOLING_DEFAULT_TEST: plan=", plan)
                    quit(1)
        """
        result = self._run_godot_script(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("POOLING_DEFAULT_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_texture_pooling_runtime_aliases_and_regroup_release(self):
        script = """
            extends SceneTree

            # Exercises the pooling runtime bookkeeping (allocate-skip + alias
            # application + regroup release) headless over the static seams with
            # a counting free callable; RIDs come from ImageTexture (valid and
            # unique headless). Double-frees of a shared storage RID are
            # observable in the free counts.
            func _init() -> void:
                var Backend := load("res://addons/noisemaker/runtime/nm_backend.gd")
                var BackendScript = Backend
                var live := []
                var frees := {}
                var free_rid := func(rid: RID) -> void:
                    var key = rid.get_id()
                    frees[key] = int(frees.get(key, 0)) + 1
                    live = live.filter(func(t): return t.get_rid() != rid)
                var make_tex := func() -> RID:
                    var tex := ImageTexture.new()
                    live.append(tex)
                    return tex.get_rid()
                var textures := {}
                var aliases := {"t1": "t1", "t2": "t1"}
                var storage: RID = make_tex.call()
                var stale: RID = make_tex.call()
                textures["t1"] = storage
                textures["t2"] = stale
                # 1. Alias application: t2's own texture is freed exactly once
                #    and both ids bind the shared storage.
                BackendScript.call("apply_texture_aliases", textures, aliases, free_rid)
                var ok: bool = textures["t1"] == storage and textures["t2"] == storage \\
                    and int(frees.get(stale.get_id(), 0)) == 1 \\
                    and int(frees.get(storage.get_id(), 0)) == 0
                # 2. Regroup release: the group dissolves (t2 -> its own id) so
                #    the shared storage RID is freed exactly once and both map
                #    entries are dropped.
                BackendScript.call("release_regrouped_textures", textures, aliases,
                    {"t1": "t1"}, free_rid)
                ok = ok and not textures.has("t1") and not textures.has("t2") \\
                    and int(frees.get(storage.get_id(), 0)) == 1
                # 3. Unchanged group survives: a matching next plan frees nothing
                #    and keeps the shared entries.
                textures["t1"] = storage
                textures["t2"] = storage
                BackendScript.call("release_regrouped_textures", textures, aliases,
                    aliases, free_rid)
                ok = ok and textures["t1"] == storage and textures["t2"] == storage \\
                    and int(frees.get(storage.get_id(), 0)) == 1
                # 4. No RID was ever freed more than once.
                var max_free := 0
                for key in frees:
                    max_free = max(max_free, int(frees[key]))
                ok = ok and max_free == 1
                if ok:
                    print("POOLING_RUNTIME_TEST: PASS")
                    quit(0)
                else:
                    print("POOLING_RUNTIME_TEST: frees=", frees, " textures=", textures)
                    quit(1)
        """
        result = self._run_godot_script(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("POOLING_RUNTIME_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_resolve_dim_resolution_keyword(self):
        # Upstream a0e9bbff: resolveDimension must recognize
        # the validator-accepted 'resolution' keyword (DIM_KEYWORDS) like
        # 'screen'/'auto'/'input'. The port's _resolve_dim resolves all four to
        # the screen dimension, so the value is not observable; the guard is
        # source-level: the recognized-keyword condition must name every
        # reference DIM_KEYWORDS entry. Removing 'resolution' makes this red.
        source = open("godot/addons/noisemaker/runtime/nm_backend.gd").read()
        start = source.index("func _resolve_dim(")
        body = source[start:source.index("func ", start + 1)]
        self.assertIn('s == "screen" or s == "auto" or s == "input" or s == "resolution"', body)

    def test_fallback_diagnostics_recorded(self):
        script = """
            extends SceneTree

            # Upstream e24c844f8dad: historically-silent fallbacks
            # surface structured records on a capped DiagnosticCollector instead
            # of pure silence. The port's RenderingDevice analogues are the
            # unknown-texture-format rgba16f fallback and the unknown dimension
            # spec screen fallback; recognized forms (keywords, known formats)
            # record nothing, and each fallback dedupes per key.
            func _init() -> void:
                var Backend := load("res://addons/noisemaker/runtime/nm_backend.gd")
                var b = Backend.new()
                var diag = b._shader_diag
                var ok: bool = b._resolve_dim("weird-spec", 256) == 256
                ok = ok and b._resolve_dim("resolution", 256) == 256 \\
                    and b._resolve_dim("screen", 256) == 256 \\
                    and diag.records.size() == 1
                var rec: Dictionary = diag.records[0]
                ok = ok and rec["code"] == "ERR_DIMENSION_FALLBACK" \\
                    and rec["backend"] == "renderingdevice" \\
                    and rec["stage"] == "dimension" \\
                    and rec["fallback"] == "screen"
                ok = ok and b._resolve_dim("weird-spec", 256) == 256 \\
                    and diag.records.size() == 1
                var fmt: int = b._data_format("banana16f")
                ok = ok and fmt == RenderingDevice.DATA_FORMAT_R16G16B16A16_SFLOAT \\
                    and diag.records.size() == 2 \\
                    and diag.records[1]["code"] == "ERR_UNKNOWN_FORMAT_FALLBACK" \\
                    and diag.records[1]["stage"] == "texture-create" \\
                    and diag.records[1]["format"] == "banana16f" \\
                    and diag.records[1]["fallback"] == "rgba16f"
                ok = ok and b._data_format("banana16f") == fmt \\
                    and diag.records.size() == 2
                ok = ok and b._data_format("rgba8unorm") == RenderingDevice.DATA_FORMAT_R8G8B8A8_UNORM \\
                    and b._data_format("rgba32float") == RenderingDevice.DATA_FORMAT_R32G32B32A32_SFLOAT \\
                    and b._data_format("rgba16float") == RenderingDevice.DATA_FORMAT_R16G16B16A16_SFLOAT \\
                    and diag.records.size() == 2
                for i in range(70):
                    diag.add_record({"i": i})
                ok = ok and diag.records.size() == 64 and diag.records[0]["i"] == 6
                diag.clear_records()
                ok = ok and diag.records.is_empty()
                if ok:
                    print("FALLBACK_DIAGNOSTICS_TEST: PASS")
                    quit(0)
                else:
                    print("FALLBACK_DIAGNOSTICS_TEST: records=", diag.records)
                    quit(1)
        """
        result = self._run_godot_script(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("FALLBACK_DIAGNOSTICS_TEST: PASS", result.stdout, result.stdout + result.stderr)

    def test_shader_diagnostics_parse_and_normalize(self):
        script = """
            extends SceneTree

            func _init() -> void:
                var Diag := load("res://addons/noisemaker/runtime/shader_diagnostics.gd")
                var diag = Diag.new()
                var log := "ERROR: 0:12: 'foo' : undeclared identifier\\nWARNING: 0:30: implicit cast\\nplain driver prose"
                var messages: Array = diag.call("parse_glsl_info_log", log)
                var ok: bool = messages.size() == 3 \\
                    and messages[0]["severity"] == "error" and messages[0]["line"] == 12 \\
                    and messages[0]["message"] == "'foo' : undeclared identifier" \\
                    and messages[1]["severity"] == "warning" and messages[1]["line"] == 30 \\
                    and messages[2]["severity"] == "info" and messages[2]["message"] == "plain driver prose" \\
                    and diag.call("parse_glsl_info_log", "").is_empty()
                var parsed: Dictionary = diag.call("parse_diagnostic_text",
                    "Shader bind error: binding index 7 not present in the bind group layout")
                ok = ok and parsed["stage"] == "bind" and parsed["bindingIndex"] == 7 \\
                    and diag.call("parse_diagnostic_text", "").get("bindingIndex", -1) == -1
                var made: Dictionary = diag.call("make", {
                    "code": "ERR_SHADER_COMPILE",
                    "backend": "renderingdevice",
                    "stage": "compile",
                    "program": "noise_prog",
                    "detail": log,
                    "messages": messages,
                    "source": "#version 450\\nbad",
                })
                ok = ok and made["code"] == "ERR_SHADER_COMPILE" \
                    and made["backend"] == "renderingdevice" \
                    and made["stage"] == "compile" \
                    and made["detail"] == log \
                    and made["messages"].size() == 3 \
                    and made["program"] == "noise_prog" \
                    and made["source"].begins_with("#version 450") \
                    and diag.last_diagnostic["code"] == "ERR_SHADER_COMPILE"
                # Reference code-table parity (upstream e24c844f8dad):
                # every reference diagnostics.js code must exist in the port's
                # table, plus the port-side pipeline/draw-list codes.
                var codes: Dictionary = Diag.get_script_constant_map()["DIAGNOSTIC_CODES"]
                for ref_code in ["ERR_SHADER_COMPILE", "ERR_SHADER_LINK",
                        "ERR_SHADER_MISSING", "ERR_NO_WGSL_SOURCE",
                        "ERR_UNIFORM_BLOCK_TOO_LARGE", "ERR_UNKNOWN_FORMAT_FALLBACK",
                        "ERR_DIMENSION_FALLBACK", "ERR_MISSING_RENDER_TARGET",
                        "ERR_GL_ERROR", "ERR_DEVICE_VALIDATION"]:
                    ok = ok and codes.values().has(ref_code)
                ok = ok and codes.has("PIPELINE") and codes.has("DRAW_LIST")
                if ok:
                    print("SHADER_DIAGNOSTICS_TEST: PASS")
                    quit(0)
                else:
                    print("SHADER_DIAGNOSTICS_TEST: messages=", messages, " made=", made)
                    quit(1)
        """
        result = self._run_godot_script(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("SHADER_DIAGNOSTICS_TEST: PASS", result.stdout, result.stdout + result.stderr)


    def test_parser_locations_accept_tokens_without_source_coordinates(self):
        script = r'''
            extends SceneTree
            const Lexer = preload("res://addons/noisemaker/compiler/lang/lexer.gd")
            const Parser = preload("res://addons/noisemaker/compiler/lang/parser.gd")
            func _init():
                for coordinates in [{}, {"line": 7}, {"col": 4}, {"line": 7, "col": 4}]:
                    var tokens = []
                    for token in Lexer.lex("search synth\nlet x = foo(2)"):
                        var entry = {"type": token.type, "lexeme": token.lexeme}
                        entry.merge(coordinates)
                        tokens.append(entry)
                    var parser = Parser.new()
                    var ast = parser.parse_tokens(tokens)
                    if parser._err:
                        print("TOKEN_LOCATION_TEST: parse failed")
                        quit(1)
                        return
                    var call = ast.vars[0].expr
                    if call.get("loc") != coordinates or call.args[0].get("loc") != coordinates:
                        print("TOKEN_LOCATION_TEST: ", call)
                        quit(1)
                        return
                print("TOKEN_LOCATION_TEST: PASS")
                quit(0)
        '''
        result = self._run_godot_script(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("SCRIPT ERROR", result.stderr)
        self.assertIn("TOKEN_LOCATION_TEST: PASS", result.stdout)

    def test_pipeline_input_aliases_extend_lifetimes_and_release_once(self):
        script = r'''
            extends SceneTree
            const Resources = preload("res://addons/noisemaker/compiler/graph/resources.gd")
            func _init():
                var passes = [
                    {"nodeId": "node_0", "outputs": {"color": "node_0_out"}},
                    {"nodeId": "node_1", "inputs": {"a": "node_1_inputColor", "b": "node_1_inputTex"}, "outputs": {"color": "node_1_out"}},
                    {"nodeId": "node_2", "inputs": {"a": "node_1_out"}, "outputs": {"color": "node_2_out", "extra": "node_2_extra"}},
                    {"nodeId": "node_3", "inputs": null, "outputs": null}
                ]
                var lifetimes = Resources._analyze_liveness(passes)
                var slots = Resources.allocate_resources(passes)
                if lifetimes.get("node_0_out") != [0, 1] or lifetimes.has("node_1_inputColor") or lifetimes.has("node_1_inputTex"):
                    print("ALIAS_TEST: invalid lifetimes ", lifetimes)
                    quit(1)
                    return
                if slots.get("node_2_out") != slots.get("node_0_out") or slots.get("node_2_extra") == slots.get("node_2_out"):
                    print("ALIAS_TEST: invalid reuse ", slots)
                    quit(1)
                    return
                print("ALIAS_TEST: PASS")
                quit(0)
        '''
        result = self._run_godot_script(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ALIAS_TEST: PASS", result.stdout)

    def test_alias_resolution_preserves_written_and_external_textures(self):
        script = r'''
            extends SceneTree
            const Resources = preload("res://addons/noisemaker/compiler/graph/resources.gd")
            func _init():
                var passes = [
                    {"nodeId": "node_0", "outputs": {"color": "node_0_out"}},
                    {"nodeId": "node_1", "inputs": {"image": "node_1_overlayTex"}, "outputs": {"color": "node_1_out", "local": "node_1_inputColor"}},
                    {"nodeId": "node_1", "inputs": {"local": "node_1_inputColor", "external": "imageTex_step_0", "foreign": "node_9_inputTex"}, "outputs": {"color": "node_1_out"}},
                    {"nodeId": "node_1", "inputs": {"color": "node_1_inputTex"}, "outputs": {"color": "node_1_out"}}
                ]
                var lifetimes = Resources._analyze_liveness(passes)
                var expected = {"node_0_out": [0, 3], "node_1_out": [1, 3], "node_1_inputColor": [1, 2], "node_1_overlayTex": [1, 1], "imageTex_step_0": [2, 2], "node_9_inputTex": [2, 2]}
                if lifetimes != expected:
                    print("ALIAS_SCOPE_TEST: ", lifetimes)
                    quit(1)
                    return
                print("ALIAS_SCOPE_TEST: PASS")
                quit(0)
        '''
        result = self._run_godot_script(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("ALIAS_SCOPE_TEST: PASS", result.stdout)

    def test_pass_viewport_resolution_and_normalization(self):
        script = '''
            extends SceneTree
            const Backend = preload("res://addons/noisemaker/runtime/nm_backend.gd")
            const Registry = preload("res://addons/noisemaker/compiler/lang/effect_registry.gd")
            const Lexer = preload("res://addons/noisemaker/compiler/lang/lexer.gd")
            const Parser = preload("res://addons/noisemaker/compiler/lang/parser.gd")
            const Orchestrator = preload("res://addons/noisemaker/compiler/graph/orchestrator.gd")
            func _init():
                var backend = Backend.new()
                var out = {}
                out["numeric"] = backend.resolve_pass_viewport(
                        {"x": 1, "y": 2, "w": 3, "h": 4}, 64, 64, {})
                out["omitted"] = backend.resolve_pass_viewport(
                        {"width": 20, "height": 16}, 64, 64, {})
                out["nulls"] = backend.resolve_pass_viewport(
                        {"x": null, "y": null, "width": 20, "height": 16}, 64, 64, {})
                out["params"] = backend.resolve_pass_viewport(
                        {"width": {"param": "volumeSize", "default": 32},
                         "height": {"param": "volumeSize", "power": 2, "default": 1024}},
                        64, 64, {"volumeSize": 16})
                out["origins"] = backend.resolve_pass_viewport(
                        {"x": "50%", "y": -5}, 64, 64, {})
                var reg = Registry.new()
                reg.load_all()
                reg._register_effect({"namespace": "synth", "func": "vpprobe", "globals": {},
                        "passes": [{"program": "main", "inputs": {}, "outputs": {"color": "outputTex"},
                                "viewport": {"width": {"param": "vp", "default": 8},
                                             "height": {"param": "vp", "default": 8}}}]})
                var graph = Orchestrator.new(reg).build_graph(
                        "search synth\\nvpprobe().write(o0)\\nrender(o0)")
                var p0 = graph["passes"][0]
                out["orchestrator"] = {"kept": p0.has("viewport"),
                        "w": p0.get("viewport", {}).get("width", {}).get("default", null)}
                print("VP_TEST:", JSON.stringify(out))
                quit(0)
        '''
        result = self._run_godot_script(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        line = next(line for line in result.stdout.splitlines() if line.startswith("VP_TEST:"))
        out = json.loads(line.removeprefix("VP_TEST:"))
        self.assertEqual(out["numeric"], {"x": 1, "y": 2, "w": 3, "h": 4})
        self.assertEqual(out["omitted"], {"x": 0, "y": 0, "w": 20, "h": 16})
        self.assertEqual(out["nulls"], {"x": 0, "y": 0, "w": 20, "h": 16})
        self.assertEqual(out["params"], {"x": 0, "y": 0, "w": 16, "h": 256})
        self.assertEqual(out["origins"], {"x": 32, "y": 0, "w": 64, "h": 64})
        self.assertEqual(out["orchestrator"], {"kept": True, "w": 8})


if __name__ == "__main__":
    unittest.main()
