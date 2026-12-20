#!/usr/bin/env python3
"""GPU-free regression tests for MIDI/audio compiler descriptors."""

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
class CompilerAutomationTests(unittest.TestCase):
    def _dump(self, script_name, programs, extra_args=None):
        if extra_args is None:
            extra_args = []
        with tempfile.TemporaryDirectory(prefix="nm-godot-automation-") as tmp:
            paths = []
            for name, source in programs.items():
                path = Path(tmp) / name
                # Bytes, not write_text: spans are byte offsets into UTF-8 with
                # LF newlines, and Windows text mode would write cp1252 + CRLF.
                path.write_bytes(textwrap.dedent(source).encode("utf-8"))
                paths.append(path)
            result = subprocess.run(
                [
                    str(GODOT),
                    "--headless",
                    "--path",
                    str(REPO / "godot"),
                    "--script",
                    f"res://addons/noisemaker/compiler/{script_name}",
                    "--",
                    *extra_args,
                    *(str(path) for path in paths),
                ],
                capture_output=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            markers = {
                "_lex_dump.gd": "LEXDUMP:",
                "_parse_dump.gd": "PARSEDUMP:",
                "_graph_dump.gd": "GRAPHDUMP:",
                "_validate_dump.gd": "VALIDATEDUMP:",
                "_expand_dump.gd": "EXPANDDUMP:",
            }
            if script_name not in markers:
                raise ValueError(f"Unknown dump script: {script_name}")
            marker = markers[script_name]
            marker_line = next(
                (line for line in result.stdout.splitlines() if line.startswith(marker)),
                None,
            )
            self.assertIsNotNone(marker_line, result.stdout + result.stderr)
            payload = json.loads(marker_line[len(marker) :])
            return {Path(path).name: payload[str(path)] for path in paths}

    def test_element_ids_survive_validation_without_becoming_uniforms(self):
        source = '''search synth, filter, synth3d
noise(_id: "pond").invert(_id: "flip").write(o1, _id: "out")
read(surface: o1, _id: "again").write(o0)
noise3d().write3d(vol0, geo0, _id: "volume")
read3d(tex3d: vol0, geo: geo0, _id: "readVolume").write(o2)
render(o0)
'''
        validated = self._dump("_validate_dump.gd", {"ids.dsl": source})["ids.dsl"]
        self.assertTrue(validated["ok"], validated)
        self.assertEqual(validated["out"]["diagnostics"], [])
        steps = [step for plan in validated["out"]["plans"] for step in plan["chain"]]
        self.assertEqual(
            [(step["op"], step["args"]["_id"]) for step in steps if "_id" in step["args"]],
            [("synth.noise", "pond"), ("filter.invert", "flip"), ("_write", "out"),
             ("_read", "again"), ("_write3d", "volume"), ("_read3d", "readVolume")],
        )
        graph = self._dump("_graph_dump.gd", {"ids.dsl": source})["ids.dsl"]
        self.assertTrue(graph["ok"], graph)
        for render_pass in graph["out"]["passes"]:
            self.assertNotIn("_id", render_pass.get("uniforms", {}))

    def test_invalid_element_ids_are_refused_with_s001(self):
        # 2.x refuses an _id that is not a quoted identifier of letters, digits
        # and '_' starting with a letter (reference validator useKeyName, S001).
        programs = {
            f"id-{index}.dsl": f'search synth\nnoise(_id: {value}).write(o0)\nrender(o0)'
            for index, value in enumerate(['5', '"9a"', '"a-b"', '""', 'pond', '"_a"'])
        }
        results = self._dump("_validate_dump.gd", programs)
        self.assertEqual(len(results), len(programs))
        for name, result in results.items():
            diagnostics = result["out"]["diagnostics"]
            self.assertTrue(diagnostics, name)
            self.assertEqual({d["code"] for d in diagnostics}, {"S001"}, (name, diagnostics))
            self.assertEqual({d["severity"] for d in diagnostics}, {"error"}, (name, diagnostics))

    def test_read_chain_argument_reports_the_value_location(self):
        source = 'search synth, filter, mixer\nnoise().write(o1)\nnoise().blendMode(tex: read(o1).invert()).write(o0)\nrender(o0)'
        result = self._dump("_validate_dump.gd", {"read-chain.dsl": source})["read-chain.dsl"]
        self.assertTrue(result["ok"], result)
        diagnostics = result["out"]["diagnostics"]
        # blendMode's `tex` is a deprecated alias of `blendTex` (S007); the chain error names the
        # canonical parameter and points at the value.
        self.assertEqual([d["code"] for d in diagnostics], ["S007", "S001"], diagnostics)
        errors = [d for d in diagnostics if d["severity"] == "error"]
        self.assertEqual(len(errors), 1, errors)
        self.assertEqual(errors[0]["message"], "Chain for argument 'blendTex' in blendMode() may contain only effect calls")
        self.assertEqual(errors[0]["location"], {"line": 3, "column": 24})

    def test_selected_descriptors_survive_validation(self):
        source = r'''
            search synth
            noise(
                scaleX: midi(mode: 0, 2, 0.1, 0.9, 3, name: "Launchkey\\Main", id: "midi-1"),
                scaleY: audio(max: 0.9, audioBand.raw, 0.1, channel: 2, name: 'Interface "A"', id: "audio-1")
            ).write(o0)
            render(o0)
        '''
        output = self._dump("_validate_dump.gd", {"selected.dsl": source})["selected.dsl"]

        self.assertTrue(output["ok"])
        self.assertEqual(output["out"]["diagnostics"], [])
        args = output["out"]["plans"][0]["chain"][0]["args"]
        midi = args["scaleX"]
        audio = args["scaleY"]

        self.assertEqual(
            {key: midi[key] for key in ("type", "channel", "mode", "min", "max", "sensitivity", "name", "id")},
            {
                "type": "Midi",
                "channel": 2,
                "mode": 0,
                "min": 0.1,
                "max": 0.9,
                "sensitivity": 3,
                "name": r"Launchkey\Main",
                "id": "midi-1",
            },
        )
        self.assertEqual(
            {key: audio[key] for key in ("type", "band", "min", "max", "channel", "name", "id", "_invalid")},
            {
                "type": "Audio",
                "band": 4,
                "min": 0.1,
                "max": 0.9,
                "channel": 2,
                "name": 'Interface "A"',
                "id": "audio-1",
                "_invalid": False,
            },
        )

    def test_expression_modes_and_default_audio_channels(self):
        expressions = {
            **{f"mode-{mode}.dsl": f"midi(zone: selected, members: count, mode: midiMode.{mode}" +
               (", nrpn: parameter" if mode == "nrpn" else "") + ")"
               for mode in ("cc", "cc14", "nrpn", "pitchBend", "pressure", "polyPressure")},
            "default-audio.dsl": "audio(band: audioBand.raw, channel: 32)",
        }
        programs = {name: "search synth\nlet selected = midiZone.upper\nlet count = 7\nlet parameter = 1234\n"
                    f"noise(scaleX: {expression}).write(o0)\nrender(o0)"
                    for name, expression in expressions.items()}
        outputs = self._dump("_validate_dump.gd", programs)
        for mode, number in (("cc", 5), ("cc14", 6), ("nrpn", 7), ("pitchBend", 8), ("pressure", 9), ("polyPressure", 10)):
            output = outputs[f"mode-{mode}.dsl"]
            self.assertTrue(output["ok"], output)
            self.assertEqual([], output["out"]["diagnostics"])
            value = output["out"]["plans"][0]["chain"][0]["args"]["scaleX"]
            self.assertEqual(number, value["mode"])
            self.assertEqual(1, value["zone"])
            self.assertEqual(7, value["members"])
            self.assertNotIn("channel", value)
            if mode == "nrpn": self.assertEqual(1234, value["nrpn"])
            if mode in ("cc", "cc14"): self.assertEqual(1, value["cc"])
        output = outputs["default-audio.dsl"]
        self.assertTrue(output["ok"], output)
        self.assertEqual([], output["out"]["diagnostics"])
        value = output["out"]["plans"][0]["chain"][0]["args"]["scaleX"]
        self.assertEqual(32, value["channel"])
        self.assertNotIn("name", value)

    def test_invalid_expression_selectors_fail_closed(self):
        expressions = ["midi(channel: 0, mode: 5)", "midi(channel: true, mode: 8)",
                       "midi(channel: 2, mode: 6, cc: 32)", "midi(channel: 2, mode: 7)",
                       "midi(channel: 2, mode: 7, nrpn: 16383)", "midi(zone: 2)",
                       "midi(zone: 0, members: 16)", "audio(band: audioBand.raw, channel: 33)"]
        programs = {f"invalid-{index}.dsl": f"search synth\nnoise(scaleX: {expr}).write(o0)\nrender(o0)"
                    for index, expr in enumerate(expressions)}
        for name, output in self._dump("_validate_dump.gd", programs).items():
            self.assertTrue(output["ok"], name)
            self.assertTrue(output["out"]["diagnostics"], name)
            self.assertTrue(output["out"]["plans"][0]["chain"][0]["args"]["scaleX"]["_invalid"], name)

    def test_invalid_selector_forms_are_rejected(self):
        expressions = {
            "midi_id_without_name.dsl": 'midi(1, id: "midi-1")',
            "midi_unquoted_name.dsl": "midi(1, name: controller)",
            "audio_unpaired_selector.dsl": 'audio(audioBand.raw, name: "Input")',
            "midi_duplicate_selector.dsl": "midi(channel: 2, zone: 0)",
            "midi_unpaired_members.dsl": "midi(channel: 2, members: 5)",
            "audio_selector_positional.dsl": "audio(audioBand.raw, 0, 1, 2)",
            "unknown_selector.dsl": 'midi(1, port: "Launchkey")',
        }
        programs = {
            name: f"search synth\nnoise(scaleX: {expression}).write(o0)\nrender(o0)\n"
            for name, expression in expressions.items()
        }
        outputs = self._dump("_parse_dump.gd", programs)

        self.assertEqual(set(outputs), set(expressions))
        self.assertTrue(all(not output["ok"] for output in outputs.values()))

    def test_invalid_audio_diagnostics_match_javascript_value_formatting(self):
        cases = {
            "band_member.dsl": (
                "audio(band: audioBand.bogus)",
                "audio() band must resolve to an integer from 0 to 4 (got undefined): 'audioBand.bogus'",
                "audioBand.bogus",
                "band",
            ),
            "band_boolean.dsl": (
                "audio(band: true)",
                "audio() band must resolve to an integer from 0 to 4 (got undefined): 'true'",
                "true",
                "band",
            ),
            "band_negative.dsl": (
                "audio(band: -1)",
                "audio() band must resolve to an integer from 0 to 4 (got -1)",
                "-1",
                "band",
            ),
            "band_integer.dsl": (
                "audio(band: 5)",
                "audio() band must resolve to an integer from 0 to 4 (got 5)",
                "5",
                "band",
            ),
            "band_fraction.dsl": (
                "audio(band: 1.5)",
                "audio() band must resolve to an integer from 0 to 4 (got 1.5)",
                "1.5",
                "band",
            ),
            "channel_zero.dsl": (
                'audio(band: audioBand.raw, channel: 0, name: "Interface")',
                "audio() channel must be a positive integer from 1 to 32 (got 0): '[Number]'",
                "[Number]",
                "channel",
            ),
            "channel_negative.dsl": (
                'audio(band: audioBand.raw, channel: -1, name: "Interface")',
                "audio() channel must be a positive integer from 1 to 32 (got -1)",
                "-1",
                "channel",
            ),
            "channel_fraction.dsl": (
                'audio(band: audioBand.raw, channel: 1.5, name: "Interface")',
                "audio() channel must be a positive integer from 1 to 32 (got 1.5)",
                "1.5",
                "channel",
            ),
        }
        programs = {
            name: f"search synth\nnoise(scaleX: {case[0]}).write(o0)\nrender(o0)\n"
            for name, case in cases.items()
        }
        outputs = self._dump("_validate_dump.gd", programs)

        for name, (_, message, identifier, invalid_field) in cases.items():
            output = outputs[name]
            self.assertTrue(output["ok"], name)
            self.assertEqual(len(output["out"]["diagnostics"]), 1, name)
            diagnostic = output["out"]["diagnostics"][0]
            self.assertEqual(diagnostic["message"], message, name)
            self.assertEqual(diagnostic["identifier"], identifier, name)
            config = output["out"]["plans"][0]["chain"][0]["args"]["scaleX"]
            self.assertTrue(config["_invalid"], name)
            self.assertNotIn(invalid_field, config, name)

    def test_nested_automation_sources_survive_validation(self):
        source = """
            search synth
            let rate = audio(band: audioBand.raw, min: 0.25, max: 0.75)
            let carrier = osc(type: oscKind.saw, min: rate, speed: rate)
            noise(scaleX: carrier).write(o0)
            render(o0)
        """
        output = self._dump("_validate_dump.gd", {"nested.dsl": source})["nested.dsl"]

        self.assertTrue(output["ok"])
        self.assertEqual(output["out"]["diagnostics"], [])
        carrier = output["out"]["plans"][0]["chain"][0]["args"]["scaleX"]
        self.assertEqual(carrier["type"], "Oscillator")
        self.assertEqual(carrier["oscType"], 2)
        for field in ("min", "speed"):
            self.assertEqual(carrier[field]["type"], "Audio")
            self.assertEqual(carrier[field]["_varRef"], "rate")

    def test_noise2d_oscillator_kind_validates_without_fallback(self):
        programs = {
            "member.dsl": "search synth\nnoise(scaleX: osc(type: oscKind.noise2d, seed: 42)).write(o0)\nrender(o0)\n",
            "literal.dsl": "search synth\nnoise(scaleX: osc(type: 6)).write(o0)\nrender(o0)\n",
        }
        for name, output in self._dump("_validate_dump.gd", programs).items():
            with self.subTest(name=name):
                self.assertTrue(output["ok"])
                self.assertEqual(output["out"]["diagnostics"], [])
                self.assertEqual(output["out"]["plans"][0]["chain"][0]["args"]["scaleX"]["oscType"], 6)

    def test_automation_cycles_and_excess_depth_are_reported(self):
        programs = {
            "cycle.dsl": """
                search synth
                let first = osc(type: oscKind.sine, speed: second)
                let second = osc(type: oscKind.tri, speed: first)
                noise(scaleX: first).write(o0)
                render(o0)
            """,
            "depth.dsl": """
                search synth
                let rate9 = osc(type: oscKind.sine)
                let rate8 = osc(type: oscKind.sine, speed: rate9)
                let rate7 = osc(type: oscKind.sine, speed: rate8)
                let rate6 = osc(type: oscKind.sine, speed: rate7)
                let rate5 = osc(type: oscKind.sine, speed: rate6)
                let rate4 = osc(type: oscKind.sine, speed: rate5)
                let rate3 = osc(type: oscKind.sine, speed: rate4)
                let rate2 = osc(type: oscKind.sine, speed: rate3)
                let rate1 = osc(type: oscKind.sine, speed: rate2)
                let carrier = osc(type: oscKind.saw, speed: rate1)
                noise(scaleX: carrier).write(o0)
                render(o0)
            """,
        }
        outputs = self._dump("_validate_dump.gd", programs)

        cycle_messages = [item["message"] for item in outputs["cycle.dsl"]["out"]["diagnostics"]]
        depth_messages = [item["message"] for item in outputs["depth.dsl"]["out"]["diagnostics"]]
        self.assertTrue(any("cycle" in message.lower() for message in cycle_messages), cycle_messages)
        self.assertTrue(any("maximum depth of 8" in message for message in depth_messages), depth_messages)

    def test_chained_variable_compiles_to_terminal_write_blit(self):
        programs = {
            "chained.dsl": """
                search synth, filter
                let gen = noise(scaleX: 50)
                let eff = rotate(1, 0.1)
                gen().eff().write(o0)
                render(o0)
            """
        }
        output = self._dump("_graph_dump.gd", programs)["chained.dsl"]
        self.assertTrue(output["ok"])
        graph = output["out"]
        self.assertEqual(graph.get("renderSurface"), "o0")
        self.assertEqual(len(graph.get("passes", [])), 3)
        pass_ids = [p["id"] for p in graph["passes"]]
        self.assertEqual(pass_ids, ["node_0_pass_0", "node_1_pass_0", "node_2_write_blit"])
        write_pass = graph["passes"][2]
        self.assertEqual(write_pass.get("program"), "blit")
        self.assertEqual(write_pass.get("outputs", {}).get("color"), "global_o0")
        self.assertEqual(write_pass.get("inputs", {}).get("src"), "node_1_out")

    def test_legacy_midi_note_mode_channels_must_be_static_integers(self):
        modes = [
            ("noteChange", "midiMode.noteChange"),
            ("gateNote", "midiMode.gateNote"),
            ("gateVelocity", "midiMode.gateVelocity"),
            ("triggerNote", "midiMode.triggerNote"),
            ("velocity", "midiMode.velocity"),
        ]
        programs = {}
        for name, mode_expr in modes:
            programs[f"{name}_valid_1.dsl"] = f"""
                search synth
                let m = midi(mode: {mode_expr}, channel: 1)
                noise(scaleX: m).write(o0)
                render(o0)
            """
            programs[f"{name}_valid_16.dsl"] = f"""
                search synth
                let m = midi(mode: {mode_expr}, channel: 16)
                noise(scaleX: m).write(o0)
                render(o0)
            """
            programs[f"{name}_invalid_0.dsl"] = f"""
                search synth
                let m = midi(mode: {mode_expr}, channel: 0)
                noise(scaleX: m).write(o0)
                render(o0)
            """
            programs[f"{name}_invalid_17.dsl"] = f"""
                search synth
                let m = midi(mode: {mode_expr}, channel: 17)
                noise(scaleX: m).write(o0)
                render(o0)
            """
            programs[f"{name}_invalid_float.dsl"] = f"""
                search synth
                let m = midi(mode: {mode_expr}, channel: 1.5)
                noise(scaleX: m).write(o0)
                render(o0)
            """
            programs[f"{name}_invalid_bool.dsl"] = f"""
                search synth
                let m = midi(mode: {mode_expr}, channel: true)
                noise(scaleX: m).write(o0)
                render(o0)
            """
            programs[f"{name}_invalid_string.dsl"] = f"""
                search synth
                let m = midi(mode: {mode_expr}, channel: "1")
                noise(scaleX: m).write(o0)
                render(o0)
            """
            programs[f"{name}_invalid_osc.dsl"] = f"""
                search synth
                let m = midi(mode: {mode_expr}, channel: osc())
                noise(scaleX: m).write(o0)
                render(o0)
            """
        outputs = self._dump("_validate_dump.gd", programs)
        for name, _ in modes:
            self.assertTrue(outputs[f"{name}_valid_1.dsl"]["ok"])
            self.assertEqual(outputs[f"{name}_valid_1.dsl"]["out"]["diagnostics"], [])
            self.assertTrue(outputs[f"{name}_valid_16.dsl"]["ok"])
            self.assertEqual(outputs[f"{name}_valid_16.dsl"]["out"]["diagnostics"], [])

            for bad_case in ("0", "17", "float", "bool", "string", "osc"):
                file_key = f"{name}_invalid_{bad_case}.dsl"
                diags = outputs[file_key]["out"]["diagnostics"]
                self.assertTrue(len(diags) > 0, f"Expected diagnostics for {file_key}")
                self.assertTrue(
                    any("channel" in d["message"].lower() for d in diags),
                    f"Expected channel error in {diags}",
                )
                desc = outputs[file_key]["out"]["plans"][0]["chain"][0]["args"]["scaleX"]
                self.assertTrue(desc.get("_invalid", False), f"Expected _invalid: true for {file_key}")

    def test_output_surface_range_enforcement(self):
        invalid_programs = {
            "render_o8.dsl": "search synth\nnoise().write(o0)\nrender(o8)",
            "read_o99.dsl": "search synth\nread(o99).write(o0)\nrender(o0)",
            "write_o10.dsl": "search synth\nnoise().write(o10)\nrender(o0)",
        }
        invalid_outputs = self._dump("_lex_dump.gd", invalid_programs)
        for key in invalid_programs:
            tokens = invalid_outputs[key]
            self.assertFalse(
                any(t["type"] == "EOF" for t in tokens),
                f"Expected lexer error (no EOF token) for {key}",
            )

        valid_programs = {
            "boundary.dsl": "search synth\nread(o0).write(o7)\nrender(o7)",
            "member_and_refs.dsl": """
                search synth
                let low = foo.o0
                let high = foo.o7
                let extended = foo.o8
                let many = foo.o99
                let source = s99
                let vol = vol99
                let geo = geo99
                let xyz = xyz99
                let vel = vel99
                let rgba = rgba99
                let mesh = mesh99
            """,
        }
        valid_outputs = self._dump("_lex_dump.gd", valid_programs)
        boundary_tokens = valid_outputs["boundary.dsl"]
        self.assertTrue(any(t["type"] == "EOF" for t in boundary_tokens))
        output_refs = [t["lexeme"] for t in boundary_tokens if t["type"] == "OUTPUT_REF"]
        self.assertEqual(output_refs, ["o0", "o7", "o7"])

        member_tokens = valid_outputs["member_and_refs.dsl"]
        self.assertTrue(any(t["type"] == "EOF" for t in member_tokens))
        member_output_refs = [t["lexeme"] for t in member_tokens if t["type"] == "OUTPUT_REF"]
        self.assertEqual(member_output_refs, ["o0", "o7", "o8", "o99"])
        self.assertTrue(any(t["type"] == "SOURCE_REF" and t["lexeme"] == "s99" for t in member_tokens))
        self.assertTrue(any(t["type"] == "VOL_REF" and t["lexeme"] == "vol99" for t in member_tokens))
        self.assertTrue(any(t["type"] == "GEO_REF" and t["lexeme"] == "geo99" for t in member_tokens))
        self.assertTrue(any(t["type"] == "XYZ_REF" and t["lexeme"] == "xyz99" for t in member_tokens))
        self.assertTrue(any(t["type"] == "VEL_REF" and t["lexeme"] == "vel99" for t in member_tokens))
        self.assertTrue(any(t["type"] == "RGBA_REF" and t["lexeme"] == "rgba99" for t in member_tokens))
        self.assertTrue(any(t["type"] == "MESH_REF" and t["lexeme"] == "mesh99" for t in member_tokens))

    def test_diagnostic_locations_preserve_source_columns(self):
        source = """
            search synth
              read(123).write(o0)
              render(o0)
        """
        output = self._dump("_validate_dump.gd", {"diag.dsl": source})["diag.dsl"]
        self.assertTrue(output["ok"])
        diagnostics = output["out"]["diagnostics"]
        self.assertGreaterEqual(len(diagnostics), 2)
        read_diag = next(
            (d for d in diagnostics if "read() requires a valid surface reference" in d["message"]),
            None,
        )
        self.assertIsNotNone(read_diag)
        self.assertEqual(read_diag.get("location"), {"line": 3, "column": 3})

        write_diag = next(
            (d for d in diagnostics if "write() requires an input" in d["message"]),
            None,
        )
        self.assertIsNotNone(write_diag)
        self.assertEqual(write_diag.get("location"), {"line": 3, "column": 13})

        source_indented = """
            search synth


                    read(123).write(o0)
            render(o0)
        """
        output_indented = self._dump("_validate_dump.gd", {"indented.dsl": source_indented})["indented.dsl"]
        self.assertTrue(output_indented["ok"])
        indented_read_diag = next(
            (d for d in output_indented["out"]["diagnostics"] if "read() requires a valid surface reference" in d["message"]),
            None,
        )
        self.assertIsNotNone(indented_read_diag)
        self.assertEqual(indented_read_diag.get("location"), {"line": 5, "column": 9})

    def test_structured_lexer_diagnostics(self):
        cases = [
            {
                "name": "unexpected character after CRLF, tab, and UTF-16 text",
                "source": "// 😀\r\n\t@",
                "code": "L001",
                "stage": "lexer",
                "severity": "error",
                "message": "Unexpected character '@' at line 2 col 2",
                "location": {"line": 2, "column": 2},
                "span": {"start": 8, "end": 9},
            },
            {
                "name": "unterminated double-quoted string at EOF",
                "source": '"abc',
                "code": "L002",
                "stage": "lexer",
                "severity": "error",
                "message": "Unterminated string literal at line 1 col 1",
                "location": {"line": 1, "column": 1},
                "span": {"start": 0, "end": 4},
            },
            {
                "name": "unterminated single-quoted string at LF",
                "source": " 'abc\nnext",
                "code": "L002",
                "stage": "lexer",
                "severity": "error",
                "message": "Unterminated string literal at line 1 col 2",
                "location": {"line": 1, "column": 2},
                "span": {"start": 1, "end": 5},
            },
            {
                "name": "unterminated triple-quoted string across lines",
                "source": '\n  """a\nb',
                "code": "L002",
                "stage": "lexer",
                "severity": "error",
                "message": "Unterminated triple-quoted string at line 2 col 3",
                "location": {"line": 2, "column": 3},
                "span": {"start": 3, "end": 9},
            },
            {
                "name": "unterminated block comment across lines",
                "source": "\n /* a\nb",
                "code": "L003",
                "stage": "lexer",
                "severity": "error",
                "message": "Unterminated comment at line 2 col 2",
                "location": {"line": 2, "column": 2},
                "span": {"start": 2, "end": 8},
            },
            {
                "name": "out-of-range output reference",
                "source": "search synth\nrender(o99)",
                "code": "L004",
                "stage": "lexer",
                "severity": "error",
                "message": "Output surface reference 'o99' is out of range; expected o0-o7 at line 2 col 8",
                "location": {"line": 2, "column": 8},
                "span": {"start": 20, "end": 23},
            },
            {
                "name": "UTF-16 columns after a string",
                "source": '"😀" @',
                "code": "L001",
                "stage": "lexer",
                "severity": "error",
                "message": "Unexpected character '@' at line 1 col 6",
                "location": {"line": 1, "column": 6},
                "span": {"start": 5, "end": 6},
            },
            {
                "name": "source coordinates after a multiline function token",
                "source": "() => (1\n + 2), @",
                "code": "L001",
                "stage": "lexer",
                "severity": "error",
                "message": "Unexpected character '@' at line 1 col 17",
                "location": {"line": 2, "column": 8},
                "span": {"start": 16, "end": 17},
            },
            {
                "name": "source coordinates after an escaped LF in a string",
                "source": '"a\\\nb" @',
                "code": "L001",
                "stage": "lexer",
                "severity": "error",
                "message": "Unexpected character '@' at line 1 col 8",
                "location": {"line": 2, "column": 4},
                "span": {"start": 7, "end": 8},
            },
        ]
        programs = {f"case_{idx}.dsl": case["source"] for idx, case in enumerate(cases)}
        dumped = self._dump("_validate_dump.gd", programs)
        for idx, case in enumerate(cases):
            key = f"case_{idx}.dsl"
            res = dumped[key]
            self.assertFalse(res["ok"], f"Expected {case['name']} to fail validation")
            self.assertEqual(res["error"], case["message"])
            diag = res["diagnostic"]
            self.assertEqual(diag["code"], case["code"])
            self.assertEqual(diag["stage"], case["stage"])
            self.assertEqual(diag["severity"], case["severity"])
            self.assertEqual(diag["message"], case["message"])
            self.assertEqual(diag["location"], case["location"])
            self.assertEqual(diag["span"], case["span"])

    def test_structured_lexer_failures_leave_successful_tokens_unchanged(self):
        source = '/*x*/\nfoo.o99 "😀"'
        dumped = self._dump("_lex_dump.gd", {"tokens.dsl": source})["tokens.dsl"]
        expected = [
            {"type": "COMMENT", "lexeme": "/*x*/", "line": 1, "col": 1},
            {"type": "IDENT", "lexeme": "foo", "line": 2, "col": 1},
            {"type": "DOT", "lexeme": ".", "line": 2, "col": 4},
            {"type": "OUTPUT_REF", "lexeme": "o99", "line": 2, "col": 5},
            {"type": "STRING", "lexeme": "😀", "line": 2, "col": 9},
            {"type": "EOF", "lexeme": "", "line": 2, "col": 13},
        ]
        self.assertEqual(dumped, expected)

    def test_structured_parser_expectation_diagnostics(self):
        cases = [
            {
                "name": "opening parenthesis",
                "source": "search synth\nrender o0",
                "code": "P001",
                "stage": "parser",
                "severity": "error",
                "message": "Expect '(' at line 2 col 8",
                "location": {"line": 2, "column": 8},
                "span": None,
            },
            {
                "name": "closing parenthesis at EOF",
                "source": "search synth\nrender(o0",
                "code": "P002",
                "stage": "parser",
                "severity": "error",
                "message": "Expect ')' at line 2 col 10",
                "location": {"line": 2, "column": 10},
                "span": None,
            },
            {
                "name": "identifier",
                "source": "search synth\nlet = 1",
                "code": "P001",
                "stage": "parser",
                "severity": "error",
                "message": "Expected identifier at line 2 col 5",
                "location": {"line": 2, "column": 5},
                "span": None,
            },
            {
                "name": "assignment sign",
                "source": "search synth\nlet x 1",
                "code": "P001",
                "stage": "parser",
                "severity": "error",
                "message": "Expect '=' at line 2 col 7",
                "location": {"line": 2, "column": 7},
                "span": None,
            },
            {
                "name": "block opening",
                "source": "search synth\nif(true) return 1",
                "code": "P001",
                "stage": "parser",
                "severity": "error",
                "message": "Expect '{' at line 2 col 10",
                "location": {"line": 2, "column": 10},
                "span": None,
            },
            {
                "name": "end of input",
                "source": "search synth\nrender(o0) xyz",
                "code": "P001",
                "stage": "parser",
                "severity": "error",
                "message": "Expected end of input at line 2 col 12",
                "location": {"line": 2, "column": 12},
                "span": None,
            },
            {
                "name": "call closing parenthesis",
                "source": "search synth\nfoo(1",
                "code": "P002",
                "stage": "parser",
                "severity": "error",
                "message": "Expect ')' at line 2 col 6",
                "location": {"line": 2, "column": 6},
                "span": None,
            },
            {
                "name": "write3d separator",
                "source": "search synth\nfoo().write3d(tex3d0 geo0)",
                "code": "P001",
                "stage": "parser",
                "severity": "error",
                "message": "Expect ',' between tex3d and geo in write3d() at line 2 col 22",
                "location": {"line": 2, "column": 22},
                "span": None,
            },
            {
                "name": "CRLF and tab",
                "source": "// 😀\r\nsearch synth\r\n\trender(o0",
                "code": "P002",
                "stage": "parser",
                "severity": "error",
                "message": "Expect ')' at line 3 col 11",
                "location": {"line": 3, "column": 11},
                "span": None,
            },
            {
                "name": "UTF-16 column",
                "source": 'search synth\nlet x = "😀"; render o0',
                "code": "P001",
                "stage": "parser",
                "severity": "error",
                "message": "Expect '(' at line 2 col 22",
                "location": {"line": 2, "column": 22},
                "span": None,
            },
        ]
        programs = {f"case_{idx}.dsl": case["source"] for idx, case in enumerate(cases)}
        for dump_script in ("_parse_dump.gd", "_validate_dump.gd"):
            dumped = self._dump(dump_script, programs)
            for idx, case in enumerate(cases):
                key = f"case_{idx}.dsl"
                res = dumped[key]
                self.assertFalse(res["ok"], f"Expected {case['name']} to fail in {dump_script}")
                self.assertEqual(res["error"], case["message"])
                diag = res["diagnostic"]
                self.assertEqual(diag["code"], case["code"])
                self.assertEqual(diag["stage"], case["stage"])
                self.assertEqual(diag["severity"], case["severity"])
                self.assertEqual(diag["message"], case["message"])
                self.assertEqual(diag["location"], case["location"])
                self.assertIsNotNone(diag["span"])
                self.assertIn("start", diag["span"])
                self.assertIn("end", diag["span"])

    def test_structured_parser_automation_diagnostics(self):
        cases = [
            ("osc(type: oscKind.sine, bogus: 1)", "osc() unknown parameter 'bogus'", ". Valid: type, min, max, speed, offset, seed"),
            ("midi(1, 2, 3, 4, 5, 6)", "midi() name, id, cc, nrpn, zone and members are keyword-only", ""),
            ("midi(bogus: 1)", "midi() unknown parameter 'bogus'", ". Valid: channel, mode, min, max, sensitivity, name, id, cc, nrpn, zone, members"),
            ("midi(1, 2, 3, 4, 5, channel: 1)", "midi() has an excess positional argument", ""),
            ("midi()", "midi() requires 'channel' or 'zone' argument", ""),
            ("midi(1, zone: 1)", "midi() 'channel' and 'zone' are mutually exclusive", ""),
            ("midi(1, members: 2)", "midi() 'members' requires 'zone'", ""),
            ("midi(1, id: \"port\")", "midi() 'id' requires readable 'name'", ""),
            ("midi(1, name: 1)", "midi() 'name' requires a quoted string", ""),
            ("midi(1, name: \"\")", "midi() 'name' must not be empty", ""),
            ("midi(1, name: \"port\", id: 1)", "midi() 'id' requires a quoted string", ""),
            ("midi(1, name: \"port\", id: \"\")", "midi() 'id' must not be empty", ""),
            ("audio(1, 2, 3, 4)", "audio() channel, name and id are keyword-only", ""),
            ("audio(bogus: 1)", "audio() unknown parameter 'bogus'", ". Valid: band, min, max, channel, name, id"),
            ("audio(1, 2, 3, band: 1)", "audio() has an excess positional argument", ""),
            ("audio()", "audio() requires 'band' argument", ""),
            ("audio(1, id: \"device\")", "audio() 'id' requires readable 'name'", ""),
            ("audio(1, name: \"device\")", "audio() selected device requires both 'name' and 'channel'", ""),
            ("audio(1, channel: 1, name: 1)", "audio() 'name' requires a quoted string", ""),
            ("audio(1, channel: 1, name: \"\")", "audio() 'name' must not be empty", ""),
            ("audio(1, channel: 1, name: \"device\", id: 1)", "audio() 'id' requires a quoted string", ""),
            ("audio(1, channel: 1, name: \"device\", id: \"\")", "audio() 'id' must not be empty", ""),
        ]
        programs = {}
        expected_meta = []
        for idx, (inv, prefix, suffix) in enumerate(cases):
            key = f"auto_{idx}.dsl"
            programs[key] = f"search synth\nlet x = {inv}"
            msg = f"{prefix} at line 2 col 9{suffix}"
            expected_meta.append((msg, {"line": 2, "column": 9}))

        key_crlf = "auto_crlf.dsl"
        programs[key_crlf] = 'search synth\r\n\tlet x = "😀"; let y = midi()'
        expected_meta.append(("midi() requires 'channel' or 'zone' argument at line 2 col 24", {"line": 2, "column": 24}))

        for dump_script in ("_parse_dump.gd", "_validate_dump.gd"):
            dumped = self._dump(dump_script, programs)
            for idx in range(len(cases)):
                key = f"auto_{idx}.dsl"
                exp_msg, exp_loc = expected_meta[idx]
                res = dumped[key]
                self.assertFalse(res["ok"], f"Expected {cases[idx][0]} to fail in {dump_script}")
                self.assertEqual(res["error"], exp_msg)
                diag = res["diagnostic"]
                self.assertEqual(diag["code"], "P003")
                self.assertEqual(diag["stage"], "parser")
                self.assertEqual(diag["severity"], "error")
                self.assertEqual(diag["message"], exp_msg)
                self.assertEqual(diag["location"], exp_loc)
                self.assertIsNotNone(diag["span"])
                self.assertIn("start", diag["span"])
                self.assertIn("end", diag["span"])
            res_crlf = dumped[key_crlf]
            self.assertFalse(res_crlf["ok"])
            exp_msg_crlf, exp_loc_crlf = expected_meta[-1]
            self.assertEqual(res_crlf["error"], exp_msg_crlf)
            self.assertEqual(res_crlf["diagnostic"]["code"], "P003")
            self.assertEqual(res_crlf["diagnostic"]["location"], exp_loc_crlf)
            self.assertIsNotNone(res_crlf["diagnostic"]["span"])
            self.assertIn("start", res_crlf["diagnostic"]["span"])
            self.assertIn("end", res_crlf["diagnostic"]["span"])

    def test_structured_parser_search_diagnostics(self):
        missing_msg = "Missing required 'search' directive. Every program must start with 'search <namespace>, ...' to specify namespace search order."
        cases = [
            ("empty program", "", missing_msg, 1, 1),
            ("missing directive after statements", "let x = 1", missing_msg, 1, 10),
            ("duplicate directive", "search synth search filter", "Only one search directive is allowed per program at line 1 col 14", 1, 14),
            ("invalid namespace", "search bogus", "Invalid namespace 'bogus' at line 1 col 8. Valid namespaces: io, classicNoisedeck, synth, mixer, filter, render, points, synth3d, filter3d, user", 1, 8),
            ("missing first namespace", "search", "Expected namespace identifier after search at line 1 col 7", 1, 7),
            ("missing additional namespace", "search synth,", "Expected namespace identifier after comma at line 1 col 14", 1, 14),
            ("misplaced directive", "let x = 1; search synth", "'search' directive must appear before other statements at line 1 col 12", 1, 12),
            ("nested directive", "search synth\nif(true) { search filter }", "'search' directive is only allowed at the start of the program at line 2 col 12", 2, 12),
            ("CRLF and tab", "// 😀\r\n\tsearch 1", "Expected namespace identifier after search at line 2 col 9", 2, 9),
            ("UTF-16 column", 'search synth\nlet x = "😀"; search filter', "'search' directive must appear before other statements at line 2 col 15", 2, 15),
        ]
        programs = {f"search_{idx}.dsl": src for idx, (_, src, _, _, _) in enumerate(cases)}
        for dump_script in ("_parse_dump.gd", "_validate_dump.gd"):
            dumped = self._dump(dump_script, programs)
            for idx, (name, _, msg, line, col) in enumerate(cases):
                key = f"search_{idx}.dsl"
                res = dumped[key]
                self.assertFalse(res["ok"], f"Expected {name} to fail in {dump_script}")
                self.assertEqual(res["error"], msg)
                diag = res["diagnostic"]
                self.assertEqual(diag["code"], "P004")
                self.assertEqual(diag["stage"], "parser")
                self.assertEqual(diag["severity"], "error")
                self.assertEqual(diag["message"], msg)
                self.assertEqual(diag["location"], {"line": line, "column": col})
                self.assertIsNotNone(diag["span"])
                self.assertIn("start", diag["span"])
                self.assertIn("end", diag["span"])

    def test_structured_parser_output_diagnostics(self):
        cases = [
            ("invalid render target", "search synth\nrender(1)", "Expected output reference in render()", 2, 8),
            ("render target at EOF", "search synth\nrender(", "Expected output reference in render()", 2, 8),
            ("write in expression", "search synth\nlet x = noise().write(o0)", "'.write()' is only allowed in statement context at line 2 col 17", 2, 17),
            ("write3d in expression", "search synth\nlet x = noise().write3d(vol0, geo0)", "'.write()' is only allowed in statement context at line 2 col 17", 2, 17),
            ("missing write surface", "search synth\nnoise().write()", "write() requires an explicit surface reference (e.g., o0, o1, xyz0, vel0, rgba0, mesh0, none) at line 2 col 15", 2, 15),
            ("write surface at EOF", "search synth\nnoise().write(", "write() requires an explicit surface reference (e.g., o0, o1, xyz0, vel0, rgba0, mesh0, none) at line 2 col 15", 2, 15),
            ("invalid write surface", "search synth\nnoise().write(1)", "write() requires an explicit surface reference (e.g., o0, o1, xyz0, vel0, rgba0, mesh0, none) at line 2 col 15", 2, 15),
            ("invalid write3d texture", "search synth\nnoise().write3d(1, geo0)", "Expected tex3d reference in write3d() at line 2 col 17", 2, 17),
            ("write3d texture at EOF", "search synth\nnoise().write3d(", "Expected tex3d reference in write3d() at line 2 col 17", 2, 17),
            ("invalid write3d geometry", "search synth\nnoise().write3d(vol0, 1)", "Expected geo reference in write3d() at line 2 col 23", 2, 23),
            ("write3d geometry at EOF", "search synth\nnoise().write3d(vol0,", "Expected geo reference in write3d() at line 2 col 22", 2, 22),
            ("CRLF and tab render target", "// 😀\r\nsearch synth\r\n\trender(\"😀\")", "Expected output reference in render()", 3, 9),
            ("UTF-16 render target column", 'search synth\nlet x = "😀"; render(none)', "Expected output reference in render()", 2, 22),
        ]
        programs = {f"output_{idx}.dsl": src for idx, (_, src, _, _, _) in enumerate(cases)}
        for dump_script in ("_parse_dump.gd", "_validate_dump.gd"):
            dumped = self._dump(dump_script, programs)
            for idx, (name, _, msg, line, col) in enumerate(cases):
                key = f"output_{idx}.dsl"
                res = dumped[key]
                self.assertFalse(res["ok"], f"Expected {name} to fail in {dump_script}")
                self.assertEqual(res["error"], msg)
                diag = res["diagnostic"]
                self.assertEqual(diag["code"], "P005")
                self.assertEqual(diag["stage"], "parser")
                self.assertEqual(diag["severity"], "error")
                self.assertEqual(diag["message"], msg)
                self.assertEqual(diag["location"], {"line": line, "column": col})
                self.assertIsNotNone(diag["span"])
                self.assertIn("start", diag["span"])
                self.assertIn("end", diag["span"])

    def test_output_expectation_precedence(self):
        cases = [
            ("search synth\nrender o0", "P001", "Expect '(' at line 2 col 8"),
            ("search synth\nrender(o0", "P002", "Expect ')' at line 2 col 10"),
            ("search synth\nnoise().write(o0", "P002", "Expect ')' at line 2 col 17"),
            ("search synth\nnoise().write3d(vol0 geo0)", "P001", "Expect ',' between tex3d and geo in write3d() at line 2 col 22"),
        ]
        programs = {f"prec_{idx}.dsl": src for idx, (src, _, _) in enumerate(cases)}
        for dump_script in ("_parse_dump.gd", "_validate_dump.gd"):
            dumped = self._dump(dump_script, programs)
            for idx, (_, code, msg) in enumerate(cases):
                res = dumped[f"prec_{idx}.dsl"]
                self.assertFalse(res["ok"])
                self.assertEqual(res["error"], msg)
                self.assertEqual(res["diagnostic"]["code"], code)

    def test_subchain_diagnostics_p006(self):
        cases = [
            ("non-string subchain name kwarg", "search synth\nnoise().subchain(name: 123) { .noise() }.write(o0)", "Expected string value for subchain name at line 2 col 24", 2, 24),
            ("non-string subchain id kwarg", "search synth\nnoise().subchain(id: 456) { .noise() }.write(o0)", "Expected string value for subchain id at line 2 col 22", 2, 22),
            ("subchain arg value at EOF", "search synth\nnoise().subchain(name: ", "Expected string value for subchain name at line 2 col 24", 2, 24),
            ("missing dot before subchain element", 'search synth\nnoise().subchain("test") { noise() }.write(o0)', "Expected '.' before chain element in subchain body at line 2 col 28", 2, 28),
            ("empty subchain body", 'search synth\nnoise().subchain("test") {}.write(o0)', "Subchain body cannot be empty at line 2 col 9", 2, 9),
            ("comment-only subchain body", 'search synth\nnoise().subchain("test") {\n  /* empty */\n}.write(o0)', "Subchain body cannot be empty at line 2 col 9", 2, 9),
            ("CRLF and tab subchain kwarg", "// 😀\r\nsearch synth\r\n\tnoise().subchain(name: 123) { .noise() }.write(o0)", "Expected string value for subchain name at line 3 col 25", 3, 25),
            ("UTF-16 subchain missing dot column", 'search synth\nlet x = "😀"; noise().subchain("test") { noise() }.write(o0)', "Expected '.' before chain element in subchain body at line 2 col 42", 2, 42),
        ]
        programs = {f"subchain_{idx}.dsl": src for idx, (_, src, _, _, _) in enumerate(cases)}
        for dump_script in ("_parse_dump.gd", "_validate_dump.gd"):
            dumped = self._dump(dump_script, programs)
            for idx, (name, _, msg, line, col) in enumerate(cases):
                key = f"subchain_{idx}.dsl"
                res = dumped[key]
                self.assertFalse(res["ok"], f"Expected {name} to fail in {dump_script}")
                self.assertEqual(res["error"], msg)
                diag = res["diagnostic"]
                self.assertEqual(diag["code"], "P006")
                self.assertEqual(diag["stage"], "parser")
                self.assertEqual(diag["severity"], "error")
                self.assertEqual(diag["message"], msg)
                self.assertEqual(diag["location"], {"line": line, "column": col})
                self.assertIsNotNone(diag["span"])
                self.assertIn("start", diag["span"])
                self.assertIn("end", diag["span"])

    def test_subchain_expectation_precedence(self):
        cases = [
            ("missing lparen after subchain", 'search synth\nnoise().subchain "test" { .noise() }.write(o0)', "P001", "Expect '(' after subchain at line 2 col 18"),
            ("non-string positional subchain arg", "search synth\nnoise().subchain(1) {}", "P002", "Expect ')' after subchain arguments at line 2 col 18"),
            ("missing lbrace for subchain body", 'search synth\nnoise().subchain("test") .noise().write(o0)', "P001", "Expect '{' to start subchain body at line 2 col 26"),
            ("trailing dot in subchain body", 'search synth\nnoise().subchain("test") { . }', "P001", "Expected identifier at line 2 col 30"),
        ]
        programs = {f"subchain_prec_{idx}.dsl": src for idx, (_, src, _, _) in enumerate(cases)}
        for dump_script in ("_parse_dump.gd", "_validate_dump.gd"):
            dumped = self._dump(dump_script, programs)
            for idx, (name, _, code, msg) in enumerate(cases):
                res = dumped[f"subchain_prec_{idx}.dsl"]
                self.assertFalse(res["ok"], f"Expected {name} to fail in {dump_script}")
                self.assertEqual(res["error"], msg)
                self.assertEqual(res["diagnostic"]["code"], code)

    def test_valid_subchains_compile(self):
        cases = [
            ("empty args", "search synth\nnoise().subchain() { .noise() }.write(o0)\nrender(o0)"),
            ("positional name", 'search synth\nnoise().subchain("loop") { .noise() }.write(o0)\nrender(o0)'),
            ("keyword args", 'search synth\nnoise().subchain(name: "loop", id: "sc1") { .noise() }.write(o0)\nrender(o0)'),
        ]
        programs = {f"valid_subchain_{idx}.dsl": src for idx, (_, src) in enumerate(cases)}
        for dump_script in ("_parse_dump.gd", "_validate_dump.gd"):
            dumped = self._dump(dump_script, programs)
            for idx, (name, _) in enumerate(cases):
                res = dumped[f"valid_subchain_{idx}.dsl"]
                self.assertTrue(res["ok"], f"Expected {name} to succeed in {dump_script}: {res.get('error')}")

    def test_call_form_diagnostics_p007(self):
        cases = [
            ("from named arguments", "search synth\nlet x = from(a: 1, b: 2)", "'from' does not support named arguments at line 2 col 9", 2, 9),
            ("from missing second argument", "search synth\nlet x = from(synth)", "'from' requires exactly two arguments (namespace, call) at line 2 col 9", 2, 9),
            ("from namespace not an identifier", "search synth\nlet x = from(1, probe())", "'from' namespace argument must be an identifier at line 2 col 9", 2, 9),
            ("from second argument not a call", "search synth\nlet x = from(synth, 1)", "'from' second argument must be a call expression at line 2 col 9", 2, 9),
            ("inline namespace", "search synth\nnd.noise()", "Inline namespace syntax 'nd.noise()' is not allowed. Use 'search nd' at the start of the program instead, at line 2 col 1", 2, 1),
            ("positional then keyword", "search synth\ndiagProbe(1, x: 2)", "Cannot mix positional and keyword arguments at line 2 col 14", 2, 14),
            ("keyword then positional", "search synth\ndiagProbe(x: 1, 2)", "Cannot mix positional and keyword arguments at line 2 col 17", 2, 17),
            ("CRLF tab and UTF-16", "// 😀\r\nsearch synth\r\n\tdiagProbe(1, x: 2)", "Cannot mix positional and keyword arguments at line 3 col 15", 3, 15),
            ("UTF-16 inline namespace column", 'search synth\nlet x = "😀"; nd.noise()', "Inline namespace syntax 'nd.noise()' is not allowed. Use 'search nd' at the start of the program instead, at line 2 col 15", 2, 15),
        ]
        programs = {f"call_form_{idx}.dsl": src for idx, (_, src, _, _, _) in enumerate(cases)}
        for dump_script in ("_parse_dump.gd", "_validate_dump.gd"):
            dumped = self._dump(dump_script, programs)
            for idx, (name, _, msg, line, col) in enumerate(cases):
                key = f"call_form_{idx}.dsl"
                res = dumped[key]
                self.assertFalse(res["ok"], f"Expected {name} to fail in {dump_script}")
                self.assertEqual(res["error"], msg)
                diag = res["diagnostic"]
                self.assertEqual(diag["code"], "P007")
                self.assertEqual(diag["stage"], "parser")
                self.assertEqual(diag["severity"], "error")
                self.assertEqual(diag["message"], msg)
                self.assertEqual(diag["location"], {"line": line, "column": col})
                self.assertIsNotNone(diag["span"])
                self.assertIn("start", diag["span"])
                self.assertIn("end", diag["span"])

    def test_remaining_expectation_diagnostics(self):
        cases = [
            ("expected expression in assignment", "search synth\nlet x = ;", "Expected expression after '=' at line 2 col 9", 2, 9),
            ("expected expression in keyword argument", "search synth\ndiagProbe(a: )", "Expected expression after '=' at line 2 col 14", 2, 14),
            ("expected closing bracket", "search synth\nlet x = [1 2]", "Expected ']' at line 2 col 12", 2, 12),
            ("expected identifier after dot", "search synth\nlet x = foo.+", "Expected identifier after '.' at line 2 col 13", 2, 13),
            ("unexpected primary token", "search synth\ndiagProbe(; 1)", "Unexpected token SEMICOLON at line 2 col 11", 2, 11),
            ("UTF-16 column", 'search synth\nlet x = "😀"; let y = [1 2]', "Expected ']' at line 2 col 26", 2, 26),
        ]
        programs = {f"expect_{idx}.dsl": src for idx, (_, src, _, _, _) in enumerate(cases)}
        for dump_script in ("_parse_dump.gd", "_validate_dump.gd"):
            dumped = self._dump(dump_script, programs)
            for idx, (name, _, msg, line, col) in enumerate(cases):
                key = f"expect_{idx}.dsl"
                res = dumped[key]
                self.assertFalse(res["ok"], f"Expected {name} to fail in {dump_script}")
                self.assertEqual(res["error"], msg)
                diag = res["diagnostic"]
                self.assertEqual(diag["code"], "P001")
                self.assertEqual(diag["stage"], "parser")
                self.assertEqual(diag["severity"], "error")
                self.assertEqual(diag["message"], msg)
                self.assertEqual(diag["location"], {"line": line, "column": col})
                self.assertIsNotNone(diag["span"])
                self.assertIn("start", diag["span"])
                self.assertIn("end", diag["span"])

    def test_number_coercion_diagnostics_use_available_source_locations(self):
        cases = [
            ("binary add left number right output", "search synth\nlet x = 1 + o0", None, None),
            ("binary add left call right number", "search synth\nlet x = diagProbe() + 1", {"line": 2, "column": 9}, None),
            ("binary add left array right number", "search synth\nlet y = [1] + 1", {"line": 2, "column": 9}, {"start": 21, "end": 22}),
            ("array multiplication without drift", "search synth\nlet y = 1 * [1]", {"line": 2, "column": 13}, {"start": 25, "end": 26}),
            ("array unary minus without drift", "search synth\nlet y = -[1]", {"line": 2, "column": 10}, {"start": 22, "end": 23}),
        ]
        programs = {f"to_num_{idx}.dsl": src for idx, (_, src, _, _) in enumerate(cases)}
        for dump_script in ("_parse_dump.gd", "_validate_dump.gd"):
            dumped = self._dump(dump_script, programs)
            for idx, (name, _, expected_location, expected_span) in enumerate(cases):
                key = f"to_num_{idx}.dsl"
                res = dumped[key]
                self.assertFalse(res["ok"], f"Expected {name} to fail in {dump_script}")
                self.assertEqual(res["error"], "Expected number")
                diag = res["diagnostic"]
                self.assertEqual(diag["code"], "P001")
                self.assertEqual(diag["stage"], "parser")
                self.assertEqual(diag["severity"], "error")
                self.assertEqual(diag["message"], "Expected number")
                self.assertEqual(diag["location"], expected_location)
                self.assertEqual(diag["span"], expected_span)

    def test_valid_call_forms_compile(self):
        cases = [
            ("from override namespace", "search synth\nlet x = from(synth, probe())"),
            ("mixed automation arguments", "search synth\nlet a = midi(1, channel: 2)"),
        ]
        programs = {f"valid_call_{idx}.dsl": src for idx, (_, src) in enumerate(cases)}
        dumped = self._dump("_parse_dump.gd", programs)
        for idx, (name, _) in enumerate(cases):
            res = dumped[f"valid_call_{idx}.dsl"]
            self.assertTrue(res["ok"], f"Expected {name} to succeed in _parse_dump.gd: {res.get('error')}")

        from_ast = dumped["valid_call_0.dsl"]["ast"]
        from_expr = from_ast["vars"][0]["expr"]
        self.assertEqual(from_expr["type"], "Call")
        self.assertEqual(from_expr["name"], "probe")
        self.assertEqual(from_expr["namespace"]["name"], "synth")
        self.assertEqual(from_expr["namespace"]["explicit"], True)
        self.assertEqual(from_expr["namespace"]["source"], "from")
        self.assertEqual(from_expr["namespace"]["fromOverride"], True)

        midi_ast = dumped["valid_call_1.dsl"]["ast"]
        midi_expr = midi_ast["vars"][0]["expr"]
        self.assertEqual(midi_expr["type"], "Midi")
        self.assertEqual(midi_expr["channel"]["value"], 2)

    def test_array_literal_coercion_diagnostic_has_span(self):
        source = "search synth\nlet x = [1] + 1"
        dumped = self._dump("_parse_dump.gd", {"arr_coercion.dsl": source})["arr_coercion.dsl"]
        self.assertFalse(dumped["ok"])
        diag = dumped["diagnostic"]
        self.assertEqual(diag["code"], "P001")
        self.assertEqual(diag["location"], {"line": 2, "column": 9})
        self.assertEqual(diag["span"], {"start": 21, "end": 22})

    def test_subchain_argument_diagnostics(self):
        source = 'search synth\nnoise().subchain(bad: "x", name: "a" name: "b") { .noise() }.write(o0)\nrender(o0)'
        # In permissive mode, validator surfaces all 3 subchain argument diagnostics
        permissive_dump = self._dump("_validate_dump.gd", {"permissive.dsl": source})["permissive.dsl"]
        self.assertTrue(permissive_dump["ok"])
        diags = permissive_dump["out"]["diagnostics"]
        codes = [d["code"] for d in diags if d["code"] in ("P008", "P009", "P010")]
        self.assertEqual(codes, ["P008", "P010", "P009"])

        # In strict mode, unknown key fails with P008
        strict_dump = self._dump("_validate_dump.gd", {"strict.dsl": source}, extra_args=["--strict-subchain-args"])["strict.dsl"]
        self.assertFalse(strict_dump["ok"])
        diag = strict_dump["diagnostic"]
        self.assertEqual(diag["code"], "P008")
        self.assertEqual(diag["location"], {"line": 2, "column": 18})
        self.assertIsNotNone(diag["span"])
        self.assertIn("Unknown subchain argument 'bad'", diag["message"])

        # In strict mode, duplicate key fails with P009
        dup_src = 'search synth\nnoise().subchain(name: "a", name: "b") { .noise() }.write(o0)\nrender(o0)'
        dup_dump = self._dump("_validate_dump.gd", {"dup.dsl": dup_src}, extra_args=["--strict-subchain-args"])["dup.dsl"]
        self.assertFalse(dup_dump["ok"])
        self.assertEqual(dup_dump["diagnostic"]["code"], "P009")

        # In strict mode, missing comma fails with P010
        comma_src = 'search synth\nnoise().subchain(name: "a" id: "b") { .noise() }.write(o0)\nrender(o0)'
        comma_dump = self._dump("_validate_dump.gd", {"comma.dsl": comma_src}, extra_args=["--strict-subchain-args"])["comma.dsl"]
        self.assertFalse(comma_dump["ok"])
        self.assertEqual(comma_dump["diagnostic"]["code"], "P010")

    def test_expander_propagates_pass_fields(self):
        source = """
            search synth3d
            cell3d().write(o0)
            render(o0)
        """
        output = self._dump("_expand_dump.gd", {"cell3d.dsl": source})["cell3d.dsl"]
        self.assertTrue(output["ok"], output)
        passes = output["out"]["passes"]
        cell_pass = next(p for p in passes if p.get("effectFunc") == "cell3d")
        self.assertEqual(cell_pass.get("name"), "precompute")
        self.assertIn("viewport", cell_pass)
        self.assertIsInstance(cell_pass["viewport"], dict)
        self.assertEqual(cell_pass["viewport"]["width"], {"param": "volumeSize", "default": 64})
        self.assertEqual(cell_pass["viewport"]["height"], {"param": "volumeSize", "power": 2, "default": 4096})


    def test_comments_and_trailing_array_comma_preserve_arguments(self):
        source = """search synth
noise(/* before key */ scaleX: /* before value */ [10, /* element */ 20,],
    // next keyword
    seed: 7 /* before close */).write(o0)
render(o0)
"""
        output = self._dump("_validate_dump.gd", {"comments.dsl": source})["comments.dsl"]
        self.assertTrue(output["ok"], output)
        self.assertEqual(output["out"]["diagnostics"], [])
        args = output["out"]["plans"][0]["chain"][0]["args"]
        self.assertEqual(args["scaleX"], [10, 20])
        self.assertEqual(args["seed"], 7)

    def test_call_and_literal_source_locations_survive_arithmetic(self):
        source = 'search synth\nsolid(#804020, -1 + 2 * 3).write(o0)\nrender(o0)\n'
        output = self._dump("_parse_dump.gd", {"locations.dsl": source})["locations.dsl"]
        self.assertTrue(output["ok"], output)
        call = output["ast"]["plans"][0]["chain"][0]
        self.assertEqual(call.get("loc"), {"line": 2, "col": 1})
        self.assertEqual(call["args"][0].get("loc"), {"line": 2, "col": 7})
        self.assertEqual(call["args"][1]["value"], 5)
        self.assertEqual(call["args"][1].get("loc"), {"line": 2, "col": 17})

    def test_excess_positionals_are_an_error_that_keeps_the_bound_arguments(self):
        # The reference reports S009 as an error: the program is refused, and the validator
        # still reports the arguments it bound.
        source = 'search synth\nsolid(#804020, 0.5, 9).write(o0)\nrender(o0)\n'
        output = self._dump("_validate_dump.gd", {"excess.dsl": source})["excess.dsl"]
        self.assertTrue(output["ok"], output)
        diagnostics = output["out"]["diagnostics"]
        self.assertEqual(len(diagnostics), 1, diagnostics)
        self.assertEqual(diagnostics[0]["code"], "S009")
        self.assertEqual(diagnostics[0]["severity"], "error")
        self.assertEqual(diagnostics[0]["location"], {"line": 2, "column": 21})
        self.assertEqual(output["out"]["plans"][0]["chain"][0]["args"]["alpha"], 0.5)

    def test_let_call_diagnostics_use_the_call_site(self):
        source = 'search synth, points\nlet follow = flow(fieldTex: o1)\nnoise().follow().write(o0)\nrender(o0)\n'
        output = self._dump("_validate_dump.gd", {"alias.dsl": source})["alias.dsl"]
        self.assertTrue(output["ok"], output)
        diagnostics = output["out"]["diagnostics"]
        self.assertEqual(len(diagnostics), 1, diagnostics)
        self.assertEqual(diagnostics[0]["code"], "S007", diagnostics)
        self.assertEqual(diagnostics[0].get("location"), {"line": 3, "column": 9})

    def test_stable_let_positionals_keep_their_parameter_indexes(self):
        source = 'search synth\nlet paint = solid(alpha: 0.25)\npaint(#804020, 0.75).write(o0)\nrender(o0)\n'
        output = self._dump("_validate_dump.gd", {"indexes.dsl": source})["indexes.dsl"]
        self.assertTrue(output["ok"], output)
        self.assertEqual(output["out"]["diagnostics"], [])
        args = output["out"]["plans"][0]["chain"][0]["args"]
        self.assertEqual(args["alpha"], 0.25)
        for value, expected in zip(args["color"], [128 / 255, 64 / 255, 32 / 255, 1]):
            self.assertAlmostEqual(value, expected)

    def test_experimental_mixed_and_object_arguments_remain_rejected(self):
        programs = {
            "mixed.dsl": 'search synth\nsolid(#fff, alpha: 0.5).write(o0)\nrender(o0)\n',
            "object.dsl": 'search synth\nsolid({r: 1}).write(o0)\nrender(o0)\n',
        }
        outputs = self._dump("_parse_dump.gd", programs)
        for name, output in outputs.items():
            with self.subTest(name=name):
                self.assertFalse(output["ok"], output)
                self.assertEqual(output["diagnostic"]["severity"], "error")

    def test_color_vector_constructors_preserve_components_and_bad_arity_falls_back(self):
        source = r'''
            search synth, filter
            solid(color: vec3(0.3, 0.2, 0.25)).write(o0)
            solid(color: vec4(0.3, 0.2, 0.25, 0.4)).write(o1)
            solid(color: [0.2, 0.4, 0.6]).tint(color: vec3(0.3, 0.2, 0.25), alpha: 1, mode: 0).write(o2)
            solid(color: vec2(0.3, 0.2)).write(o3)
            solid(color: vec3(0.3, 0.2)).write(o4)
            solid(color: vec3(0.3, 0.2, 0.25, 0.4)).write(o5)
            solid(color: vec4(0.3, 0.2, 0.25)).write(o6)
            solid(color: vec4(0.3, 0.2, 0.25, 0.4, 1)).write(o7)
            render(o0)
        '''
        output = self._dump("_validate_dump.gd", {"color_ctors.dsl": source})["color_ctors.dsl"]

        self.assertTrue(output["ok"])
        self.assertEqual([diag["code"] for diag in output["out"]["diagnostics"]], ["S002"] * 5)
        plans = output["out"]["plans"]
        self.assertEqual(plans[0]["chain"][0]["args"]["color"], [0.3, 0.2, 0.25])
        self.assertEqual(plans[1]["chain"][0]["args"]["color"], [0.3, 0.2, 0.25, 0.4])
        self.assertEqual(plans[2]["chain"][1]["args"]["color"], [0.3, 0.2, 0.25])
        for index in range(3, 8):
            self.assertEqual(plans[index]["chain"][0]["args"]["color"], [0.5, 0.5, 0.5])

    def test_constructor_kwargs_forms_are_rejected_at_parse(self):
        programs = {
            "vec3_kwargs.dsl": 'search synth\nsolid(color: vec3(0.3, 0.2, 0.25, bogus: 1)).write(o0)\nrender(o0)\n',
            "vec4_kwargs.dsl": 'search synth\nsolid(color: vec4(0.3, 0.2, 0.25, 0.4, bogus: 1)).write(o0)\nrender(o0)\n',
        }
        outputs = self._dump("_parse_dump.gd", programs)
        for name, output in outputs.items():
            with self.subTest(name=name):
                self.assertFalse(output["ok"], output)
                self.assertEqual(output["diagnostic"]["code"], "P007")
                self.assertEqual(output["diagnostic"]["severity"], "error")


    def test_keyword_table_inherited_names_lex_as_identifiers(self):
        names = ["toString", "valueOf", "constructor", "hasOwnProperty", "__proto__"]
        lexemes = self._dump("_lex_dump.gd", {f"{name}.lex.dsl": name for name in names})
        for name in names:
            with self.subTest(name=name):
                self.assertEqual([token["type"] for token in lexemes[f"{name}.lex.dsl"]], ["IDENT", "EOF"])

    def test_a_member_segment_through_an_inherited_name_lexes_as_identifiers(self):
        lexemes = self._dump("_lex_dump.gd", {"member.lex.dsl": "oscKind.toString"})
        self.assertEqual(
            [token["type"] for token in lexemes["member.lex.dsl"]],
            ["IDENT", "DOT", "IDENT", "EOF"],
        )

    def test_reserved_words_still_lex_as_keywords(self):
        source = "let render write write3d true false if elif else break continue return search subchain"
        lexemes = self._dump("_lex_dump.gd", {"reserved.lex.dsl": source})
        self.assertEqual(
            [token["type"] for token in lexemes["reserved.lex.dsl"]],
            [
                "LET", "RENDER", "WRITE", "WRITE3D", "TRUE", "FALSE", "IF", "ELIF",
                "ELSE", "BREAK", "CONTINUE", "RETURN", "SEARCH", "SUBCHAIN", "EOF",
            ],
        )

    def test_keyword_table_inherited_names_bind_as_let_variables(self):
        names = ["toString", "valueOf", "constructor", "hasOwnProperty", "__proto__"]
        programs = {
            f"bind_{name}.dsl": f"search synth\nlet {name} = 2\nnoise(scaleX: {name}).write(o0)\nrender(o0)\n"
            for name in names
        }
        outputs = self._dump("_validate_dump.gd", programs)
        for name in names:
            with self.subTest(name=name):
                output = outputs[f"bind_{name}.dsl"]
                self.assertTrue(output["ok"], output)
                self.assertEqual(output["out"]["diagnostics"], [])
                bound = output["out"]["plans"][0]["chain"][0]["args"]["scaleX"]
                self.assertEqual(bound["_varRef"], name)
                self.assertEqual(bound["value"], 2)

    def test_an_unknown_inherited_member_reaches_condition_validation(self):
        source = "search synth\nnoise().write(o0)\nif (oscKind.toString) { noise().write(o1) }\nrender(o0)\n"
        output = self._dump("_validate_dump.gd", {"cond.dsl": source})["cond.dsl"]
        self.assertTrue(output["ok"], output)
        self.assertEqual(
            [
                {"code": diag["code"], "severity": diag["severity"], "message": diag["message"]}
                for diag in output["out"]["diagnostics"]
            ],
            [{"code": "S001", "severity": "error", "message": "Unknown enum path: 'oscKind.toString'"}],
        )

    def test_vec3_parameter_preserves_automation_component_descriptors(self):
        source = (
            "search synth, render\n"
            "noise().renderLandscape3d(rotation: vec3(osc(), 0, 0)).write(o0)\n"
            "noise().renderLandscape3d(rotation: vec3(midi(1), 1, 2)).write(o1)\n"
            "noise().renderLandscape3d(rotation: vec3(audio(0), 3, 4)).write(o2)\n"
            "render(o0)\n"
        )
        output = self._dump("_validate_dump.gd", {"vec_automation.dsl": source})["vec_automation.dsl"]
        self.assertTrue(output["ok"], output)
        self.assertEqual(output["out"]["diagnostics"], [])
        rotations = [
            next(step["args"]["rotation"] for step in plan["chain"]
                 if step.get("op") == "render.renderLandscape3d")
            for plan in output["out"]["plans"]
        ]

        osc = rotations[0]
        self.assertEqual(osc[1:], [0, 0])
        self.assertEqual(
            {key: osc[0][key] for key in ("type", "oscType", "min", "max", "speed", "offset", "seed")},
            {"type": "Oscillator", "oscType": 0, "min": 0, "max": 1, "speed": 1, "offset": 0, "seed": 1},
        )
        self.assertEqual(osc[0]["_ast"]["oscType"], {"type": "Ident", "name": "sine"})

        midi = rotations[1]
        self.assertEqual(midi[1:], [1, 2])
        self.assertEqual(
            {key: midi[0][key] for key in ("type", "channel", "mode", "min", "max", "sensitivity")},
            {"type": "Midi", "channel": 1, "mode": 4, "min": 0, "max": 1, "sensitivity": 1},
        )
        self.assertEqual(midi[0]["_ast"]["mode"], {"type": "Ident", "name": "velocity"})

        audio = rotations[2]
        self.assertEqual(audio[1:], [3, 4])
        self.assertEqual(
            {key: audio[0][key] for key in ("type", "band", "min", "max", "_invalid")},
            {"type": "Audio", "band": 0, "min": 0, "max": 1, "_invalid": False},
        )

    def test_automation_default_enum_choices_are_not_shadowed_by_lets(self):
        source = (
            "search synth, render\n"
            "let sine = 1\n"
            "let velocity = 0\n"
            "noise(scaleX: osc()).write(o0)\n"
            "noise(scaleX: midi(1)).write(o1)\n"
            "noise().renderLandscape3d(rotation: vec3(osc(), 0, 0)).write(o2)\n"
            "noise().renderLandscape3d(rotation: vec3(midi(1), 0, 0)).write(o3)\n"
            "render(o0)\n"
        )
        output = self._dump("_validate_dump.gd", {"shadow.dsl": source})["shadow.dsl"]
        self.assertTrue(output["ok"], output)
        self.assertEqual(output["out"]["diagnostics"], [])
        plans = output["out"]["plans"]
        scalar_osc = plans[0]["chain"][0]["args"]["scaleX"]
        scalar_midi = plans[1]["chain"][0]["args"]["scaleX"]
        vec_osc = next(step["args"]["rotation"] for step in plans[2]["chain"]
                       if step.get("op") == "render.renderLandscape3d")
        vec_midi = next(step["args"]["rotation"] for step in plans[3]["chain"]
                        if step.get("op") == "render.renderLandscape3d")
        self.assertEqual(scalar_osc["oscType"], 0)
        self.assertEqual(scalar_osc["_ast"]["oscType"], {"type": "Ident", "name": "sine"})
        self.assertEqual(scalar_midi["mode"], 4)
        self.assertEqual(scalar_midi["_ast"]["mode"], {"type": "Ident", "name": "velocity"})
        self.assertEqual(vec_osc[0]["oscType"], 0)
        self.assertEqual(vec_osc[0]["_ast"]["oscType"], {"type": "Ident", "name": "sine"})
        self.assertEqual(vec_midi[0]["mode"], 4)
        self.assertEqual(vec_midi[0]["_ast"]["mode"], {"type": "Ident", "name": "velocity"})

    def test_vector_parameters_keep_automation_components_when_a_let_call_merges_kwargs(self):
        source = (
            "search synth, render\n"
            "let spin = vec3(osc(), 0, 0)\n"
            "let select = vec3(midi(1), 0, 0)\n"
            "let point = vec3(1, 2, 3)\n"
            "noise().renderLandscape3d(rotation: spin(extra: 1)).write(o0)\n"
            "noise().renderLandscape3d(rotation: select(_skip: false)).write(o1)\n"
            "noise().renderLandscape3d(rotation: point(extra: 1)).write(o2)\n"
            "render(o0)\n"
        )
        output = self._dump("_validate_dump.gd", {"vec_merged_kwargs.dsl": source})["vec_merged_kwargs.dsl"]
        self.assertTrue(output["ok"], output)
        self.assertEqual(output["out"]["diagnostics"], [])
        rotations = [
            next(step["args"]["rotation"] for step in plan["chain"]
                 if step.get("op") == "render.renderLandscape3d")
            for plan in output["out"]["plans"]
        ]
        self.assertEqual(rotations[0][1:], [0, 0])
        self.assertEqual(rotations[0][0]["type"], "Oscillator")
        self.assertEqual(rotations[0][0]["_ast"]["oscType"], {"type": "Ident", "name": "sine"})
        self.assertEqual(rotations[1][1:], [0, 0])
        self.assertEqual(rotations[1][0]["type"], "Midi")
        self.assertEqual(rotations[1][0]["_ast"]["mode"], {"type": "Ident", "name": "velocity"})
        self.assertEqual(rotations[2], [1, 2, 3])

    def test_vec2_parameters_reject_kwargs_on_a_let_call(self):
        source = (
            "search synth\n"
            "let size = vec2(1, 2)\n"
            "media(imageSize: size(extra: 1)).write(o0)\n"
            "render(o0)\n"
        )
        output = self._dump("_validate_dump.gd", {"vec2_kwargs.dsl": source})["vec2_kwargs.dsl"]
        self.assertTrue(output["ok"], output)
        self.assertEqual(
            [
                {"code": diag["code"], "severity": diag["severity"], "message": diag["message"]}
                for diag in output["out"]["diagnostics"]
            ],
            [{
                "code": "S002",
                "severity": "warning",
                "message": "Argument out of range for 'imageSize' in media()",
            }],
        )
        self.assertEqual(output["out"]["plans"][0]["chain"][0]["args"]["imageSize"], [1024, 1024])

    def test_vector_parameters_report_s003_on_undefined_identifiers(self):
        cases = {
            "vec2.dsl": (
                "search synth\nmedia(imageSize: nopeVec2).write(o0)\nrender(o0)\n",
                "imageSize",
                [1024, 1024],
                "nopeVec2",
            ),
            "vec3.dsl": (
                "search synth, render\nnoise().renderLandscape3d(rotation: nopeVec3).write(o0)\nrender(o0)\n",
                "rotation",
                [45, 324.73561, 330],
                "nopeVec3",
            ),
            "vec4.dsl": (
                "search synth\nremap(zone0_bounds: nopeVec4).write(o0)\nrender(o0)\n",
                "zone0_bounds",
                [0, 0, 1, 1],
                "nopeVec4",
            ),
        }
        outputs = self._dump("_validate_dump.gd", {name: source for name, (source, _, _, _) in cases.items()})
        for name, (_, arg_name, fallback, ident) in cases.items():
            with self.subTest(name=name):
                output = outputs[name]
                self.assertTrue(output["ok"], output)
                self.assertEqual(
                    output["out"]["diagnostics"],
                    [{
                        "code": "S003",
                        "message": f"Variable used before assignment: '{ident}'",
                        "severity": "error",
                        "identifier": ident,
                    }],
                )
                value = next(
                    step["args"][arg_name]
                    for plan in output["out"]["plans"]
                    for step in plan["chain"]
                    if arg_name in step.get("args", {})
                )
                self.assertEqual(len(value), len(fallback))
                for actual, expected in zip(value, fallback):
                    self.assertAlmostEqual(actual, expected, places=5)

    def test_vector_parameter_components_report_s002_matching_reference(self):
        programs = {
            "vec3_inf.dsl": (
                "search synth, render\nnoise().renderLandscape3d(rotation: vec3(1/0, 0, 0)).write(o0)\nrender(o0)\n",
                "render.renderLandscape3d", "rotation", [45, 324.73561, 330],
                "Argument out of range for 'rotation' in renderLandscape3d() (got Infinity, requires a finite number)",
                "Infinity",
            ),
            "vec3_nan.dsl": (
                "search synth, render\nnoise().renderLandscape3d(rotation: vec3(0/0, 0, 0)).write(o0)\nrender(o0)\n",
                "render.renderLandscape3d", "rotation", [45, 324.73561, 330],
                "Argument out of range for 'rotation' in renderLandscape3d() (got NaN, requires a finite number)",
                "[Number]",
            ),
            "vec3_string.dsl": (
                'search synth, render\nnoise().renderLandscape3d(rotation: vec3("x", 0, 0)).write(o0)\nrender(o0)\n',
                "render.renderLandscape3d", "rotation", [0, 0, 0],
                "Argument out of range for 'rotation' in renderLandscape3d()",
                "x",
            ),
            "vec3_seed.dsl": (
                "search synth, render\nnoise().renderLandscape3d(rotation: seed).write(o0)\nrender(o0)\n",
                "render.renderLandscape3d", "rotation", [45, 324.73561, 330],
                "Argument out of range for 'rotation' in renderLandscape3d()",
                "seed",
            ),
            "vec2_inf.dsl": (
                "search synth\nmedia(imageSize: vec2(1/0, 0)).write(o0)\nrender(o0)\n",
                "synth.media", "imageSize", [1024, 1024],
                "Argument out of range for 'imageSize' in media() (got Infinity, requires a finite number)",
                "Infinity",
            ),
            "vec4_inf.dsl": (
                "search synth\nremap(zone0_bounds: vec4(1/0, 0, 0, 1)).write(o0)\nrender(o0)\n",
                "synth.remap", "zone0_bounds", [0, 0, 1, 1],
                "Argument out of range for 'zone0_bounds' in remap() (got Infinity, requires a finite number)",
                "Infinity",
            ),
        }
        outputs = self._dump("_validate_dump.gd", {name: case[0] for name, case in programs.items()})
        for name, (_, op, arg_name, fallback, message, ident) in programs.items():
            with self.subTest(name=name):
                output = outputs[name]
                self.assertTrue(output["ok"], output)
                diagnostics = output["out"]["diagnostics"]
                self.assertEqual(len(diagnostics), 1, diagnostics)
                diag = diagnostics[0]
                self.assertEqual(diag["code"], "S002")
                self.assertEqual(diag["severity"], "warning")
                self.assertEqual(diag["message"], message)
                self.assertEqual(diag["identifier"], ident)
                step = next(
                    step for plan in output["out"]["plans"] for step in plan["chain"]
                    if step.get("op") == op
                )
                self.assertEqual(len(step["args"][arg_name]), len(fallback))
                for actual, expected in zip(step["args"][arg_name], fallback):
                    self.assertAlmostEqual(actual, expected, places=5)


if __name__ == "__main__":
    unittest.main()


