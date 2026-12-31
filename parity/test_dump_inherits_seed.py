"""The four reference dump tools agree on an `inheritsSeed: true` argument.

`tools/dump-validate.mjs`, `tools/dump-expand.mjs`, and `tools/dump-registry.mjs`
must forward `inheritsSeed` on each op argument spec they pass to `registerOp`,
exactly as `tools/dump-graph.mjs` and `tools/export-graph.mjs` already do
(reference `shaders/src/renderer/canvas.js`). Without that field the reference
validator treats the parameter as a static default instead of a value inherited
from the program `seed` directive, so the three tools disagree with the graph
path on the same program.

Engine-free: each tool runs against a stub reference tree that implements the
documented registration contract — an `inheritsSeed` argument resolves from the
program `seed` directive, any other argument keeps its static default. The
tools are separate processes, so each loads the stub independently.
"""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TOOLS = REPO / "tools"

SEED = 1234
STATIC_DEFAULT = 42
# Must match the stub resolver below: only a forwarded `inheritsSeed` reaches
# this value; a dropped field leaves the static default.
INHERITED = (SEED * 31 + 461) % 1000

STUB = {
    "package.json": '{"type":"module"}\n',
    "shaders/src/lang/lexer.js":
        "export function lex (src) { return String(src) }\n",
    "shaders/src/lang/parser.js":
        "export function parse (src) {\n"
        "  const m = /^\\s*seed\\s+(\\d+)\\s*$/m.exec(src)\n"
        "  return { seed: m ? Number(m[1]) : 0 }\n"
        "}\n",
    "shaders/src/lang/ops.js":
        "export const ops = {}\n"
        "export function registerOp (name, spec) { ops[name] = spec }\n"
        "// Reference contract: an inheritsSeed argument resolves from the program\n"
        "// seed directive; every other argument keeps its static default.\n"
        "export function seedArgValue (def, seed) {\n"
        "  return def.inheritsSeed ? (seed * 31 + 461) % 1000 : def.default\n"
        "}\n",
    "shaders/src/lang/validator.js":
        "import { ops, seedArgValue } from './ops.js'\n"
        "export function validate (ast) {\n"
        "  const resolved = {}\n"
        "  for (const op of Object.values(ops)) {\n"
        "    for (const a of op.args || []) {\n"
        "      if (a.inheritsSeed) resolved[a.name] = seedArgValue(a, ast.seed)\n"
        "      else if (a.default !== undefined) resolved[a.name] = a.default\n"
        "    }\n"
        "  }\n"
        "  return { seed: ast.seed, resolved }\n"
        "}\n"
        "export function registerStarterOps () {}\n",
    "shaders/src/runtime/registry.js":
        "const effects = new Map()\n"
        "export function registerEffect (k, v) { effects.set(k, v) }\n"
        "export function getAllEffects () { return effects }\n",
    "shaders/src/runtime/expander.js":
        "export function expand (plans) { return plans }\n",
    "shaders/src/lang/enums.js":
        "export async function mergeIntoEnums () { return {} }\n",
    "shaders/src/lang/effectAliases.js":
        "export function registerEffectAlias () {}\n",
    "shaders/src/lang/paramAliases.js":
        "export function registerParamAliases () {}\n",
    "shaders/src/index.js":
        "import { ops, registerOp, seedArgValue } from './lang/ops.js'\n"
        "export { ops, registerOp }\n"
        "export { registerEffect } from './runtime/registry.js'\n"
        "export { mergeIntoEnums } from './lang/enums.js'\n"
        "export const stdEnums = null\n"
        "export function registerStarterOps () {}\n"
        "export function sanitizeEnumName (n) { return n }\n"
        "export function compileGraph (src) {\n"
        "  const m = /^\\s*seed\\s+(\\d+)\\s*$/m.exec(src)\n"
        "  const seed = m ? Number(m[1]) : 0\n"
        "  const uniforms = {}\n"
        "  for (const op of Object.values(ops)) {\n"
        "    for (const a of op.args || []) {\n"
        "      if (a.inheritsSeed) uniforms[a.name] = seedArgValue(a, seed)\n"
        "      else if (a.default !== undefined) uniforms[a.name] = a.default\n"
        "    }\n"
        "  }\n"
        "  return {\n"
        "    id: 'stub', source: src,\n"
        "    passes: [{ id: 1, effectNamespace: 'synth', effectFunc: 'life',\n"
        "               program: 'p1', uniforms, inputs: {},\n"
        "               outputs: { fragColor: 'tex' } }],\n"
        "    programs: { p1: { name: 'p1' } }\n"
        "  }\n"
        "}\n",
}

