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
