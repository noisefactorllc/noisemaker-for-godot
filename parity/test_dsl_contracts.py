#!/usr/bin/env python3
import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PROBE = REPO / "parity" / "dsl_contracts_probe.gd"
MARKER = "DSL_CONTRACTS:"
TARGETS = (
    "godot/addons/noisemaker/compiler/lang/lexer.gd",
    "godot/addons/noisemaker/compiler/lang/validator.gd",
    "godot/addons/noisemaker/compiler/graph/palette_expansion.gd",
)


def _godot():
    env = os.environ.get("GODOT")
    if env:
        return Path(env)
    for name in ("Godot", "godot", "Godot4", "godot4"):
        found = shutil.which(name)
        if found:
            return Path(found)
    candidate = Path("/Applications/Godot.app/Contents/MacOS/Godot")
    return candidate if candidate.exists() else None


class DslContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.godot = _godot()
        if cls.godot is None:
            raise RuntimeError(
                "DSL contract gate requires a Godot binary (set GODOT or put godot on PATH)"
            )
        result = subprocess.run(
            [
                str(cls.godot),
                "--headless",
                "--path",
                str(REPO / "godot"),
                "--script",
                str(PROBE),
            ],
            capture_output=True,
            text=True,
            timeout=180,
        )
        cls.stderr = result.stderr
        lines = [ln for ln in result.stdout.splitlines() if ln.startswith(MARKER)]
        if result.returncode != 0 or not lines:
            raise RuntimeError(
                f"dsl_contracts_probe failed (exit {result.returncode}): "
                f"{result.stdout[-800:]}{result.stderr[-800:]}"
            )
        cls.report = json.loads(lines[-1][len(MARKER):])

    def _codes(self, case):
        self.assertTrue(self.report[case]["ok"], case)
        return [d["code"] for d in self.report[case]["diagnostics"]]

    def _messages(self, case):
        return [d["message"] for d in self.report[case]["diagnostics"]]

    def test_reference_prefixed_identifiers_lex_whole(self):
        for name, tokens in self.report["identifiers"].items():
            self.assertEqual(
                tokens,
                [["LET", "let"], ["IDENT", name], ["EQUAL", "="], ["NUMBER", "1"], ["EOF", ""]],
                name,
            )

    def test_surface_references_keep_their_token_type(self):
        expected = {
            "o0": "OUTPUT_REF",
            "s1": "SOURCE_REF",
            "vol2": "VOL_REF",
            "geo3": "GEO_REF",
            "xyz1": "XYZ_REF",
            "vel1": "VEL_REF",
            "rgba1": "RGBA_REF",
            "mesh1": "MESH_REF",
        }
        for ref, token_type in expected.items():
            tokens = self.report["references"][ref]
            self.assertEqual(tokens[2], [token_type, ref], ref)

    def test_vec2_member_accepts_a_valid_constructor(self):
        case = self.report["media_vec2"]
        self.assertEqual(self._codes("media_vec2"), [])
        self.assertEqual([1024, 2048], [int(v) for v in case["args"]["imageSize"]])

    def test_vec2_member_clones_omitted_defaults(self):
        self.assertEqual(self._codes("media_omitted"), [])
        self.assertEqual([1024, 1024], [int(v) for v in self.report["media_omitted"]["args"]["imageSize"]])
        cloned = self.report["cloned_defaults"]
        self.assertEqual([123, 1024], [int(v) for v in cloned["first"]])
        self.assertEqual([1024, 1024], [int(v) for v in cloned["second"]])

    def test_vec2_member_rejects_malformed_values(self):
        self.assertEqual(self._codes("media_scalar"), ["S002"])
        self.assertEqual([1024, 1024], [int(v) for v in self.report["media_scalar"]["args"]["imageSize"]])
        self.assertEqual(self._codes("media_string"), ["S001"])
        self.assertEqual(self._codes("media_ident"), ["S003"])

    def test_nonfinite_vec2_components_fall_back(self):
        self.assertEqual(self._codes("media_nonfinite"), ["S002", "S002"])
        self.assertIn("Infinity", self._messages("media_nonfinite")[0])
        self.assertIn("NaN", self._messages("media_nonfinite")[1])
        self.assertEqual([1024, 1024], [int(v) for v in self.report["media_nonfinite"]["args"]["imageSize"]])

    def test_nonfinite_numeric_member_falls_back(self):
        self.assertEqual(self._codes("numeric_nonfinite"), ["S002"])
        self.assertEqual(1, int(self.report["numeric_nonfinite"]["args"]["seed"]))

    def _assert_color_fallback(self, case):
        self.assertEqual(self._codes(case), ["S002", "S002"], case)
        messages = self._messages(case)
        self.assertIn("Infinity", messages[0])
        self.assertIn("NaN", messages[1])
        self.assertEqual([0.5, 0.5, 0.5], self.report[case]["args"]["color"], case)

    def test_nonfinite_vector_and_array_components_fall_back(self):
        for case in ("vec3_nonfinite", "vec4_nonfinite", "array_nonfinite"):
            self._assert_color_fallback(case)

    def test_palette_expansion_rejects_invalid_indices(self):
        palettes = self.report["palettes"]
        self.assertEqual("expanded", palettes["int"])
        self.assertEqual("expanded", palettes["integral_float"])
        for key in ("fraction", "infinite", "nan", "zero", "negative", "over"):
            self.assertIsNone(palettes[key], key)

    def test_targeted_modules_report_their_contracts(self):
        evidence = {
            "lexer.gd": [
                name for name, tokens in self.report["identifiers"].items()
                if [token[0] for token in tokens].count("IDENT") == 1
            ],
            "validator.gd": [
                case for case in ("media_nonfinite", "numeric_nonfinite", "vec3_nonfinite")
                if [d["code"] for d in self.report[case]["diagnostics"]] == ["S002"]
            ],
            "palette_expansion.gd": [
                key for key, value in self.report["palettes"].items() if value is None
            ],
        }
        for target in TARGETS:
            self.assertTrue(evidence[target.rsplit("/", 1)[-1]], target)


if __name__ == "__main__":
    unittest.main()
