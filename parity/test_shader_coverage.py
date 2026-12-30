#!/usr/bin/env python3
"""Definition-driven coverage gate for shipped Godot effect shaders."""

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


REPO = Path(__file__).resolve().parents[1]
ADDON = REPO / "godot" / "addons" / "noisemaker"
DEFINITIONS = ADDON / "effects"
SHADERS = ADDON / "shaders" / "effects"


def missing_required_shaders():
    missing = []
    for definition_path in sorted(DEFINITIONS.glob("*/*.json")):
        definition = json.loads(definition_path.read_text())
        namespace = definition["namespace"]
        effect = definition["func"]
        for pass_spec in definition.get("passes", []):
            program = pass_spec["program"]
            base = SHADERS / namespace / effect / program
            # Godot's backend loads `<prog>.glsl`, so the program name is a literal
            # suffix: Path.with_suffix() would drop everything after a dot in the
            # program name, hiding a missing file instead of reporting it.
            fragment = base.parent / (program + ".glsl")
            if not fragment.is_file():
                missing.append(fragment.relative_to(ADDON).as_posix())
            if pass_spec.get("drawMode") in {"points", "billboards", "triangles"}:
                vertex = base.parent / (program + ".vert.glsl")
                if not vertex.is_file():
                    missing.append(vertex.relative_to(ADDON).as_posix())
    return missing


# On macOS Godot cross-compiles SPIR-V to MSL, which keeps GLSL function names.
# A function named after an MSL or C++ keyword passes glslang on Vulkan and fails
# the Metal stage, so the pass draws nothing on Apple hardware. SPIRV-Cross
# escapes some keywords (kernel, vertex, fragment, compute, not, texture) but not
# these, which Godot 4.7's Metal 4.0 backend rejected on an Apple M4.
MSL_RESERVED_NAMES = frozenset({
    "and", "and_eq", "array", "as_type", "auto", "bias", "bitand", "bitor",
    "catch", "char", "compl", "constant", "constexpr", "decltype", "delete",
    "device", "explicit", "export", "fast", "friend", "level", "metal",
    "mutable", "new", "noexcept", "not_eq", "nullptr", "object_data",
    "operator", "or", "or_eq", "private", "protected", "ray_data", "register",
    "signed", "size_t", "static_assert", "thread", "threadgroup",
    "threadgroup_imageblock", "throw", "try", "typeid", "typename", "uchar",
    "ushort", "virtual", "xor", "xor_eq",
})
FUNCTION_DECLARATION = re.compile(
    r"\b(?:void|bool|int|uint|float|[biu]?vec[234]|mat[234](?:x[234])?)\s+([A-Za-z_]\w*)\s*\("
)
COMMENT = re.compile(r"//[^\n]*|/\*.*?\*/", re.DOTALL)


def msl_reserved_declarations():
    found = []
    for shader in sorted(SHADERS.rglob("*.glsl")):
        source = COMMENT.sub("", shader.read_text(encoding="utf-8"))
        for name in FUNCTION_DECLARATION.findall(source):
            if name in MSL_RESERVED_NAMES:
                found.append(f"{shader.relative_to(ADDON).as_posix()}: {name}")
    return found


# prng() once folded each component's sign through a float ternary or an
# if/else branch. Software rasterizers build each of those as a branch, and
# effects calling prng() inside loops then spend minutes building one pipeline
# (noisemaker d0ed94ae, a00e96e4). Each of those effects' prng() must select
# the fold per component with a boolean mix(), as the WGSL does with select().
# classicNoisedeck/noise routes through the shared nm_core variant; classicNoisedeck/noise3d
# defines its own n3_prng, which already selects the fold with a boolean mix(). synth/noise
# draws from the integer prng_i32() and folds no sign. The reference retired
# classicNoisedeck caustic, cellNoise, moodscape, shapes and splat from the 2.x catalog.
SHADER_ROOT = ADDON / "shaders"

