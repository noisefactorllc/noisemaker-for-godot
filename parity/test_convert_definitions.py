#!/usr/bin/env python3
"""Engine-free regression tests for tools/convert-definitions.mjs pass projection."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]


class StoragePassProjectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="nm-convert-definitions-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.tool = self.root / "tools" / "convert-definitions.mjs"
        self.tool.parent.mkdir()
        shutil.copy2(REPO / "tools" / "convert-definitions.mjs", self.tool)
        self.reference = self.root / "reference"
        effects = self.reference / "shaders" / "effects"
        effects.mkdir(parents=True)
        (self.reference / "package.json").write_text('{"type":"module"}')
        manifest = {}
        for name in ("probe", "other"):
            effect = effects / "synth" / name
            effect.mkdir(parents=True)
            (effect / "definition.js").write_text(
                "export default " + json.dumps({
                    "namespace": "synth", "func": name,
                    "globals": {}, "passes": [],
                }) + ";\n"
            )
            manifest[f"synth/{name}"] = {"starter": True}
        (effects / "manifest.json").write_text(json.dumps(manifest))
        self.output = self.root / "godot" / "addons" / "noisemaker" / "effects"
        (self.output / "synth").mkdir(parents=True)
        self.env = {**os.environ, "NM_REFERENCE_ROOT": str(self.reference)}
        self.env.pop("NM_OUT_DIR", None)

    def run_converter(self, *args):
        return subprocess.run(
            ["node", str(self.tool), *args], env=self.env,
            capture_output=True, text=True,
        )

    def test_storage_pass_fields_and_output_shapes_survive_conversion(self):
        effect = self.reference / "shaders" / "effects" / "synth" / "probe" / "definition.js"
        effect.write_text("export default " + json.dumps({
            "namespace": "synth", "func": "probe", "globals": {},
            "passes": [
                {
                    "name": "compute", "program": "compute", "inputs": {},
                    "type": "compute", "entryPoint": "main",
                    "storageTextures": {"outputBuffer": "outputTex"},
                    "workgroups": [8, 8, 1],
                    "storageBuffers": {"scratch": "node_buf"},
                },
                {
                    "name": "hybrid", "program": "hybrid", "inputs": {},
                    "outputs": {"color": "hybridTex"},
                    "storageTextures": {"outputBuffer": "hybridBuf"},
                },
                {
                    "name": "plain", "program": "plain", "inputs": {},
                },
            ],
        }) + ";\n")

        result = self.run_converter("synth/probe")
        self.assertEqual(result.returncode, 0, result.stderr)
        passes = json.loads((self.output / "synth" / "probe.json").read_text())["passes"]
        compute, hybrid, plain = passes
        self.assertEqual(compute["storageTextures"], {"outputBuffer": "outputTex"})
        self.assertEqual(compute["workgroups"], [8, 8, 1])
        self.assertEqual(compute["storageBuffers"], {"scratch": "node_buf"})
        self.assertNotIn("outputs", compute)
        self.assertEqual(hybrid["outputs"], {"color": "hybridTex"})
        self.assertEqual(hybrid["storageTextures"], {"outputBuffer": "hybridBuf"})
        self.assertEqual(plain["outputs"], {})


if __name__ == "__main__":
    unittest.main()
