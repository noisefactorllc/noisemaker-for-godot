#!/usr/bin/env python3
"""Engine-free tests that the definition converter validates before it writes.

The converter imports the reference effect validator from NM_REFERENCE_ROOT and
refuses to write any effect the validator rejects. These tests fixture a mirror
of that validator contract so the validation path is exercised without a
reference checkout, and pin the storage-pass shape that GAP-045 protects.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]

# Engine-free mirror of the reference validator contract that the converter
# consumes. It rejects the same shapes the reference rejects for the fields
# under test, so conversion exercises its validation path without a reference
# checkout.
VALIDATOR_SOURCE = '''export function validateEffectDefinition (def) {
  const errors = []
  if (!def || typeof def !== 'object' || Array.isArray(def)) {
    errors.push('Effect definition is null or undefined')
    return errors
  }
  if (typeof def.name !== 'string' || !def.name) {
    errors.push('Missing or invalid "name" property')
  }
  if (def.namespace !== undefined && (typeof def.namespace !== 'string' || !def.namespace)) {
    errors.push('"namespace" must be a non-empty string')
  }
  if (def.func !== undefined && (typeof def.func !== 'string' || !def.func)) {
    errors.push('"func" must be a non-empty string')
  }
  if (def.passes !== undefined) {
    if (!Array.isArray(def.passes)) {
      errors.push('"passes" must be an array')
    } else {
      for (const [index, pass] of def.passes.entries()) {
        const label = `Pass ${index}`
        if (!pass || typeof pass !== 'object' || Array.isArray(pass)) {
          errors.push(`${label}: must be an object`)
          continue
        }
        for (const key of Object.keys(pass)) {
          if (!PASS_KEYS.includes(key)) {
            errors.push(`${label}: unknown field '${key}'`)
          }
        }
        if (!pass.program || typeof pass.program !== 'string') {
          errors.push(`${label}: Missing "program" string`)
        }
        if (pass.name !== undefined && (typeof pass.name !== 'string' || !pass.name)) {
          errors.push(`${label}: "name" must be a non-empty string`)
        }
        if (pass.workgroups !== undefined) {
          if (!Array.isArray(pass.workgroups) || pass.workgroups.length < 1 || pass.workgroups.length > 3 ||
              !pass.workgroups.every(v => (Number.isInteger(v) && v >= 1) || (typeof v === 'string' && v))) {
            errors.push(`${label}: "workgroups" must be an array of 1-3 positive integers or uniform names`)
          }
        }
        if (pass.storageBuffers !== undefined &&
            (pass.storageBuffers === null || typeof pass.storageBuffers !== 'object' ||
             Array.isArray(pass.storageBuffers))) {
          errors.push(`${label}: "storageBuffers" must be an object`)
        }
        if (pass.storageTextures !== undefined) {
          if (pass.storageTextures === null || typeof pass.storageTextures !== 'object' ||
              Array.isArray(pass.storageTextures)) {
            errors.push(`${label}: "storageTextures" must be an object`)
          } else {
            for (const [binding, texRef] of Object.entries(pass.storageTextures)) {
              if (typeof texRef !== 'string' || !texRef) {
                errors.push(`${label}: storageTextures['${binding}'] must be a non-empty texture reference string`)
              }
            }
          }
        }
      }
    }
  }
  return errors
}

const PASS_KEYS = [
  'name', 'program', 'type', 'entryPoint', 'drawMode', 'drawBuffers',
  'count', 'countUniform', 'repeat', 'blend', 'workgroups',
  'storageBuffers', 'storageTextures', 'viewport', 'conditions',
  'defines', 'uniforms', 'inputs', 'outputs', 'clear', 'samplerTypes'
]
'''


class ConvertDefinitionsValidationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="nm-godot-converter-validation-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.tool = self.root / "tools" / "convert-definitions.mjs"
        self.tool.parent.mkdir()
        shutil.copy2(REPO / "tools" / "convert-definitions.mjs", self.tool)
        self.reference = self.root / "reference"
        effects = self.reference / "shaders" / "effects"
        effects.mkdir(parents=True)
        (self.reference / "package.json").write_text('{"type":"module"}')
        effect = effects / "synth" / "probe"
        effect.mkdir(parents=True)
        (effect / "definition.js").write_text(
            "export default " + json.dumps({
                "name": "probe", "namespace": "synth", "func": "probe",
                "globals": {}, "passes": [],
            }) + ";\n"
        )
        (effects / "manifest.json").write_text(json.dumps({"synth/probe": {"starter": True}}))
        validator_dir = self.reference / "shaders" / "src" / "runtime"
        validator_dir.mkdir(parents=True)
        (validator_dir / "effect-validator.js").write_text(VALIDATOR_SOURCE)
        self.output = self.root / "godot" / "addons" / "noisemaker" / "effects"
        (self.output / "synth").mkdir(parents=True)
        (self.output / "synth" / "probe.json").write_text('{"sentinel":true}\n')
        self.env = {**os.environ, "NM_REFERENCE_ROOT": str(self.reference)}
        self.env.pop("NM_OUT_DIR", None)

    def run_converter(self, *args):
        return subprocess.run(
            ["node", str(self.tool), *args], env=self.env,
            capture_output=True, text=True,
        )

    def write_definition(self, passes):
        effect = self.reference / "shaders" / "effects" / "synth" / "probe" / "definition.js"
        effect.write_text("export default " + json.dumps({
            "name": "probe", "namespace": "synth", "func": "probe",
            "globals": {}, "passes": passes,
        }) + ";\n")

    def test_validated_compute_pass_preserves_storage_fields_without_outputs(self):
        storage_pass = {
            "name": "compute", "program": "compute", "inputs": {},
            "type": "compute", "entryPoint": "main",
            "storageTextures": {"outputBuffer": "outputTex"},
            "workgroups": [8, 8, 1],
            "storageBuffers": {"scratch": "node_buf"},
        }

        # A pass shape the reference validator rejects must fail validation
        # before conversion; the converter then writes nothing. This proves
        # the validator runs before conversion.
        for label, bad_pass in (
            ("workgroups", dict(storage_pass, workgroups=[8, 0, 1])),
            ("storageTextures", dict(storage_pass, storageTextures={"outputBuffer": ""})),
            ("storageBuffers", dict(storage_pass, storageBuffers=["scratch"])),
        ):
            with self.subTest(label):
                self.write_definition([bad_pass])
                result = self.run_converter("synth/probe")
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertIn("validation failure", result.stderr)
                self.assertEqual(
                    json.loads((self.output / "synth" / "probe.json").read_text()),
                    {"sentinel": True},
                )

        # A validated storage pass survives regeneration without a synthesized
        # outputs object.
        self.write_definition([storage_pass])
        result = self.run_converter("synth/probe")
        self.assertEqual(result.returncode, 0, result.stderr)
        converted = json.loads((self.output / "synth" / "probe.json").read_text())
        self.assertEqual(converted["name"], "probe")
        converted_pass = converted["passes"][0]
        self.assertEqual(converted_pass["storageTextures"], {"outputBuffer": "outputTex"})
        self.assertEqual(converted_pass["workgroups"], [8, 8, 1])
        self.assertEqual(converted_pass["storageBuffers"], {"scratch": "node_buf"})
        self.assertNotIn("outputs", converted_pass)

        # An empty-but-present storageTextures object is a declared storage pass:
        # regeneration must keep it verbatim and still not synthesize outputs
        # (the "present" test is `!== undefined`, not truthiness).
        self.write_definition([dict(storage_pass, storageTextures={})])
        result = self.run_converter("synth/probe")
        self.assertEqual(result.returncode, 0, result.stderr)
        empty_pass = json.loads((self.output / "synth" / "probe.json").read_text())["passes"][0]
        self.assertEqual(empty_pass["storageTextures"], {})
        self.assertNotIn("outputs", empty_pass)

        # A pass that declares both outputs and storageTextures keeps outputs.
        self.write_definition([dict(storage_pass, outputs={"color": "outputTex"})])
        result = self.run_converter("synth/probe")
        self.assertEqual(result.returncode, 0, result.stderr)
        hybrid_pass = json.loads((self.output / "synth" / "probe.json").read_text())["passes"][0]
        self.assertEqual(hybrid_pass["outputs"], {"color": "outputTex"})
        self.assertEqual(hybrid_pass["storageTextures"], {"outputBuffer": "outputTex"})

    def test_converter_rejects_definition_missing_name(self):
        self.write_definition([])
        effect = self.reference / "shaders" / "effects" / "synth" / "probe" / "definition.js"
        text = effect.read_text()
        effect.write_text(text.replace('"name": "probe", ', '', 1))
        result = self.run_converter("synth/probe")
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn('Missing or invalid "name" property', result.stderr)
        self.assertEqual(
            json.loads((self.output / "synth" / "probe.json").read_text()),
            {"sentinel": True},
        )


if __name__ == "__main__":
    unittest.main()