PRNG_FOLD_SOURCES = (
    "include/nm_core.glsl",
    "shared/hash.glsl",
    "effects/filter/lensWarp/lensWarp.glsl",
    "effects/mixer/cellSplit/cellSplit.glsl",
    "effects/synth/cell/cell.glsl",
    "effects/synth/gabor/gabor.glsl",
    "effects/synth/gradient/gradient.glsl",
    "effects/synth/shape/shape.glsl",
)

PRNG_BODY = re.compile(r"\b(?:vec3 prng|uvec3 nm_pcg3d)\s*\([^)]*\)\s*\{")


def prng_branched_sign_folds():
    found = []
    for name in PRNG_FOLD_SOURCES:
        shader = SHADER_ROOT / name
        if not shader.is_file():
            found.append(f"{name}: missing")
            continue
        source = COMMENT.sub("", shader.read_text(encoding="utf-8"))
        bodies = []
        for match in PRNG_BODY.finditer(source):
            depth, end = 1, match.end()
            while depth and end < len(source):
                if source[end] == "{":
                    depth += 1
                elif source[end] == "}":
                    depth -= 1
                end += 1
            bodies.append(source[match.end():end - 1])
        if not bodies:
            found.append(f"{name}: no vec3 prng()")
            continue
        for body in bodies:
            if "?" in body or re.search(r"\bif\s*\(", body):
                found.append(f"{name}: prng() folds with a branch or ternary")
    return found


