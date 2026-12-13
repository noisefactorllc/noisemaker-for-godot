#!/usr/bin/env python3
"""App-free regression tests for the shell parity gate contract."""

import os
import hashlib
import importlib.util
import json
import shlex
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]


def load_ledger_writer():
    spec = importlib.util.spec_from_file_location(
        "nm_godot_write_ledger", REPO / "parity" / "write-ledger.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class DefinitionConverterCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="nm-godot-converter-")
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
        (self.output / "synth" / "probe.json").write_text('{"sentinel":true}\n')
        self.env = {**os.environ, "NM_REFERENCE_ROOT": str(self.reference)}
        self.env.pop("NM_OUT_DIR", None)

    def tree_hash(self):
        digest = hashlib.sha256()
        for path in sorted(self.output.rglob("*")):
            if path.is_file():
                digest.update(path.relative_to(self.output).as_posix().encode() + b"\0")
                digest.update(path.read_bytes() + b"\0")
        return digest.hexdigest()

    def run_converter(self, *args):
        return subprocess.run(
            ["node", str(self.tool), *args], env=self.env,
            capture_output=True, text=True,
        )

    def test_unknown_flags_leave_default_effects_tree_unchanged(self):
        for args in (("--check",), ("-x",), ("--dry-run=false",),
                     ("synth/probe", "--check"), ("--dry-run", "--check")):
            with self.subTest(args=args):
                before = self.tree_hash()
                result = self.run_converter(*args)
                self.assertEqual(before, self.tree_hash(), result.stderr)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertIn(args[-1], result.stderr)

    def test_unknown_flag_rejected_before_reference_loading(self):
        self.env.pop("NM_REFERENCE_ROOT")
        before = self.tree_hash()
        result = self.run_converter("--check")
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("--check", result.stderr)
        self.assertEqual(before, self.tree_hash())

    def test_dry_run_preserves_effects_tree(self):
        before = self.tree_hash()
        result = self.run_converter("--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(before, self.tree_hash())
        self.assertIn("would write", result.stderr)

    def test_bare_sync_writes_default_effects_tree(self):
        result = self.run_converter()
        self.assertEqual(result.returncode, 0, result.stderr)
        for name in ("probe", "other"):
            definition = json.loads((self.output / "synth" / f"{name}.json").read_text())
            self.assertEqual(definition["func"], name)
            self.assertTrue(definition["starter"])

    def test_filter_writes_only_selected_effect(self):
        result = self.run_converter("synth/probe")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads((self.output / "synth" / "probe.json").read_text())["func"], "probe")
        self.assertFalse((self.output / "synth" / "other.json").exists())

    def test_compute_pass_preserves_storage_fields_without_outputs(self):
        effect = self.reference / "shaders" / "effects" / "synth" / "probe" / "definition.js"
        effect.write_text("export default " + json.dumps({
            "namespace": "synth", "func": "probe", "globals": {},
            "passes": [{
                "name": "compute", "program": "compute", "inputs": {},
                "type": "compute", "entryPoint": "main",
                "storageTextures": {"outputBuffer": "outputTex"},
                "workgroups": [8, 8, 1],
                "storageBuffers": {"scratch": "node_buf"},
            }],
        }) + ";\n")

        result = self.run_converter("synth/probe")
        self.assertEqual(result.returncode, 0, result.stderr)
        converted = json.loads((self.output / "synth" / "probe.json").read_text())
        converted_pass = converted["passes"][0]
        self.assertEqual(converted_pass["storageTextures"], {"outputBuffer": "outputTex"})
        self.assertEqual(converted_pass["workgroups"], [8, 8, 1])
        self.assertEqual(converted_pass["storageBuffers"], {"scratch": "node_buf"})
        self.assertNotIn("outputs", converted_pass)


class HarnessContractTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="nm-godot-harness-"))

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_refusal_requires_validation_failure_and_matching_codes(self):
        module = (REPO / "parity" / "legacy-route.mjs").as_uri()
        script = """
import assert from 'node:assert/strict'
import { assertReferenceRefusal, refusalCases, routeProgram } from %s
await assert.rejects(routeProgram('solid', '', ''), /refusal/)
const refusal = refusalCases().solid.current
const error = { code: 'ERR_COMPILATION_FAILED', diagnostics: [
  { code: 'S002', severity: 'warning' }, { code: 'S009', severity: 'error' }] }
assertReferenceRefusal('solid', refusal, error)
for (const other of [null, { ...error, code: 'ERR_PARSE' },
  { ...error, diagnostics: error.diagnostics.slice(1) },
  { ...error, diagnostics: error.diagnostics.map(d => ({ ...d, severity: 'warning' })) },
  { ...error, diagnostics: error.diagnostics.map(d => ({ ...d, severity: 'error' })) }]) {
  assert.throws(() => assertReferenceRefusal('solid', refusal, other), /solid/)
}
assert.throws(() => assertReferenceRefusal('solid', { ...refusal, stage: 'parse' }, error), /solid/)
""" % json.dumps(module)
        result = subprocess.run(["node", "--input-type=module", "-e", script],
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_legacy_reference_from_regular_files_fetches_into_a_private_repository(self):
        reference = self.tmp / "reference"
        (reference / "shaders/src").mkdir(parents=True)
        (reference / "shaders/effects").mkdir()
        (reference / "shaders/src/index.js").write_text("export {}\n")
        (reference / "shaders/effects/manifest.json").write_text('{"current":{}}\n')
        (reference / "package.json").write_text('{"type":"module"}\n')

        # Redirect the upstream URL to a local tree. No network or checkout is needed.
        upstream = self.tmp / "upstream"
        shutil.copytree(reference, upstream)
        (upstream / "shaders/effects/manifest.json").write_text('{"legacy":{}}\n')
        git = ["git", "-C", str(upstream)]
        subprocess.run(git + ["init", "-q", "-b", "main"], check=True)
        subprocess.run(git + ["add", "-A"], check=True)
        revision = subprocess.check_output(git + ["write-tree"], text=True).strip()
        module = (REPO / "parity/legacy-route.mjs").as_uri()
        script = f"""
import {{ legacyReferenceRoot }} from {json.dumps(module)}
console.log(legacyReferenceRoot(process.env.NM_REFERENCE_ROOT, {json.dumps(revision)}))
"""
        env = dict(os.environ, NM_REFERENCE_ROOT=str(reference), GIT_ALLOW_PROTOCOL="file",
                   GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0=f"url.{upstream.as_uri()}.insteadOf",
                   GIT_CONFIG_VALUE_0="https://github.com/noisefactorllc/noisemaker")
        env.pop("NM_LEGACY_REFERENCE_ROOT", None)
        root = self.tmp / f"reference.legacy-{revision}"
        for _ in range(2):
            result = subprocess.run(["node", "--input-type=module", "-e", script],
                                    env=env, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(Path(result.stdout.strip()), root)
            self.assertEqual((root / ".complete").read_text().strip(), revision)
            self.assertEqual((root / "shaders/effects/manifest.json").read_text(), '{"legacy":{}}\n')
            self.assertFalse((reference / ".git").exists())
            self.assertEqual((reference / "shaders/effects/manifest.json").read_text(), '{"current":{}}\n')
            env["GIT_ALLOW_PROTOCOL"] = ""  # A warm cache must work offline.
        self.assertEqual(set(self.tmp.iterdir()), {reference, upstream, root})

    def test_legacy_reference_tree_takes_only_the_paths_its_revision_has(self):
        # A 1.x revision predates shaders/shared; its tree must still extract,
        # and a revision without the effects store must fail by name.
        with tempfile.TemporaryDirectory(prefix="nm-godot-legacy-") as tmp:
            reference = Path(tmp) / "reference"
            (reference / "shaders" / "src").mkdir(parents=True)
            (reference / "shaders" / "effects").mkdir(parents=True)
            (reference / "shaders" / "src" / "index.js").write_text("export {}\n")
            (reference / "shaders" / "effects" / "manifest.json").write_text("{}\n")
            (reference / "package.json").write_text('{"type":"module"}\n')
            git = ["git", "-C", str(reference)]
            subprocess.run(["git", "init", "-q", "-b", "main", str(reference)], check=True)
            subprocess.run(git + ["add", "-A"], check=True)
            legacy = subprocess.run(git + ["write-tree"], check=True, capture_output=True, text=True).stdout.strip()
            (reference / "shaders" / "effects" / "manifest.json").unlink()
            (reference / "shaders" / "shared").mkdir()
            (reference / "shaders" / "shared" / "hash.glsl").write_text("// shared\n")
            subprocess.run(git + ["add", "-A"], check=True)
            broken = subprocess.run(git + ["write-tree"], check=True, capture_output=True, text=True).stdout.strip()
            module = (REPO / "parity" / "legacy-route.mjs").as_uri()
            script = f"""
import assert from 'node:assert/strict'
import {{ existsSync, readFileSync, rmSync, writeFileSync }} from 'node:fs'
import {{ join }} from 'node:path'
import {{ extractLegacyTree, legacyReferenceRoot }} from {json.dumps(module)}
delete process.env.NM_LEGACY_REFERENCE_ROOT
const reference = {json.dumps(str(reference))}
const revision = {json.dumps(legacy)}
const root = extractLegacyTree(reference, revision)
assert.equal(readFileSync(join(root, '.complete'), 'utf8').trim(), {json.dumps(legacy)})
assert.ok(existsSync(join(root, 'shaders', 'effects', 'manifest.json')))
assert.ok(existsSync(join(root, 'shaders', 'src', 'index.js')))
assert.ok(!existsSync(join(root, 'shaders', 'shared')))
const marker = join(root, '.complete')
const manifest = join(root, 'shaders', 'effects', 'manifest.json')
rmSync(manifest)
process.env.NM_LEGACY_REFERENCE_ROOT = root
assert.throws(() => legacyReferenceRoot(reference, revision), /Incomplete/)
delete process.env.NM_LEGACY_REFERENCE_ROOT
assert.ok(existsSync(join(extractLegacyTree(reference, revision), 'shaders', 'effects', 'manifest.json')))
writeFileSync(marker, 'wrong revision')
process.env.NM_LEGACY_REFERENCE_ROOT = root
assert.throws(() => legacyReferenceRoot(reference, revision), /wrong revision/)
delete process.env.NM_LEGACY_REFERENCE_ROOT
assert.equal(readFileSync(join(extractLegacyTree(reference, revision), '.complete'), 'utf8').trim(), revision)
rmSync(join(root, 'shaders'), {{ recursive: true }})
rmSync(join(root, 'package.json'))
const restored = extractLegacyTree(reference, revision)
assert.ok(existsSync(join(restored, 'shaders', 'src', 'index.js')))
assert.ok(existsSync(join(restored, 'package.json')))
assert.throws(() => extractLegacyTree(reference, {json.dumps(broken)}), /shaders\\/effects/)
assert.ok(!existsSync(join(reference + '.legacy-' + {json.dumps(broken)}, '.complete')))
"""
            # Simultaneous requests for the same cold cache must observe a complete tree.
            probe = f"""
import {{ extractLegacyTree }} from {json.dumps(module)}
import {{ readFileSync }} from 'node:fs'
import {{ join }} from 'node:path'
const root = extractLegacyTree({json.dumps(str(reference))}, {json.dumps(legacy)})
console.log(readFileSync(join(root, 'shaders/effects/manifest.json'), 'utf8').trim())
"""
            processes = [subprocess.Popen(
                ["node", "--input-type=module", "-e", probe],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
            for process in processes:
                stdout, stderr = process.communicate(timeout=15)
                self.assertEqual(process.returncode, 0, stderr)
                self.assertEqual(stdout.strip(), "{}")
            self.assertEqual(list(Path(tmp).glob("*.extract-*")), [])
            result = subprocess.run(
                ["node", "--input-type=module", "-e", script],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_reference_reset_waits_for_overlay_and_preserves_its_texture(self):
        module = (REPO / "parity" / "reference_reset.mjs").as_uri()
        script = f"""
import assert from 'node:assert/strict'
import {{ resetReferenceState }} from {json.dumps(module)}

let finishTrace
const trace = new Promise(resolve => {{ finishTrace = resolve }})
const textures = new Map([
  ['node_1_overlayTex', {{ handle: 'overlay', width: 2, height: 2, completed: false }}],
  ['global_o0_read', 'old-frame'],
  ['global_o0_write', 'old-frame']
])
const cleared = []
const surface = {{ read: 'swapped', write: 'swapped' }}
const gl = {{
  FRAMEBUFFER: 1, COLOR_ATTACHMENT0: 2, TEXTURE_2D: 3,
  FRAMEBUFFER_COMPLETE: 4, RGBA: 5, UNSIGNED_BYTE: 6,
  FRAMEBUFFER_BINDING: 7,
  createFramebuffer: () => 'temporary-fbo',
  bindFramebuffer: () => {{}},
  framebufferTexture2D: () => {{}},
  checkFramebufferStatus: () => 4,
  getParameter: () => null,
  readPixels: (x, y, width, height, format, type, pixels) => {{
    if (textures.get('node_1_overlayTex').completed) pixels[3] = 255
  }},
  deleteFramebuffer: () => {{}}
}}
const pipeline = {{
  backend: {{ gl, textures, clearTexture (id) {{ cleared.push(id); textures.set(id, 'clear') }} }},
  surfaces: new Map([['o0', surface]]),
  frameIndex: 12,
  lastTime: 0.8,
  whenAsyncInitsSettled: () => trace
}}
globalThis.window = {{ __noisemakerRenderingPipeline: pipeline, __nmAsyncInitErrors: [] }}
const reset = resetReferenceState(['node_1_overlayTex'])
await new Promise(resolve => setImmediate(resolve))
assert.deepEqual(cleared, [], 'reset cleared textures before the trace settled')
textures.get('node_1_overlayTex').completed = true
finishTrace()
const result = await reset
assert.equal(result.error, undefined)
assert.equal(result.textureCount, 2)
assert.equal(textures.get('node_1_overlayTex').completed, true)
assert.deepEqual(cleared, ['global_o0_read', 'global_o0_write'])
assert.deepEqual(surface, {{ read: 'global_o0_read', write: 'global_o0_write' }})
assert.equal(pipeline.frameIndex, 0)
assert.equal(pipeline.lastTime, 0)
delete pipeline.whenAsyncInitsSettled
cleared.length = 0
const missingWait = await resetReferenceState(['node_1_overlayTex'])
assert.match(missingWait.error, /cannot wait for async overlays/)
assert.deepEqual(cleared, [], 'missing wait API must fail before clearing textures')
pipeline.whenAsyncInitsSettled = async () => {{}}
textures.get('node_1_overlayTex').completed = false
const blankOverlay = await resetReferenceState(['node_1_overlayTex'])
assert.match(blankOverlay.error, /blank async overlay/)
assert.deepEqual(cleared, [], 'blank overlay must fail before clearing textures')
textures.get('node_1_overlayTex').completed = true
window.__nmAsyncInitErrors.push('[Pipeline] asyncInit error for node_1: trace failed')
const partialOverlay = await resetReferenceState(['node_1_overlayTex'])
assert.match(partialOverlay.error, /async overlay failed/)
assert.deepEqual(cleared, [], 'failed partial overlay must not be accepted')
"""
        result = subprocess.run(
            ["node", "--input-type=module", "-e", script],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_mint_never_installs_into_a_host_provisioned_browser_cache(self):
        source = (REPO / "parity" / "export-and-render.mjs").read_text()
        ensure = source[source.index("const ensureChromiumBuild = () => {"):source.index("ensureChromiumBuild()")]

        # The skip precedes the installer, and any install that runs is bounded.
        self.assertLess(
            ensure.index("if (process.env.PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD === '1') return"),
            ensure.index("'install', 'chromium'"),
        )
        self.assertIn("timeout: BROWSER_INSTALL_TIMEOUT_MS", ensure)
        self.assertRegex(source, r"\nconst BROWSER_INSTALL_TIMEOUT_MS = [1-9][0-9]*\n")

    def test_exporter_waits_for_settled_graph_and_resets_full_pipeline_state(self):
        source = (REPO / "parity" / "export-and-render.mjs").read_text()

        self.assertIn("p.graph.id !== base && p.isCompiling === false", source)
        self.assertIn("}, baselineId, { timeout: STATUS_TIMEOUT })", source)
        self.assertIn("page.evaluate(resetReferenceState, overlayTextureIds)", source)
        # The reference draws fibers, scratches and strayHair in their shaders; the
        # text canvas is the one external overlay the state reset keeps.
        self.assertIn("pass.func === 'text' && pass.inputs?.textTex", source)
        self.assertLess(
            source.index("if (window.__noisemakerSetPausedTime)"),
            source.index("page.evaluate(resetReferenceState, overlayTextureIds)"),
        )

    def test_ledger_reports_3d_effect_namespaces_and_explicit_modes(self):
        writer = load_ledger_writer()

        self.assertEqual(
            ("filter3d/flow3d", "default"),
            writer.effect_metadata(REPO, "filter3dFlow3d"),
        )
        self.assertEqual(
            ("filter3d/palette3d", "index: palette.vaporwave"),
            writer.effect_metadata(REPO, "filter3dPalette3d"),
        )
        self.assertEqual(
            ("synth3d/cell3d", "volumeSize: x64"),
            writer.effect_metadata(REPO, "synth3dCell3d"),
        )

    def test_ledger_ignores_nested_argument_helpers_and_preserves_initial_2d_behavior(self):
        writer = load_ledger_writer()

        self.assertEqual(
            ("filter/lighting", "normalStrength: 2, heightMap: read(o0)"),
            writer.effect_metadata(REPO, "lightingHeightMap"),
        )
        self.assertEqual(
            (
                "filter/parallax",
                "direction: vec3(0.8, 0.3, 1), pivot: 0.3, heightMap: read(o0)",
            ),
            writer.effect_metadata(REPO, "parallaxHeightMap"),
        )
        self.assertEqual(
            (
                "filter/plasticWrap",
                "highlight: 80, detail: 60, lightDirection: vec3(0.2, -0.4, 0.8)",
            ),
            writer.effect_metadata(REPO, "plasticWrapDirected"),
        )
        self.assertEqual((None, "default"), writer.effect_metadata(REPO, "noise"))
        self.assertEqual((None, "default"), writer.effect_metadata(REPO, "cnd_noise3d"))

    def _definition_gate_fixture(self):
        parity = self.tmp / "parity"
        parity.mkdir()
        shutil.copy2(REPO / "parity" / "check_definitions.mjs", parity / "check_definitions.mjs")
        effects = self.tmp / "godot" / "addons" / "noisemaker" / "effects"
        effects.mkdir(parents=True)
        tools = self.tmp / "tools"
        tools.mkdir()
        (tools / "convert-definitions.mjs").write_text("// synthetic no-op converter\n")
        reference = self.tmp / "reference"
        (reference / "shaders" / "effects").mkdir(parents=True)
        return parity / "check_definitions.mjs", effects, reference

    def test_definition_gate_rejects_reference_side_effect_deletion(self):
        gate, effects, reference = self._definition_gate_fixture()
        stale = effects / "filter" / "stale.json"
        stale.parent.mkdir()
        stale.write_text("{}\n")

        result = subprocess.run(
            ["node", str(gate)],
            env={**os.environ, "NM_REFERENCE_ROOT": str(reference)},
            capture_output=True,
            text=True,
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("STALE in repo (reference dropped/renamed it): filter/stale.json", result.stdout)

    def test_definition_gate_rejects_vacuous_empty_trees(self):
        gate, _effects, reference = self._definition_gate_fixture()

        result = subprocess.run(
            ["node", str(gate)],
            env={**os.environ, "NM_REFERENCE_ROOT": str(reference)},
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("refusing a vacuous pass", result.stderr)

    def test_sweep_exits_nonzero_when_a_case_fails(self):
        parity = self.tmp / "parity"
        (parity / "programs").mkdir(parents=True)
        (parity / "out").mkdir()
        shutil.copy2(REPO / "parity" / "sweep.sh", parity / "sweep.sh")
        ledger_writer = REPO / "parity" / "write-ledger.py"
        if ledger_writer.exists():
            shutil.copy2(ledger_writer, parity / "write-ledger.py")
        shutil.copy2(REPO / "parity" / "make-batch-manifest.py", parity / "make-batch-manifest.py")
        (parity / "programs" / "forcedFailure.dsl").write_text(
            "noise().chrome().write(o0)\n"
        )
        (parity / "out" / "forcedFailure.golden.png").touch()
        runner = parity / "run.sh"
        runner.write_text(
            "#!/usr/bin/env bash\n"
            "echo '[FAIL] forcedFailure: injected comparator failure'\n"
            "exit 1\n"
        )
        runner.chmod(0o755)

        result = subprocess.run(
            ["bash", str(parity / "sweep.sh")],
            env={**os.environ, "LEDGER_PATH": "parity/ledger.json", "GODOT": "/bin/false"},
            capture_output=True,
            text=True,
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("FAILED: forcedFailure", result.stdout)
        ledger = json.loads((parity / "ledger.json").read_text())
        self.assertEqual(ledger[0]["program"], "forcedFailure")
        self.assertEqual(ledger[0]["verdict"], "FAIL")
        self.assertFalse(ledger[0]["passed"])
        self.assertIn("comparison", ledger[0]["policy"]["reason"])

    def test_sweep_writes_the_committed_ledger_only_on_the_qualified_host(self):
        parity = self.tmp / "parity"
        (parity / "programs").mkdir(parents=True)
        (parity / "out").mkdir()
        for helper in ("sweep.sh", "write-ledger.py", "make-batch-manifest.py"):
            shutil.copy2(REPO / "parity" / helper, parity / helper)
        (parity / "programs" / "missingGolden.dsl").write_text("noise().write(o0)\n")
        env = {k: v for k, v in os.environ.items() if k != "LEDGER_PATH"}

        result = subprocess.run(
            ["bash", str(parity / "sweep.sh")],
            env={**env, "GODOT": "/bin/false", "SKIP_RENDER": "1"},
            capture_output=True,
            text=True,
        )

        uname = subprocess.run(["uname", "-s", "-m"], capture_output=True, text=True).stdout.split()
        host_ledgers = list((parity / "out").glob("ledger.*.json"))
        if uname == ["Darwin", "arm64"]:
            self.assertTrue((parity / "ledger.json").exists(), result.stdout)
            self.assertEqual(host_ledgers, [])
        else:
            self.assertFalse((parity / "ledger.json").exists(), result.stdout)
            self.assertEqual(len(host_ledgers), 1, result.stdout + result.stderr)
            self.assertIn("unqualified host", result.stderr)

    def test_sweep_counts_a_required_dsl_with_no_golden_as_failure(self):
        parity = self.tmp / "parity"
        (parity / "programs").mkdir(parents=True)
        (parity / "out").mkdir()
        for helper in ("sweep.sh", "write-ledger.py", "make-batch-manifest.py"):
            shutil.copy2(REPO / "parity" / helper, parity / helper)
        (parity / "programs" / "missingGolden.dsl").write_text(
            "noise().chrome().write(o0)\n"
        )

        result = subprocess.run(
            ["bash", str(parity / "sweep.sh")],
            env={**os.environ, "LEDGER_PATH": "parity/ledger.json", "GODOT": "/bin/false", "SKIP_RENDER": "1"},
            capture_output=True,
            text=True,
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("no golden", result.stdout.lower())
        ledger = json.loads((parity / "ledger.json").read_text())
        self.assertEqual(ledger[0]["program"], "missingGolden")
        self.assertEqual(ledger[0]["verdict"], "FAIL")

    def test_ledger_records_chaos_as_distinct_from_policy_skip(self):
        parity = self.tmp / "parity"
        (parity / "programs").mkdir(parents=True)
        (parity / "out").mkdir()
        shutil.copy2(REPO / "parity" / "write-ledger.py", parity / "write-ledger.py")
        (parity / "programs" / "reactionDiffusion.dsl").write_text(
            "noise().reactionDiffusion().write(o0)\n"
        )
        results = self.tmp / "results.tsv"
        results.write_text(
            "reactionDiffusion\tCHAOS\t255\t0\tcontinuous solver non-determinism\n"
        )

        result = subprocess.run([
            "python3", str(parity / "write-ledger.py"),
            "--root", str(self.tmp), "--results", str(results),
            "--output", "parity/ledger.json",
        ], capture_output=True, text=True)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        ledger = json.loads((parity / "ledger.json").read_text())
        self.assertEqual(ledger[0]["verdict"], "CHAOS")
        self.assertFalse(ledger[0]["passed"])
        self.assertTrue(ledger[0]["skipped"])
        self.assertIn("non-determinism", ledger[0]["policy"]["reason"])

    def test_ledger_marks_only_explicit_bounded_exceptions_near(self):
        parity = self.tmp / "parity"
        (parity / "out").mkdir(parents=True)
        shutil.copy2(REPO / "parity" / "write-ledger.py", parity / "write-ledger.py")
        (parity / "out" / "edge.report.json").write_text(json.dumps({
            "name": "edge",
            "passed": True,
            "max_abs_diff": 3,
            "mean_abs_diff": 0.01,
            "ssim": 0.999,
            "tolerance": 8,
            "ssim_min": 0.98,
        }))
        results = self.tmp / "results.tsv"
        results.write_text(
            "edge\tAUTO\t8\t0.98\ttexture-coordinate boundary tie\n"
        )

        subprocess.run([
            "python3", str(parity / "write-ledger.py"),
            "--root", str(self.tmp), "--results", str(results),
            "--output", "parity/ledger.json",
        ], check=True)

        row = json.loads((parity / "ledger.json").read_text())[0]
        self.assertEqual(row["verdict"], "NEAR")
        self.assertTrue(row["passed"])
        self.assertFalse(row["skipped"])
        self.assertEqual(row["policy"]["tolerance"], 8)
        self.assertEqual(row["policy"]["strict_tolerance"], 2.001)

    def test_ledger_records_timed_sample_evidence_instead_of_nonexistent_single_frame(self):
        parity = self.tmp / "parity"
        (parity / "out").mkdir(parents=True)
        (parity / "programs").mkdir()
        shutil.copy2(REPO / "parity" / "write-ledger.py", parity / "write-ledger.py")
        (parity / "programs" / "temporalAberration.dsl").write_text(
            "noise().temporalAberration().write(o0)\n"
        )
        for second, diff in ((10, 1), (20, 2), (30, 1)):
            (parity / "out" / f"temporalAberration.golden.t{second}.png").touch()
            (parity / "out" / f"temporalAberration.candidate.t{second}.png").touch()
            (parity / "out" / f"temporalAberration.report.t{second}.json").write_text(json.dumps({
                "name": f"temporalAberration_t{second}",
                "passed": True,
                "max_abs_diff": diff,
                "mean_abs_diff": 0.1,
                "ssim": 0.9999,
                "tolerance": 2.001,
                "ssim_min": 0.98,
            }))
        results = self.tmp / "timed-results.tsv"
        results.write_text(
            "temporalAberration\tTIMED\t2.001\t0.98\ttimed delay-line samples passed\n"
        )

        subprocess.run([
            "python3", str(parity / "write-ledger.py"),
            "--root", str(self.tmp), "--results", str(results),
            "--output", "parity/ledger.json",
        ], check=True)

        row = json.loads((parity / "ledger.json").read_text())[0]
        self.assertEqual(row["verdict"], "PASS")
        self.assertEqual(row["max_abs_diff"], 2)
        self.assertEqual(len(row["samples"]), 3)
        self.assertIsInstance(row["golden"], list)
        self.assertTrue(all(Path(self.tmp / path).exists() for path in row["golden"]))

    def test_sweep_routes_navier_stokes_through_six_timed_samples(self):
        parity = self.tmp / "parity"
        (parity / "out").mkdir(parents=True)
        (parity / "programs").mkdir()
        for helper in ("sweep.sh", "write-ledger.py", "make-batch-manifest.py"):
            shutil.copy2(REPO / "parity" / helper, parity / helper)
        (parity / "programs" / "navierStokes.dsl").write_text(
            "noise().navierStokes().write(o0)\n"
        )
        for second in (5, 10, 15, 20, 25, 30):
            (parity / "out" / f"navierStokes.golden.t{second}.png").touch()
            (parity / "out" / f"navierStokes.candidate.t{second}.png").touch()
            (parity / "out" / f"navierStokes.report.t{second}.json").write_text(json.dumps({
                "name": f"navierStokes_t{second}",
                "passed": True,
                "max_abs_diff": 8,
                "mean_abs_diff": 0.1,
                "ssim": 0.9999,
                "tolerance": 10.001,
                "ssim_min": 0.999,
            }))
        runner = parity / "run_samples.sh"
        runner.write_text(
            "#!/usr/bin/env bash\n"
            "echo '=== SAMPLES: navierStokes 6/6 pass (tol=10.001 ssim>=0.999) ==='\n"
        )
        runner.chmod(0o755)

        result = subprocess.run(
            ["bash", str(parity / "sweep.sh")],
            env={**os.environ, "LEDGER_PATH": "parity/ledger.json", "GODOT": "/bin/false", "SKIP_RENDER": "1"},
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        row = json.loads((parity / "ledger.json").read_text())[0]
        self.assertEqual(row["program"], "navierStokes")
        self.assertEqual(row["verdict"], "NEAR")
        self.assertEqual(len(row["samples"]), 6)

    def test_one_batch_manifest_renders_both_timed_effects_and_clears_stale_samples(self):
        parity = self.tmp / "parity"
        (parity / "programs").mkdir(parents=True)
        (parity / "out").mkdir()
        manifest_builder = parity / "make-batch-manifest.py"
        shutil.copy2(REPO / "parity" / "make-batch-manifest.py", manifest_builder)
        for name in ("temporalAberration", "navierStokes"):
            (parity / "programs" / f"{name}.dsl").write_text(
                f"noise().{name}().write(o0)\n"
            )
            (parity / "out" / f"{name}.candidate.t5.png").touch()
            (parity / "out" / f"{name}.candidate.t30.png").touch()
        manifest_path = self.tmp / "batch.json"

        result = subprocess.run([
            "python3", str(manifest_builder), "--root", str(self.tmp),
            "--output", str(manifest_path), "--size", "256",
        ], capture_output=True, text=True)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        entries = {entry["name"]: entry for entry in json.loads(manifest_path.read_text())["entries"]}
        self.assertEqual(set(entries), {"temporalAberration", "navierStokes"})
        self.assertEqual(entries["temporalAberration"]["run_seconds"], 30)
        self.assertEqual(entries["temporalAberration"]["sample_every"], 10)
        self.assertEqual(entries["navierStokes"]["run_seconds"], 30)
        self.assertEqual(entries["navierStokes"]["sample_every"], 5)
        self.assertEqual(list((parity / "out").glob("*.candidate.t*.png")), [])

    def test_ledger_rejects_timed_report_with_mismatched_policy(self):
        parity = self.tmp / "parity"
        (parity / "out").mkdir(parents=True)
        (parity / "programs").mkdir()
        shutil.copy2(REPO / "parity" / "write-ledger.py", parity / "write-ledger.py")
        (parity / "programs" / "navierStokes.dsl").write_text(
            "noise().navierStokes().write(o0)\n"
        )
        (parity / "out" / "navierStokes.golden.t5.png").touch()
        (parity / "out" / "navierStokes.candidate.t5.png").touch()
        (parity / "out" / "navierStokes.report.t5.json").write_text(json.dumps({
            "name": "navierStokes_t5",
            "passed": True,
            "max_abs_diff": 7,
            "mean_abs_diff": 0.1,
            "ssim": 0.9999,
            "tolerance": 255,
            "ssim_min": 0,
        }))
        results = self.tmp / "timed-results.tsv"
        results.write_text(
            "navierStokes\tTIMED\t10.001\t0.999\ttimed fluid samples passed\n"
        )

        result = subprocess.run([
            "python3", str(parity / "write-ledger.py"),
            "--root", str(self.tmp), "--results", str(results),
            "--output", "parity/ledger.json",
        ], capture_output=True, text=True)

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        row = json.loads((parity / "ledger.json").read_text())[0]
        self.assertEqual(row["verdict"], "FAIL")

    def test_ledger_mode_comes_from_explicit_effect_arguments(self):
        parity = self.tmp / "parity"
        (parity / "out").mkdir(parents=True)
        (parity / "programs").mkdir()
        shutil.copy2(REPO / "parity" / "write-ledger.py", parity / "write-ledger.py")
        program = "ditherReferenceErrorDiffusion"
        (parity / "programs" / f"{program}.dsl").write_text(
            "noise().dither(type: errorDiffusion).write(o0)\n"
        )
        (parity / "out" / f"{program}.report.json").write_text(json.dumps({
            "name": program,
            "passed": True,
            "max_abs_diff": 1,
            "mean_abs_diff": 0.1,
            "ssim": 0.9999,
            "tolerance": 2.001,
            "ssim_min": 0.98,
        }))
        results = self.tmp / "mode-results.tsv"
        results.write_text(
            f"{program}\tAUTO\t2.001\t0.98\tstrict comparison\n"
        )

        subprocess.run([
            "python3", str(parity / "write-ledger.py"),
            "--root", str(self.tmp), "--results", str(results),
            "--output", "parity/ledger.json",
        ], check=True)

        row = json.loads((parity / "ledger.json").read_text())[0]
        self.assertEqual(row["effect"], "filter/dither")
        self.assertEqual(row["mode"], "type: errorDiffusion")

    def test_sweep_renders_multiple_cases_in_one_godot_launch(self):
        parity = self.tmp / "parity"
        (parity / "programs").mkdir(parents=True)
        (parity / "out").mkdir()
        for helper in ("sweep.sh", "write-ledger.py"):
            shutil.copy2(REPO / "parity" / helper, parity / helper)
        manifest_builder = REPO / "parity" / "make-batch-manifest.py"
        if manifest_builder.exists():
            shutil.copy2(manifest_builder, parity / "make-batch-manifest.py")
        for name in ("chrome", "stamp"):
            (parity / "programs" / f"{name}.dsl").write_text(
                f"noise().{name}().write(o0)\n"
            )
            (parity / "out" / f"{name}.golden.png").touch()
            (parity / "out" / f"{name}.graph.json").write_text("{}")

        runner = parity / "run.sh"
        runner.write_text(
            "#!/usr/bin/env bash\n"
            "name=$1\n"
            "printf '%s\\n' \"{\\\"name\\\":\\\"$name\\\",\\\"passed\\\":true,\\\"max_abs_diff\\\":0,\\\"mean_abs_diff\\\":0,\\\"ssim\\\":1,\\\"tolerance\\\":$2,\\\"ssim_min\\\":$3}\" > \"$(dirname \"$0\")/out/$name.report.json\"\n"
            "echo \"[PASS] $name: synthetic batch candidate\"\n"
        )
        runner.chmod(0o755)
        renderer = self.tmp / "fake-godot"
        renderer.write_text(
            "#!/usr/bin/env bash\n"
            f"printf 'launch\\n' >> '{self.tmp / 'launches'}'\n"
            "manifest=''\n"
            "while [ $# -gt 0 ]; do\n"
            "  if [ \"$1\" = --batch-manifest ]; then manifest=$2; shift 2; else shift; fi\n"
            "done\n"
            "python3 -c 'import json,pathlib,sys; [pathlib.Path(e[\"out\"]).touch() for e in json.load(open(sys.argv[1]))[\"entries\"]]' \"$manifest\"\n"
        )
        renderer.chmod(0o755)

        result = subprocess.run(
            ["bash", str(parity / "sweep.sh")],
            env={**os.environ, "LEDGER_PATH": "parity/ledger.json", "GODOT": str(renderer)},
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.tmp / "launches").read_text().splitlines(), ["launch"])
        ledger = json.loads((parity / "ledger.json").read_text())
        self.assertEqual({row["program"] for row in ledger}, {"chrome", "stamp"})
        self.assertTrue(all(row["verdict"] == "PASS" for row in ledger))

    def test_compare_only_sweep_does_not_launch_godot(self):
        parity = self.tmp / "parity"
        (parity / "programs").mkdir(parents=True)
        (parity / "out").mkdir()
        for helper in ("sweep.sh", "write-ledger.py", "make-batch-manifest.py"):
            shutil.copy2(REPO / "parity" / helper, parity / helper)
        (parity / "programs" / "chrome.dsl").write_text("noise().chrome().write(o0)\n")
        (parity / "out" / "chrome.golden.png").touch()
        runner = parity / "run.sh"
        runner.write_text(
            "#!/usr/bin/env bash\n"
            "printf '%s\\n' \"{\\\"name\\\":\\\"$1\\\",\\\"passed\\\":true,\\\"max_abs_diff\\\":0,\\\"mean_abs_diff\\\":0,\\\"ssim\\\":1,\\\"tolerance\\\":$2,\\\"ssim_min\\\":$3}\" > \"$(dirname \"$0\")/out/$1.report.json\"\n"
            "echo '[PASS] compare-only candidate'\n"
        )
        runner.chmod(0o755)

        result = subprocess.run(
            ["bash", str(parity / "sweep.sh")],
            env={**os.environ, "LEDGER_PATH": "parity/ledger.json", "GODOT": "/bin/false", "SKIP_RENDER": "1"},
            capture_output=True,
            text=True,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        ledger = json.loads((parity / "ledger.json").read_text())
        self.assertEqual(ledger[0]["verdict"], "PASS")

    def test_sweep_rejects_normal_child_nonzero_even_with_pass_report(self):
        parity = self.tmp / "parity"
        (parity / "programs").mkdir(parents=True)
        (parity / "out").mkdir()
        for helper in ("sweep.sh", "write-ledger.py", "make-batch-manifest.py"):
            shutil.copy2(REPO / "parity" / helper, parity / helper)
        (parity / "programs" / "chrome.dsl").write_text("noise().chrome().write(o0)\n")
        (parity / "out" / "chrome.golden.png").touch()
        runner = parity / "run.sh"
        runner.write_text(
            "#!/usr/bin/env bash\n"
            "printf '%s\\n' '{\"name\":\"chrome\",\"passed\":true,\"max_abs_diff\":0,\"mean_abs_diff\":0,\"ssim\":1,\"tolerance\":32.001,\"ssim_min\":0.999}' > \"$(dirname \"$0\")/out/chrome.report.json\"\n"
            "echo '[PASS] chrome: forged status line'\n"
            "exit 7\n"
        )
        runner.chmod(0o755)

        result = subprocess.run(
            ["bash", str(parity / "sweep.sh")],
            env={**os.environ, "LEDGER_PATH": "parity/ledger.json", "GODOT": "/bin/false", "SKIP_RENDER": "1"},
            capture_output=True,
            text=True,
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads((parity / "ledger.json").read_text())[0]["verdict"], "FAIL")

    def test_sweep_rejects_timed_child_nonzero_even_with_pass_summary(self):
        parity = self.tmp / "parity"
        (parity / "programs").mkdir(parents=True)
        (parity / "out").mkdir()
        for helper in ("sweep.sh", "write-ledger.py", "make-batch-manifest.py"):
            shutil.copy2(REPO / "parity" / helper, parity / helper)
        name = "temporalAberration"
        (parity / "programs" / f"{name}.dsl").write_text(
            "noise().temporalAberration().write(o0)\n"
        )
        for second in (10, 20, 30):
            (parity / "out" / f"{name}.golden.t{second}.png").touch()
            (parity / "out" / f"{name}.candidate.t{second}.png").touch()
            (parity / "out" / f"{name}.report.t{second}.json").write_text(json.dumps({
                "name": f"{name}_t{second}",
                "passed": True,
                "max_abs_diff": 1,
                "mean_abs_diff": 0.1,
                "ssim": 0.9999,
                "tolerance": 2.001,
                "ssim_min": 0.98,
            }))
        runner = parity / "run_samples.sh"
        runner.write_text(
            "#!/usr/bin/env bash\n"
            "echo '=== SAMPLES: temporalAberration 3/3 pass (tol=2.001 ssim>=0.98) ==='\n"
            "exit 7\n"
        )
        runner.chmod(0o755)

        result = subprocess.run(
            ["bash", str(parity / "sweep.sh")],
            env={**os.environ, "LEDGER_PATH": "parity/ledger.json", "GODOT": "/bin/false", "SKIP_RENDER": "1"},
            capture_output=True,
            text=True,
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads((parity / "ledger.json").read_text())[0]["verdict"], "FAIL")

    def test_ledger_rejects_duplicate_program_row(self):
        parity = self.tmp / "parity"
        (parity / "out").mkdir(parents=True)
        (parity / "programs").mkdir()
        shutil.copy2(REPO / "parity" / "write-ledger.py", parity / "write-ledger.py")
        (parity / "programs" / "chrome.dsl").write_text("noise().chrome().write(o0)\n")
        (parity / "out" / "chrome.report.json").write_text(json.dumps({
            "name": "chrome",
            "passed": True,
            "max_abs_diff": 0,
            "mean_abs_diff": 0,
            "ssim": 1,
            "tolerance": 2.001,
            "ssim_min": 0.98,
        }))
        results = self.tmp / "results.tsv"
        results.write_text(
            "chrome\tAUTO\t2.001\t0.98\tstrict comparison\n"
            "chrome\tAUTO\t2.001\t0.98\tstrict comparison\n"
        )

        result = subprocess.run([
            "python3", str(parity / "write-ledger.py"),
            "--root", str(self.tmp), "--results", str(results),
            "--output", "parity/ledger.json",
        ], capture_output=True, text=True)

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("UNIVERSE MISMATCH", result.stdout)
        self.assertIn("chrome", result.stdout)

    def _shim_path_without_xvfb(self, system="Linux"):
        """A PATH directory holding every host executable except xvfb-run
        and Xvfb, so a test can reach the no-wrapper branch of run.sh's
        window-session guard on hosts that ship xvfb-run."""
        shim = self.tmp / "shim-path"
        shim.mkdir(exist_ok=True)
        for element in os.environ.get("PATH", "").split(os.pathsep):
            if not element or not os.path.isdir(element):
                continue
            for name in os.listdir(element):
                if name in ("xvfb-run", "Xvfb", "uname"):
                    continue
                if (shim / name).exists():
                    continue
                target = os.path.join(element, name)
                if os.path.isfile(target) and os.access(target, os.X_OK):
                    try:
                        launcher = shim / name
                        launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(target)} "$@"\n')
                        launcher.chmod(0o755)
                    except OSError:
                        pass
        uname = shim / "uname"
        uname.write_text(f'#!/bin/sh\nprintf "%s\\n" {shlex.quote(system)}\n')
        uname.chmod(0o755)
        return str(shim)

    def _run_with_fake_renderer(self, renderer_exit):
        parity = self.tmp / "parity"
        (parity / "out").mkdir(parents=True)
        (parity / ".venv" / "bin").mkdir(parents=True)
        shutil.copy2(REPO / "parity" / "run.sh", parity / "run.sh")
        shutil.copy2(REPO / "parity" / "ensure_compare_python.sh", parity / "ensure_compare_python.sh")
        for suffix in ("graph.json", "golden.png", "candidate.png"):
            (parity / "out" / f"chrome.{suffix}").touch()
        (parity / "compare.py").write_text("# comparator stub\n")
        python = parity / ".venv" / "bin" / "python"
        python.write_text(
            "#!/usr/bin/env bash\n"
            "if [ -f \"$3\" ]; then echo '[PASS] stale candidate'; exit 0; fi\n"
            "echo '[FAIL] candidate missing'; exit 1\n"
        )
        python.chmod(0o755)
        renderer = self.tmp / "fake-godot"
        renderer.write_text(f"#!/usr/bin/env bash\nexit {renderer_exit}\n")
        renderer.chmod(0o755)

        return subprocess.run(
            ["bash", str(parity / "run.sh"), "chrome", "0", "0.999"],
            env={**os.environ, "GODOT": str(renderer)},
            capture_output=True,
            text=True,
        )

    def test_runner_rejects_stale_candidate_when_renderer_fails(self):
        result = self._run_with_fake_renderer(1)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_gate_render_without_window_session_fails_named_before_launch(self):
        """On Linux a gate-driven render (NM_RENDER_BOUND_MS set) with no
        window session and no xvfb-run on PATH cannot render: the engine
        launch opens a real window and would stall on a display-less runner
        until the harness kills it as a bare command_timeout. The guard must
        fail named before any launch."""
        parity = self.tmp / "parity"
        (parity / "out").mkdir(parents=True)
        shutil.copy2(REPO / "parity" / "run.sh", parity / "run.sh")
        shutil.copy2(REPO / "parity" / "ensure_compare_python.sh",
                     parity / "ensure_compare_python.sh")
        for suffix in ("graph.json", "golden.png"):
            (parity / "out" / f"chrome.{suffix}").touch()
        renderer = self.tmp / "fake-godot"
        renderer.write_text(
            "#!/usr/bin/env bash\n"
            f"touch '{self.tmp / 'launched'}'\n"
            "exit 0\n"
        )
        renderer.chmod(0o755)
        env = {k: v for k, v in os.environ.items()
               if k not in ("DISPLAY", "WAYLAND_DISPLAY", "NM_WINDOW_CMD")}
        env["PATH"] = self._shim_path_without_xvfb()
        env["GODOT"] = str(renderer)
        env["NM_RENDER_BOUND_MS"] = "1000"

        result = subprocess.run(
            ["bash", str(parity / "run.sh"), "chrome", "0", "0.999"],
            env=env, capture_output=True, text=True,
        )

        self.assertEqual(result.returncode, 124, result.stdout + result.stderr)
        self.assertIn("no window session", result.stdout)
        self.assertFalse((self.tmp / "launched").exists(),
                         "the guard must fail before any engine launch")

    def test_gate_render_without_window_session_launches_under_xvfb(self):
        """On Linux with no window session, a gate-driven render launches the
        engine under xvfb-run when the host provides it (the windowless-runner
        command_timeout repair): the fake renderer records its DISPLAY, and
        the guard's exit 124 must not fire."""
        parity = self.tmp / "parity"
        (parity / "out").mkdir(parents=True)
        shutil.copy2(REPO / "parity" / "run.sh", parity / "run.sh")
        shutil.copy2(REPO / "parity" / "ensure_compare_python.sh",
                     parity / "ensure_compare_python.sh")
        for suffix in ("graph.json", "golden.png"):
            (parity / "out" / f"chrome.{suffix}").touch()
        renderer = self.tmp / "fake-godot"
        renderer.write_text(
            "#!/usr/bin/env bash\n"
            f"touch '{self.tmp / 'launched'}'\n"
            f"printf '%s' \"${{DISPLAY:-}}\" > '{self.tmp / 'renderer-display'}'\n"
            "exit 0\n"
        )
        renderer.chmod(0o755)
        env = {k: v for k, v in os.environ.items()
               if k not in ("DISPLAY", "WAYLAND_DISPLAY", "NM_WINDOW_CMD")}
        env["GODOT"] = str(renderer)
        env["PATH"] = self._shim_path_without_xvfb()
        xvfb = Path(env["PATH"]) / "xvfb-run"
        xvfb.write_text('#!/bin/sh\n[ "$1" != -a ] || shift\nDISPLAY=:fixture exec "$@"\n')
        xvfb.chmod(0o755)
        # The bound covers xvfb-run's Xvfb startup as well as the render.
        env["NM_RENDER_BOUND_MS"] = "30000"

        result = subprocess.run(
            ["bash", str(parity / "run.sh"), "chrome", "0", "0.999"],
            env=env, capture_output=True, text=True,
        )

        self.assertTrue((self.tmp / "launched").exists(),
                        result.stdout + result.stderr)
        display = (self.tmp / "renderer-display").read_text()
        self.assertTrue(display, "the render must run under a virtual display")
        self.assertNotEqual(result.returncode, 124, result.stdout + result.stderr)

    def test_darwin_launches_directly_without_a_display_variable(self):
        parity = self.tmp / "parity"
        (parity / "out").mkdir(parents=True)
        shutil.copy2(REPO / "parity" / "run.sh", parity / "run.sh")
        shutil.copy2(REPO / "parity" / "ensure_compare_python.sh",
                     parity / "ensure_compare_python.sh")
        for suffix in ("graph.json", "golden.png"):
            (parity / "out" / f"chrome.{suffix}").touch()
        renderer = self.tmp / "fake-godot"
        renderer.write_text(f'#!/bin/sh\ntouch {shlex.quote(str(self.tmp / "launched"))}\n')
        renderer.chmod(0o755)
        env = {k: v for k, v in os.environ.items()
               if k not in ("DISPLAY", "WAYLAND_DISPLAY", "NM_WINDOW_CMD")}
        env.update(PATH=self._shim_path_without_xvfb("Darwin"),
                   GODOT=str(renderer), NM_RENDER_BOUND_MS="1000")
        result = subprocess.run(
            ["bash", str(parity / "run.sh"), "chrome", "0", "0.999"],
            env=env, capture_output=True, text=True, timeout=10,
        )
        self.assertTrue((self.tmp / "launched").exists(), result.stdout + result.stderr)
        self.assertNotEqual(result.returncode, 124, result.stdout + result.stderr)
        self.assertNotIn("no window session", result.stdout + result.stderr)

    def test_gate_render_guard_skipped_when_a_window_session_exists(self):
        """With a window session the guard must not fire: the render proceeds
        (here the fake renderer produces no candidate, so the run fails for
        that named reason instead of the guard's exit 124)."""
        parity = self.tmp / "parity"
        (parity / "out").mkdir(parents=True)
        shutil.copy2(REPO / "parity" / "run.sh", parity / "run.sh")
        for suffix in ("graph.json", "golden.png"):
            (parity / "out" / f"chrome.{suffix}").touch()
        renderer = self.tmp / "fake-godot"
        renderer.write_text("#!/usr/bin/env bash\nexit 0\n")
        renderer.chmod(0o755)
        env = {**os.environ, "GODOT": str(renderer), "NM_RENDER_BOUND_MS": "1000"}
        env.setdefault("DISPLAY", ":99")

        result = subprocess.run(
            ["bash", str(parity / "run.sh"), "chrome", "0", "0.999"],
            env=env, capture_output=True, text=True,
        )

        self.assertNotEqual(result.returncode, 124, result.stdout + result.stderr)
        self.assertNotIn("no window session", result.stdout + result.stderr)

    def test_runner_prints_report_diagnostics_on_threshold_failure(self):
        parity = self.tmp / "parity"
        (parity / "out").mkdir(parents=True)
        (parity / ".venv" / "bin").mkdir(parents=True)
        shutil.copy2(REPO / "parity" / "run.sh", parity / "run.sh")
        shutil.copy2(REPO / "parity" / "ensure_compare_python.sh", parity / "ensure_compare_python.sh")
        for suffix in ("graph.json", "golden.png", "candidate.png"):
            (parity / "out" / f"chrome.{suffix}").touch()
        (parity / "compare.py").write_text("# comparator stub\n")
        python = parity / ".venv" / "bin" / "python"
        python.write_text(
            "#!/usr/bin/env bash\n"
            "report=''\n"
            "prev=''\n"
            "for a in \"$@\"; do if [ \"$prev\" = \"--report\" ]; then report=$a; fi; prev=$a; done\n"
            "printf '%s\\n' '{\"name\":\"chrome\",\"passed\":false,\"error\":null,"
            "\"max_abs_diff\":99.0,\"mean_abs_diff\":4.2,\"ssim\":0.9,"
            "\"tolerance\":0.0,\"ssim_min\":0.999}' > \"$report\"\n"
            "echo '[FAIL] chrome: max-abs-diff=99.000 mean-abs-diff=4.2000 ssim=0.90000'\n"
            "exit 1\n"
        )
        python.chmod(0o755)
        renderer = self.tmp / "fake-godot"
        renderer.write_text(
            "#!/usr/bin/env bash\n"
            f"touch '{parity / 'out' / 'chrome.candidate.png'}'\n"
            "exit 0\n"
        )
        renderer.chmod(0o755)

        result = subprocess.run(
            ["bash", str(parity / "run.sh"), "chrome", "0", "0.999"],
            env={**os.environ, "GODOT": str(renderer)},
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("DIAG report chrome:", result.stdout + result.stderr)
        self.assertIn("DIAG metrics:", result.stdout + result.stderr)
        self.assertIn('"max_abs_diff":99.0', result.stdout + result.stderr)
        self.assertIn("DIAG artifacts chrome:", result.stdout + result.stderr)

    def test_runner_requires_renderer_to_create_a_new_candidate(self):
        result = self._run_with_fake_renderer(0)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("no candidate", (result.stdout + result.stderr).lower())

    def test_runner_deletes_stale_artifacts_before_missing_graph_exit(self):
        parity = self.tmp / "parity"
        (parity / "out").mkdir(parents=True)
        (parity / ".venv" / "bin").mkdir(parents=True)
        shutil.copy2(REPO / "parity" / "run.sh", parity / "run.sh")
        shutil.copy2(REPO / "parity" / "ensure_compare_python.sh", parity / "ensure_compare_python.sh")
        stale_candidate = parity / "out" / "chrome.candidate.png"
        stale_report = parity / "out" / "chrome.report.json"
        stale_candidate.write_bytes(b"STALE")
        stale_report.write_text("{}\n")

        result = subprocess.run(
            ["bash", str(parity / "run.sh"), "chrome", "0", "0.999"],
            env={**os.environ, "GODOT": "/bin/false"},
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("missing graph", result.stdout + result.stderr)
        self.assertFalse(
            stale_candidate.exists(),
            "run.sh kept the stale candidate after exiting on a missing graph",
        )
        self.assertFalse(
            stale_report.exists(),
            "run.sh kept the stale report after exiting on a missing graph",
        )

    def _run_samples_with_fake_renderer(self, renderer_body, stale_candidates=False, compare_body=None):
        parity = self.tmp / "parity"
        (parity / "out").mkdir(parents=True)
        (parity / ".venv" / "bin").mkdir(parents=True)
        shutil.copy2(REPO / "parity" / "run_samples.sh", parity / "run_samples.sh")
        shutil.copy2(REPO / "parity" / "ensure_compare_python.sh", parity / "ensure_compare_python.sh")
        (parity / "out" / "temporalAberration.graph.json").write_text("{}")
        for second in (10, 20, 30):
            (parity / "out" / f"temporalAberration.golden.t{second}.png").touch()
            if stale_candidates:
                (parity / "out" / f"temporalAberration.candidate.t{second}.png").touch()
        (parity / "compare.py").write_text("# comparator stub\n")
        python = parity / ".venv" / "bin" / "python"
        python.write_text(
            "#!/usr/bin/env bash\n"
            + (compare_body or "echo '[PASS] synthetic timed sample'\n")
        )
        python.chmod(0o755)
        renderer = self.tmp / "fake-godot-samples"
        renderer.write_text("#!/usr/bin/env bash\n" + renderer_body)
        renderer.chmod(0o755)

        return subprocess.run(
            ["bash", str(parity / "run_samples.sh"), "temporalAberration", "2.001", "0.98", "30", "10", "256"],
            env={**os.environ, "GODOT": str(renderer)},
            capture_output=True,
            text=True,
        )

    def test_timed_runner_rejects_stale_samples_when_renderer_fails(self):
        result = self._run_samples_with_fake_renderer("exit 1\n", stale_candidates=True)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_timed_runner_requires_every_expected_sample(self):
        candidate = self.tmp / "parity" / "out" / "temporalAberration.candidate.t10.png"
        result = self._run_samples_with_fake_renderer(
            f"touch '{candidate}'\nexit 0\n"
        )
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("1/3 pass", result.stdout)

    def test_timed_runner_does_not_count_pass_text_from_failing_comparator(self):
        out = self.tmp / "parity" / "out"
        renderer = ""
        for second in (10, 20, 30):
            renderer += f"touch '{out / f'temporalAberration.candidate.t{second}.png'}'\n"
        result = self._run_samples_with_fake_renderer(
            renderer,
            compare_body="echo '[PASS] forged comparator line'\nexit 7\n",
        )

        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("0/3 pass", result.stdout)


class ShadeHeadlessContractTests(unittest.TestCase):
    """The golden mint's launch-mode default and its SwiftShader guard.

    The headless shell renders WebGL2 with SwiftShader, and a SwiftShader
    golden invalidates the comparison (parity/README.md, "Mint goldens on the
    GPU"). The mint and scripts/parity-summary must resolve the same
    SHADE_HEADLESS default, and a windowed mint that still reports SwiftShader
    must fail instead of writing a software golden.
    """

    MODULE = (REPO / "parity" / "shade-headless.mjs").as_uri()

    def _run_node(self, script):
        return subprocess.run(
            ["node", "--input-type=module", "-e", script],
            capture_output=True, text=True,
        )

    def _resolve(self, env, platform):
        return self._run_node(
            f"import {{ resolveShadeHeadless }} from {json.dumps(self.MODULE)}\n"
            f"console.log(resolveShadeHeadless({json.dumps(env)}, {json.dumps(platform)}))\n"
        )

    def test_linux_defaults_windowed_only_with_a_window_server(self):
        self.assertEqual(self._resolve({"DISPLAY": ":99"}, "Linux").stdout.strip(), "0")
        self.assertEqual(
            self._resolve({"WAYLAND_DISPLAY": "wayland-0"}, "Linux").stdout.strip(), "0")
        self.assertEqual(self._resolve({}, "Linux").stdout.strip(), "1")

    def test_macos_and_windows_default_windowed(self):
        self.assertEqual(self._resolve({}, "darwin").stdout.strip(), "0")
        self.assertEqual(self._resolve({}, "win32").stdout.strip(), "0")

    def test_explicit_value_always_wins(self):
        self.assertEqual(
            self._resolve({"SHADE_HEADLESS": "1", "DISPLAY": ":99"}, "Linux").stdout.strip(),
            "1")
        self.assertEqual(
            self._resolve({"SHADE_HEADLESS": "0"}, "Linux").stdout.strip(), "0")
        self.assertEqual(
            self._resolve({"SHADE_HEADLESS": "false"}, "Linux").stdout.strip(), "0")
        self.assertEqual(
            self._resolve({"SHADE_HEADLESS": "true"}, "Linux").stdout.strip(), "1")
        # An empty value is not a decision: the context default applies.
        self.assertEqual(self._resolve({"SHADE_HEADLESS": ""}, "Linux").stdout.strip(), "1")

    def _violation(self, headless, renderer):
        return self._run_node(
            "import { swiftShaderViolation } from " + json.dumps(self.MODULE) + "\n"
            f"console.log(swiftShaderViolation({json.dumps(headless)}, {json.dumps(renderer)}))\n"
        )

    def test_windowed_swiftshader_mint_fails_named(self):
        result = self._violation("0", "ANGLE (Google, SwiftShader, OpenGL 4.1.0)")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("SwiftShader", result.stdout)
        self.assertIn("SHADE_HEADLESS=1", result.stdout)

    def test_headless_shell_swiftshader_mint_is_the_documented_software_path(self):
        for headless in ("1", "true", None):
            result = self._violation(headless, "ANGLE (Google, SwiftShader)")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "null", headless)

    def test_windowed_gpu_renderer_passes(self):
        result = self._violation(
            "0", "ANGLE (NVIDIA, NVIDIA RTX 4000 Ada Generation Direct3D11 vs_5_0)")
        self.assertEqual(result.stdout.strip(), "null")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_windowed_gpu_renderers_from_each_platform_pass(self):
        for renderer in (
            "ANGLE (NVIDIA, NVIDIA GeForce RTX 3060 Ti (0x00002489) Direct3D11 vs_5_0 ps_5_0, D3D11)",
            "ANGLE (NVIDIA, Vulkan 1.3.277 (NVIDIA RTX 4000 Ada Generation (0x000027B0)), NVIDIA)",
            "ANGLE (Apple, ANGLE Metal Renderer: Apple M4, Unspecified Version)",
            "ANGLE (Apple, ANGLE Metal Renderer: Apple M10, Unspecified Version)",
            "ANGLE (Intel, Intel(R) UHD Graphics 630 (0x00003E92) Direct3D11 vs_5_0 ps_5_0, D3D11)",
            "ANGLE (AMD, AMD Radeon RX 6800 XT (0x000073BF) Direct3D11 vs_5_0 ps_5_0, D3D11)",
        ):
            result = self._violation("0", renderer)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "null", renderer)

    def test_windowed_swiftshader_vulkan_device_fails_named(self):
        result = self._violation(
            "0",
            "ANGLE (Google, Vulkan 1.3.0 (SwiftShader Device (Subzero) (0x0000C0DE)), "
            "SwiftShader driver)")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("reports SwiftShader", result.stdout)
        self.assertIn("SHADE_HEADLESS=1", result.stdout)

    def test_windowed_mint_with_an_unknown_renderer_fails_named(self):
        # A renderer string that does not name a hardware GPU is no proof of
        # GPU provenance: a masked string, a software rasterizer other than
        # SwiftShader, or a device this guard does not know.
        for renderer in (
            "WebKit WebGL",
            "ANGLE (Mesa, llvmpipe (LLVM 15.0.7, 256 bits), OpenGL 4.5)",
            "ANGLE (Microsoft, Microsoft Basic Render Driver (0x0000008C) Direct3D11 vs_5_0 ps_5_0, D3D11)",
            "ANGLE (Mesa, softpipe, OpenGL 3.3)",
            "Unknown Future Device 9000",
        ):
            result = self._violation("0", renderer)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("is not identified as a hardware GPU", result.stdout, renderer)
            self.assertIn("SHADE_HEADLESS=1", result.stdout, renderer)

    def test_headless_shell_mint_is_not_judged_for_any_renderer(self):
        for renderer in ("WebKit WebGL", "Unknown Future Device 9000", None):
            result = self._violation("1", renderer)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "null", repr(renderer))

    def test_windowed_mint_without_renderer_evidence_fails_named(self):
        for renderer in (None, "", "   "):
            result = self._violation("0", renderer)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("no WebGL2 renderer", result.stdout, repr(renderer))

    def test_mint_wires_the_default_and_enforces_the_guard_before_any_golden(self):
        source = (REPO / "parity" / "export-and-render.mjs").read_text()
        self.assertIn(
            "process.env.SHADE_HEADLESS = process.env.SHADE_HEADLESS ?? resolveShadeHeadless()",
            source)
        self.assertIn("swiftShaderViolation(process.env.SHADE_HEADLESS", source)
        guard = source.index("swiftShaderViolation(")
        # Every capture path writes its golden after the guard: the single
        # frame, the timed samples, and the external overlays (which only
        # mirror pipeline textures, but still must not precede the check).
        self.assertLess(guard, source.index("writeFileSync(sp, buf)"))
        self.assertLess(guard, source.index("writeFileSync(pngPath"))
        self.assertLess(guard, source.index("page.evaluate(resetReferenceState"))

    def test_mint_reports_the_probed_renderer_for_evidence(self):
        source = (REPO / "parity" / "export-and-render.mjs").read_text()
        self.assertIn("[parity] golden renderer:", source)

    def test_windowed_linux_mint_matches_the_candidates_vulkan_backend(self):
        source = (REPO / "parity" / "export-and-render.mjs").read_text()
        self.assertIn("'--use-angle=vulkan'", source)
        self.assertLess(
            source.index("'--use-angle=vulkan'"),
            source.index("browser = await chromiumLaunch(merged)"),
        )


class AddonNoticeTests(unittest.TestCase):
    """The addon folder is the documented install unit, so it carries its own notices."""

    ADDON = REPO / "godot" / "addons" / "noisemaker"

    def test_port_notice_is_the_repository_license(self):
        self.assertEqual(
            (self.ADDON / "LICENSE").read_bytes(), (REPO / "LICENSE").read_bytes())

    def test_upstream_engine_notice_ships_with_the_addon(self):
        notice = (self.ADDON / "LICENSE-noisemaker.txt").read_bytes()
        self.assertTrue(notice.startswith(b"MIT License\n"), notice[:40])
        self.assertIn(b"Copyright (c) 2017-2026 Noise Factor LLC", notice)
        self.assertNotIn(b"\r", notice)


if __name__ == "__main__":
    unittest.main()