EFFECT = {
    "namespace": "synth",
    "func": "life",
    "globals": {
        "matrixSeed": {"type": "int", "default": STATIC_DEFAULT,
                       "uniform": "matrixSeed", "inheritsSeed": True},
        "gain": {"type": "float", "default": 1, "uniform": "gain"},
    },
    "passes": [],
}

PROGRAM = "search synth, points, render\nseed %d\nnoise().life().write(o0)\nrender(o0)\n" % SEED


def _write(root, relative, text):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class DumpToolInheritsSeedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="nm-dump-seed-")
        cls.root = Path(cls.tmp.name)
        cls.reference = cls.root / "reference"
        for relative, text in STUB.items():
            _write(cls.reference, relative, text)
        cls.effects = cls.root / "effects"
        _write(cls.effects, "synth/life.json", json.dumps(EFFECT))
        cls.program = cls.root / "program.dsl"
        cls.program.write_text(PROGRAM)
        cls.env = {**os.environ, "NM_REFERENCE_ROOT": str(cls.reference)}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_tool(self, name, *args):
        result = subprocess.run(
            ["node", str(TOOLS / name), str(self.effects), *map(str, args)],
            capture_output=True, text=True, timeout=120, cwd=str(REPO),
            env=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def dump_value(self, name):
        out = self.run_tool(name, self.program)[str(self.program)]["out"]
        return out["resolved"]["matrixSeed"] if name != "dump-graph.mjs" \
            else out["passes"][0]["uniforms"]["matrixSeed"]

    def test_validate_and_expand_inherit_the_seed(self):
        self.assertEqual(self.dump_value("dump-validate.mjs"), INHERITED)
        self.assertEqual(self.dump_value("dump-expand.mjs"), INHERITED)

    def test_graph_inherits_the_seed(self):
        self.assertEqual(self.dump_value("dump-graph.mjs"), INHERITED)

    def test_all_dump_tools_agree_on_the_inherited_value(self):
        values = {name: self.dump_value(name)
                  for name in ("dump-validate.mjs", "dump-expand.mjs",
                               "dump-graph.mjs")}
        self.assertEqual(set(values.values()), {INHERITED}, values)
        self.assertNotEqual(values["dump-validate.mjs"], STATIC_DEFAULT)

    def test_registry_forwards_inherits_seed_and_keeps_default(self):
        ops = self.run_tool("dump-registry.mjs")["ops"]
        args = {a["name"]: a for a in ops["synth.life"]["args"]}
        self.assertIs(args["matrixSeed"].get("inheritsSeed"), True)
        self.assertEqual(args["matrixSeed"]["default"], STATIC_DEFAULT)
        self.assertNotIn("inheritsSeed", args["gain"])
        self.assertEqual(args["gain"]["default"], 1)

    def run_raw(self, name, *args, effects=None):
        """Run a tool without asserting success, returning the raw result."""
        return subprocess.run(
            ["node", str(TOOLS / name), str(effects or self.effects),
             *map(str, args)],
            capture_output=True, text=True, timeout=120, cwd=str(REPO),
            env=self.env,
        )

    def effect_dir(self, label, definitions):
        directory = self.root / ("effects-" + label)
        for definition in definitions:
            _write(directory, "synth/life.json", json.dumps(definition))
        return directory

    def resolved_for(self, out, name):
        """The seed argument as this tool reports it."""
        if name == "dump-graph.mjs":
            return out["passes"][0]["uniforms"]["matrixSeed"]
        return out["resolved"]["matrixSeed"]

    def test_each_program_inherits_its_own_seed(self):
        """Seeds must not leak between programs in a single invocation."""
        other = self.root / "program-other.dsl"
        other.write_text(PROGRAM.replace("seed %d" % SEED,
                                         "seed %d" % (SEED + 1)))
        expected = (SEED * 31 + 461) % 1000
        other_expected = ((SEED + 1) * 31 + 461) % 1000
        self.assertNotEqual(expected, other_expected)
        for name in ("dump-validate.mjs", "dump-expand.mjs",
                     "dump-graph.mjs"):
            result = self.run_raw(name, self.program, other)
            self.assertEqual(result.returncode, 0, result.stderr)
            dumped = json.loads(result.stdout)
            self.assertEqual(self.resolved_for(dumped[str(self.program)]["out"],
                                               name), expected, name)
            self.assertEqual(self.resolved_for(dumped[str(other)]["out"], name),
                             other_expected, name)

    def test_a_zero_seed_is_a_seed_and_not_the_static_default(self):
        """`seed 0` still resolves through the seed argument, not the default."""
        program = self.root / "program-zero.dsl"
        program.write_text("search synth, points, render\nseed 0\n"
                           "noise().life().write(o0)\nrender(o0)\n")
        expected = (0 * 31 + 461) % 1000
        self.assertNotEqual(expected, STATIC_DEFAULT)
        for name in ("dump-validate.mjs", "dump-expand.mjs",
                     "dump-graph.mjs"):
            result = self.run_raw(name, program)
            self.assertEqual(result.returncode, 0, result.stderr)
            out = json.loads(result.stdout)[str(program)]["out"]
            self.assertEqual(self.resolved_for(out, name), expected, name)

    def test_false_inherits_seed_is_not_forwarded(self):
        """An explicit false drops the field and keeps the static default.

        The tools forward the field conditionally, so a present-but-false
        flag must not be emitted as `inheritsSeed: false`.
        """
        definition = json.loads(json.dumps(EFFECT))
        definition["globals"]["matrixSeed"]["inheritsSeed"] = False
        effects = self.effect_dir("false-flag", [definition])
        registry = self.run_raw("dump-registry.mjs", effects=effects)
        self.assertEqual(registry.returncode, 0, registry.stderr)
        args = {a["name"]: a
                for a in json.loads(registry.stdout)["ops"]["synth.life"]["args"]}
        self.assertNotIn("inheritsSeed", args["matrixSeed"])
        self.assertEqual(args["matrixSeed"]["default"], STATIC_DEFAULT)
        for name in ("dump-validate.mjs", "dump-expand.mjs",
                     "dump-graph.mjs"):
            result = self.run_raw(name, self.program, effects=effects)
            self.assertEqual(result.returncode, 0, result.stderr)
            out = json.loads(result.stdout)[str(self.program)]["out"]
            self.assertEqual(self.resolved_for(out, name), STATIC_DEFAULT, name)

    def test_definition_without_globals_yields_no_arguments(self):
        """An effect with no globals resolves to nothing, not to an error."""
        definition = json.loads(json.dumps(EFFECT))
        definition["globals"] = {}
        effects = self.effect_dir("no-globals", [definition])
        registry = self.run_raw("dump-registry.mjs", effects=effects)
        self.assertEqual(registry.returncode, 0, registry.stderr)
        self.assertEqual(json.loads(registry.stdout)["ops"]["synth.life"]["args"],
                         [])
        for name in ("dump-validate.mjs", "dump-expand.mjs",
                     "dump-graph.mjs"):
            result = self.run_raw(name, self.program, effects=effects)
            self.assertEqual(result.returncode, 0, result.stderr)
            out = json.loads(result.stdout)[str(self.program)]["out"]
            resolved = (out["passes"][0]["uniforms"] if name == "dump-graph.mjs"
                        else out["resolved"])
            self.assertEqual(resolved, {}, name)

    def test_unreadable_program_is_reported_per_file(self):
        """A missing program fails its own entry without aborting the run."""
        missing = self.root / "does-not-exist.dsl"
        for name in ("dump-validate.mjs", "dump-expand.mjs",
                     "dump-graph.mjs"):
            result = self.run_raw(name, missing)
            self.assertEqual(result.returncode, 0, result.stderr)
            entry = json.loads(result.stdout)[str(missing)]
            self.assertIs(entry["ok"], False, name)
            self.assertIn("ENOENT", entry["error"], name)
            self.assertNotIn("out", entry, name)

    def test_malformed_definition_json_fails_loudly(self):
        """Broken JSON is a tool error, never a silently empty registry."""
        effects = self.root / "effects-malformed"
        _write(effects, "synth/life.json", "{not json\n")
        for name in ("dump-validate.mjs", "dump-expand.mjs",
                     "dump-graph.mjs", "dump-registry.mjs"):
            result = self.run_raw(name, self.program, effects=effects)
            self.assertNotEqual(result.returncode, 0, name)
            self.assertEqual(result.stdout, "", name)

    def test_non_object_definition_fails_loudly(self):
        """A JSON `null` definition is a tool error, not an empty dump."""
        effects = self.root / "effects-null"
        _write(effects, "synth/life.json", "null\n")
        for name in ("dump-validate.mjs", "dump-expand.mjs",
                     "dump-graph.mjs", "dump-registry.mjs"):
            result = self.run_raw(name, self.program, effects=effects)
            self.assertNotEqual(result.returncode, 0, name)
            self.assertEqual(result.stdout, "", name)

    def test_candidate_registry_projects_inherits_seed(self):
        """The GDScript registry builds the same op args the gate compares.

        parity/check_registry.mjs deep-compares this projection against the
        oracle, so the candidate must carry the field too. That gate needs a
        reference checkout and a Godot binary; this suite stays engine-free and
        checks the projection source directly.
        """
        source = (REPO / "godot" / "addons" / "noisemaker" / "compiler"
                  / "lang" / "effect_registry.gd").read_text()
        self.assertRegex(
            source,
            r'if spec\.get\("inheritsSeed"\) == true:\s*\n\s*arg\["inheritsSeed"\] = true',
        )


if __name__ == "__main__":
    unittest.main()