class ShaderCoverageTests(unittest.TestCase):
    def test_every_definition_pass_has_its_required_shader_stages(self):
        self.assertEqual([], missing_required_shaders())

    def test_dotted_program_name_resolves_to_literal_glsl_filename(self):
        # A program name is a literal `<prog>.glsl` suffix on disk. The gate must
        # report a missing shader named exactly that file, not a path truncated at
        # the dot (Path.with_suffix would map "render.foo" onto "render.glsl").
        with tempfile.TemporaryDirectory(prefix="nm-shader-coverage-") as tmp:
            root = Path(tmp)
            definitions = root / "definitions"
            shaders = root / "shaders" / "effects"
            (definitions / "synth").mkdir(parents=True)
            (shaders / "synth" / "dotted").mkdir(parents=True)
            definition = {
                "name": "dotted",
                "namespace": "synth",
                "func": "dotted",
                "passes": [{"program": "render.foo", "drawMode": "points"}],
            }
            (definitions / "synth" / "dotted.json").write_text(json.dumps(definition))
            with mock.patch.multiple(
                sys.modules[__name__],
                ADDON=root,
                DEFINITIONS=definitions,
                SHADERS=shaders,
            ):
                missing = missing_required_shaders()
        self.assertEqual(
            missing,
            [
                "shaders/effects/synth/dotted/render.foo.glsl",
                "shaders/effects/synth/dotted/render.foo.vert.glsl",
            ],
        )

    def test_no_shader_function_takes_an_msl_reserved_name(self):
        self.assertEqual([], msl_reserved_declarations())

    def test_no_prng_sign_fold_selects_with_a_branch_or_ternary(self):
        self.assertEqual([], prng_branched_sign_folds())

    def test_registered_effect_definitions_satisfy_specification(self):
        definitions = sorted(DEFINITIONS.glob("*/*.json"))
        self.assertEqual(len(definitions), 203)
        for definition_path in definitions:
            defn = json.loads(definition_path.read_text(encoding="utf-8"))
            eff_name = f"{defn.get('namespace', '?')}.{defn.get('func', '?')}"
            self.assertTrue(
                isinstance(defn.get("name"), str) and defn["name"],
                msg=f"Effect {eff_name} has invalid 'name'",
            )
            self.assertTrue(
                isinstance(defn.get("namespace"), str) and defn["namespace"],
                msg=f"Effect {eff_name} has invalid 'namespace'",
            )
            self.assertTrue(
                isinstance(defn.get("func"), str) and defn["func"],
                msg=f"Effect {eff_name} has invalid 'func'",
            )
            self.assertTrue(
                isinstance(defn.get("passes"), list) and len(defn["passes"]) > 0,
                msg=f"Effect {eff_name} has invalid 'passes'",
            )
            for p in defn["passes"]:
                self.assertIsInstance(p, dict, msg=f"Effect {eff_name} pass is not a dict")
                self.assertTrue(
                    isinstance(p.get("program"), str) and p["program"],
                    msg=f"Effect {eff_name} has invalid pass 'program'",
                )
            globals_dict = defn.get("globals", {})
            if "globals" in defn:
                self.assertIsInstance(globals_dict, dict, msg=f"Effect {eff_name} 'globals' not a dict")
                for k, v in globals_dict.items():
                    self.assertIsInstance(v, dict, msg=f"Effect {eff_name} global '{k}' not a dict")
                    self.assertTrue(
                        isinstance(v.get("type"), str) and v["type"],
                        msg=f"Effect {eff_name} global '{k}' missing valid 'type'",
                    )
            # Upstream retired deprecated parameter aliases (noisemaker a1a3fa2a)
            # but reintroduced them for the fieldTex -> heightTex rename
            # (noisemaker 27a2b58f); the converter carries 'paramAliases' through
            # and the validator resolves them with an S007 deprecation warning.
            # Each alias target must name a declared global (upstream
            # effect-validator.js enforces the same shape).
            aliases = defn.get("paramAliases")
            if aliases is not None:
                self.assertIsInstance(aliases, dict, msg=f"Effect {eff_name} paramAliases not a dict")
                for alias_name, target in aliases.items():
                    self.assertIsInstance(target, str)
                    self.assertTrue(
                        target, msg=f"Effect {eff_name} paramAliases['{alias_name}'] must be a non-empty string"
                    )
                    self.assertIn(
                        target,
                        globals_dict,
                        msg=f"Effect {eff_name} paramAliases['{alias_name}'] references unknown global '{target}'",
                    )

    def test_registered_effect_definitions_texture_and_pass_contract(self):
        definitions = sorted(DEFINITIONS.glob("*/*.json"))
        self.assertEqual(len(definitions), 203)
        viewport_effects = set()
        viewport_pass_count = 0
        for definition_path in definitions:
            defn = json.loads(definition_path.read_text(encoding="utf-8"))
            eff_name = f"{defn.get('namespace', '?')}.{defn.get('func', '?')}"
            for p in defn.get("passes", []):
                if "viewport" in p:
                    viewport_effects.add(eff_name)
                    viewport_pass_count += 1
                    vp = p["viewport"]
                    self.assertIsInstance(vp, dict, msg=f"Effect {eff_name} viewport is not a dict")
                    self.assertTrue(
                        "width" in vp or "height" in vp or "scale" in vp,
                        msg=f"Effect {eff_name} viewport missing dimensions",
                    )
                if "samplerTypes" in p:
                    st = p["samplerTypes"]
                    self.assertIsInstance(st, dict, msg=f"Effect {eff_name} samplerTypes is not a dict")
                    for s_k, s_v in st.items():
                        self.assertIsInstance(s_v, str, msg=f"Effect {eff_name} samplerType {s_k} not a string")
                if "name" in p:
                    self.assertIsInstance(p["name"], str, msg=f"Effect {eff_name} pass name not a string")
                if "type" in p:
                    self.assertIsInstance(p["type"], str, msg=f"Effect {eff_name} pass type not a string")
            for tex_field in ("textures", "textures3d"):
                if tex_field in defn and isinstance(defn[tex_field], dict):
                    for tex_name, tex_spec in defn[tex_field].items():
                        if "mipmaps" in tex_spec:
                            self.assertIsInstance(
                                tex_spec["mipmaps"],
                                bool,
                                msg=f"Effect {eff_name} texture {tex_name} mipmaps not a bool",
                            )
                        if "persistent" in tex_spec:
                            self.assertIsInstance(
                                tex_spec["persistent"],
                                bool,
                                msg=f"Effect {eff_name} texture {tex_name} persistent not a bool",
                            )
                        if "filter" in tex_spec:
                            self.assertIsInstance(
                                tex_spec["filter"],
                                str,
                                msg=f"Effect {eff_name} texture {tex_name} filter not a str",
                            )
        self.assertEqual(len(viewport_effects), 10)
        self.assertEqual(viewport_pass_count, 13)


if __name__ == "__main__":
    unittest.main()
