#!/usr/bin/env python3
"""Headless Godot tests for the 2.x shared hash library and GLSL #include preprocessing."""

import hashlib
import os
import struct
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))


def expected_stage_digest(include_bodies: dict[str, str]) -> str:
    h = hashlib.sha256()
    h.update(b"nm-include-v1\x00")
    for k in sorted(include_bodies):
        kb = k.encode("utf-8")
        vb = include_bodies[k].encode("utf-8")
        h.update(struct.pack(">Q", len(kb)))
        h.update(kb)
        h.update(struct.pack(">Q", len(vb)))
        h.update(vb)
    return h.hexdigest()


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class HashLibraryTests(unittest.TestCase):
    def _run_godot_script(self, script: str):
        with tempfile.TemporaryDirectory(prefix="nm-godot-hash-") as tmp:
            script_path = Path(tmp) / "hash_test.gd"
            script_path.write_text(textwrap.dedent(script))
            return subprocess.run(
                [str(GODOT), "--headless", "--path", str(REPO / "godot"), "--script", str(script_path)],
                capture_output=True,
                text=True,
                timeout=30,
            )

    def test_hash_library_matches_bitexact_fixture(self):
        fixture_path = REPO / "parity" / "fixtures" / "hash_bitexact.json"
        self.assertTrue(fixture_path.is_file())
        script = f"""
            extends SceneTree

            const NMHash := preload("res://addons/noisemaker/runtime/nm_hash.gd")

            func _init() -> void:
                var txt := FileAccess.get_file_as_string("{fixture_path}")
                var fx = JSON.parse_string(txt)
                if not (fx is Dictionary):
                    print("HASH_TEST: failed to load fixture")
                    quit(1)
                    return

                for row in fx["hash_u32"]:
                    var got := NMHash.nm_hash_u32(int(row["input"]))
                    if got != int(row["output"]):
                        print("MISMATCH hash_u32 ", row, " got=", got)
                        quit(1)
                        return
                    var unorm_bits := NMHash._float_to_u32_bits(NMHash.nm_hash_to_unorm(got))
                    var exp_bits := NMHash._float_to_u32_bits(float(row["unorm"]))
                    if unorm_bits != exp_bits:
                        print("MISMATCH hash_u32 unorm ", row, " got_bits=", unorm_bits, " exp_bits=", exp_bits)
                        quit(1)
                        return
                for row in fx["hash_uvec2"]:
                    var inp: Array = row["input"]
                    var got := NMHash.nm_hash_uvec2(int(inp[0]), int(inp[1]))
                    if got != int(row["output"]):
                        print("MISMATCH hash_uvec2 ", row, " got=", got)
                        quit(1)
                        return
                for row in fx["hash_uvec3"]:
                    var inp: Array = row["input"]
                    var got := NMHash.nm_hash_uvec3(int(inp[0]), int(inp[1]), int(inp[2]))
                    if got != int(row["output"]):
                        print("MISMATCH hash_uvec3 ", row, " got=", got)
                        quit(1)
                        return
                for row in fx["hash_uvec4"]:
                    var inp: Array = row["input"]
                    var got := NMHash.nm_hash_uvec4(int(inp[0]), int(inp[1]), int(inp[2]), int(inp[3]))
                    if got != int(row["output"]):
                        print("MISMATCH hash_uvec4 ", row, " got=", got)
                        quit(1)
                        return
                for row in fx["pcg3d"]:
                    var inp: Array = row["input"]
                    var exp: Array = row["output"]
                    var got := NMHash.nm_pcg3d(int(inp[0]), int(inp[1]), int(inp[2]))
                    if got[0] != int(exp[0]) or got[1] != int(exp[1]) or got[2] != int(exp[2]):
                        print("MISMATCH pcg3d ", row, " got=", got)
                        quit(1)
                        return
                for row in fx["seed_u32"]:
                    var got := NMHash.nm_seed_u32(int(row["input"]))
                    if got != int(row["output"]):
                        print("MISMATCH seed_u32 ", row, " got=", got)
                        quit(1)
                        return
                for row in fx["rand_u32"]:
                    var got := NMHash.nm_rand_u32(int(row["seed"]), int(row["index"]))
                    if got != int(row["output"]):
                        print("MISMATCH rand_u32 ", row, " got=", got)
                        quit(1)
                        return
                for row in fx["rand_f32"]:
                    var got_f := NMHash.nm_rand_f32(int(row["seed"]), int(row["index"]))
                    var got_bits := NMHash._float_to_u32_bits(got_f)
                    if got_bits != int(row["f32_bits"]):
                        print("MISMATCH rand_f32 ", row, " got_bits=", got_bits)
                        quit(1)
                        return
                for row in fx["lattice_i32"]:
                    var got := NMHash.nm_lattice_i32(float(row["input"]))
                    if got != int(row["output"]) or NMHash._u32(got) != int(row["u32_bits"]):
                        print("MISMATCH lattice_i32 ", row, " got=", got)
                        quit(1)
                        return
                for row in fx["lattice_floor2"]:
                    var coord: Array = row["coord"]
                    var exp_cell: Array = row["cell"]
                    var cell := NMHash.nm_lattice_ivec2(float(coord[0]), float(coord[1]))
                    var got := NMHash.nm_cell_hash2(cell[0], cell[1], int(row["seed"]))
                    if cell[0] != int(exp_cell[0]) or cell[1] != int(exp_cell[1]) or got != int(row["output"]):
                        print("MISMATCH lattice_floor2 ", row, " cell=", cell, " got=", got)
                        quit(1)
                        return
                for row in fx["lattice_ivec3"]:
                    var coord: Array = row["coord"]
                    var exp_cell: Array = row["cell"]
                    var cell := NMHash.nm_lattice_ivec3(float(coord[0]), float(coord[1]), float(coord[2]))
                    var got := NMHash.nm_cell_hash3(cell[0], cell[1], cell[2], int(row["seed"]))
                    if cell[0] != int(exp_cell[0]) or cell[1] != int(exp_cell[1]) or cell[2] != int(exp_cell[2]) or got != int(row["output"]):
                        print("MISMATCH lattice_ivec3 ", row, " cell=", cell, " got=", got)
                        quit(1)
                        return
                for row in fx["cell_hash2"]:
                    var c: Array = row["cell"]
                    var got := NMHash.nm_cell_hash2(int(c[0]), int(c[1]), int(row["seed"]))
                    if got != int(row["output"]):
                        print("MISMATCH cell_hash2 ", row, " got=", got)
                        quit(1)
                        return
                for row in fx["cell_hash3"]:
                    var c: Array = row["cell"]
                    var got := NMHash.nm_cell_hash3(int(c[0]), int(c[1]), int(c[2]), int(row["seed"]))
                    if got != int(row["output"]):
                        print("MISMATCH cell_hash3 ", row, " got=", got)
                        quit(1)
                        return

                print("HASH_FIXTURE: PASS")
                quit(0)
        """
        result = self._run_godot_script(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("HASH_FIXTURE: PASS", result.stdout)

    def test_include_validation_expansion_and_digest(self):
        hash_body = (REPO / "godot/addons/noisemaker/shaders/shared/hash.glsl").read_text(encoding="utf-8")
        exp_digest = expected_stage_digest({"shared/hash.glsl": hash_body})
        script = f"""
            extends SceneTree

            const NMHash := preload("res://addons/noisemaker/runtime/nm_hash.gd")

            func _init() -> void:
                if NMHash.validate_declared_includes(["shared/hash.glsl"]).size() != 0:
                    print("INC_TEST: valid path rejected")
                    quit(1)
                    return
                if NMHash.validate_declared_includes(["../escape.glsl"]).size() == 0:
                    print("INC_TEST: traversal accepted")
                    quit(1)
                    return
                if NMHash.validate_declared_includes(["shared/hash.glsl", "shared/hash.glsl"]).size() == 0:
                    print("INC_TEST: duplicate accepted")
                    quit(1)
                    return
                var ok_res := NMHash.expand_glsl_includes('#include "shared/hash.glsl"\\nvoid main() {{}}', "res://addons/noisemaker/shaders", true)
                if not ok_res["ok"] or not str(ok_res["source"]).contains("nm_hash_u32"):
                    print("INC_TEST: expansion failed ", ok_res)
                    quit(1)
                    return
                var bad_res := NMHash.expand_glsl_includes('#include "../secret.glsl"\\n', "res://addons/noisemaker/shaders", true)
                if bad_res["ok"]:
                    print("INC_TEST: bad include accepted")
                    quit(1)
                    return
                var hash_src := FileAccess.get_file_as_string("res://addons/noisemaker/shaders/shared/hash.glsl")
                var digest := NMHash.compute_stage_include_digest({{"shared/hash.glsl": hash_src}})
                if digest != "{exp_digest}":
                    print("INC_TEST: digest mismatch got=", digest)
                    quit(1)
                    return
                print("INCLUDE_TEST: PASS")
                quit(0)
        """
        result = self._run_godot_script(script)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("INCLUDE_TEST: PASS", result.stdout)


if __name__ == "__main__":
    unittest.main()
