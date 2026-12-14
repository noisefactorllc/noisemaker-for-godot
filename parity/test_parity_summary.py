"""Unit tests for scripts/parity-summary's classify/manifest/exit logic.

The entrypoint is a bash script; these tests exercise its embedded python
classification heredocs by importing them exactly as the script runs them:
the classify/is_deferred heredoc is extracted from the script and executed
with the same argv/env contract, against fixture files in a temp tree.
"""
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "parity-summary"


def _repo_file(rel):
    p = ROOT / rel
    if not p.exists():
        raise unittest.SkipTest(f"{rel} not present")
    return p


class ParitySummaryManifestTests(unittest.TestCase):
    """The ledger-extraction heredoc must fail loudly on a broken manifest."""

    def _run_extract(self, manifest_obj, text=None, refusals=None, names=()):
        src = SCRIPT.read_text()
        i = src.index('# Build the expected case list.')
        seg = src[i:].split("<<'PYEOF'\n", 1)[1]
        heredoc = seg.split("\nPYEOF\n", 1)[0]
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            if text is not None:
                f.write(text)
            else:
                json.dump(manifest_obj, f)
            path = f.name
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(refusals or {}, f)
            args = [path, f.name]
        r = subprocess.run([sys.executable, "-c", heredoc, *args, *names],
                           capture_output=True, text=True)
        for a in args:
            os.unlink(a)
        return r

    @staticmethod
    def _heredoc(anchor, pattern):
        src = SCRIPT.read_text()
        i = src.index(anchor)
        m = re.search(pattern, src[i:], re.S)
        return m.group(1)

    def test_ledger_programs_extracted(self):
        ledger = [{"program": "a"}, {"program": "b"}, {"program": None},
                  {"effect": "no-program-key"}]
        r = self._run_extract(ledger)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.split(), ["a", "b"])

    def test_refusal_checks_are_selected_for_the_default_and_named_runs(self):
        ledger = json.loads((ROOT / "parity/ledger.json").read_text())
        refusals = json.loads((ROOT / "parity/refusal-cases.json").read_text())
        cases = [entry["program"] for entry in ledger]
        for names in ([], ["solid"], ["solid", "spiral"], ["spiral"]):
            with self.subTest(names=names):
                result = self._run_extract(ledger, refusals=refusals, names=names)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.splitlines(), [
                    "refusal:" + name if name in refusals else name for name in names or cases])

    def test_unknown_refusal_fails_before_selection(self):
        result = self._run_extract([{"program": "a"}], refusals={"absent": {}})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "")

    def test_unreadable_manifest_exits_nonzero_with_no_output(self):
        r = self._run_extract(None, text="{not json")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")

    def test_empty_manifest_exits_nonzero(self):
        r = self._run_extract([])
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")

    def test_manifest_without_programs_exits_nonzero(self):
        r = self._run_extract([{"effect": "x"}, 42])
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stdout, "")


class ParitySummaryClassifyTests(unittest.TestCase):
    """classify(): exact/strict/near/fail/missing per the published policy."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "parity" / "out").mkdir(parents=True)
        self.classify_src = self._classify_heredoc()

    def _classify_heredoc(self):
        src = SCRIPT.read_text()
        i = src.index("classify ()")
        j = src.index("PYEOF\n}", i)
        return src[i:j].split("<<'PYEOF'\n", 1)[1]

    def _classify(self, case, report=None, golden=b"G", cand=b"G",
                  tolerance=2.001, ssim_min=0.98):
        out = self.root / "parity" / "out"
        if report is not None:
            (out / f"{case}.parity-summary.report.json").write_text(json.dumps(report))
        (out / f"{case}.golden.png").write_bytes(golden)
        (out / f"{case}.candidate.png").write_bytes(cand)
        env = {**os.environ, "PARITY_ROOT": str(self.root)}
        return subprocess.run([sys.executable, "-c", self.classify_src, case,
                               str(tolerance), str(ssim_min), ""],
                              capture_output=True, text=True, env=env,
                              cwd=tempfile.gettempdir()).stdout.strip()

    @staticmethod
    def _report(case="a", diff=0, ssim=1.0, tolerance=2.001, ssim_min=0.98,
                passed=True):
        return {"name": case, "max_abs_diff": diff, "ssim": ssim,
                "tolerance": tolerance, "ssim_min": ssim_min, "passed": passed}

    def test_exact_byte_identical_pass(self):
        got = self._classify("a", report=self._report())
        self.assertEqual(got, "exact")

    def test_strict_nonidentical_pass(self):
        got = self._classify("a", report=self._report(diff=1), cand=b"H")
        self.assertEqual(got, "strict")

    def test_fail_beyond_published_bounds(self):
        got = self._classify("a", report=self._report(diff=7, tolerance=6),
                             cand=b"H", tolerance=6)
        self.assertEqual(got, "fail")

    def test_near_within_published_bounds(self):
        got = self._classify("a", report=self._report(diff=4, tolerance=6),
                             cand=b"H", tolerance=6)
        self.assertEqual(got, "near")

    def test_near_requires_matching_policy_in_comparator_report(self):
        got = self._classify("a", report=self._report(diff=4, tolerance=7),
                             cand=b"H", tolerance=6)
        self.assertEqual(got, "fail")

    def test_failed_comparator_cannot_become_near(self):
        got = self._classify("a", report=self._report(diff=4, tolerance=6,
                                                      passed=False),
                             cand=b"H", tolerance=6)
        self.assertEqual(got, "fail")

    def test_nonfinite_metric_cannot_become_near(self):
        got = self._classify("a", report=self._report(diff=float("nan"),
                                                      tolerance=6),
                             cand=b"H", tolerance=6)
        self.assertEqual(got, "fail")

    def test_missing_report_counts_missing(self):
        out = self.root / "parity" / "out"
        (out / "a.golden.png").write_bytes(b"G")
        (out / "a.candidate.png").write_bytes(b"G")
        env = {**os.environ, "PARITY_ROOT": str(self.root)}
        r = subprocess.run([sys.executable, "-c", self.classify_src,
                            "a", "2.001", "0.98", ""],
                           capture_output=True, text=True, env=env,
                           cwd=tempfile.gettempdir())
        self.assertEqual(r.stdout.strip(), "missing")

    def test_cwd_independence(self):
        # The defect this locks: classification must use PARITY_ROOT, not cwd.
        got = self._classify("a", report=self._report())
        self.assertEqual(got, "exact")

    def test_empty_manifest_process_substitution_fails_closed(self):
        # The defect this locks: `mapfile < <(cmd)` swallows cmd's failure, so
        # the entrypoint must require at least one case after extraction.
        src = SCRIPT.read_text()
        self.assertIn('[ "${#CASES[@]}" -gt 0 ] || {', src)
        self.assertIn("while IFS= read -r line; do CASES+=(\"$line\")", src)

    def test_reportless_candidate_is_fail_not_missing(self):
        src = SCRIPT.read_text()
        self.assertIn("comparator wrote no report", src)


class ParitySummaryFreshArtifactTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for directory in ("scripts", "parity/programs", "parity/out", "bin"):
            (self.root / directory).mkdir(parents=True)
        # A prepared reference root must carry the paths scripts/parity-summary
        # validates (the route imports and the mint harness); touch them so the
        # fixture mirrors a real checkout and never falls back to the cache.
        reference = self.root / "reference"
        for ref_dir in ("shaders/src/lang", "shaders/src/runtime",
                        "vendor/shade-mcp/harness"):
            (reference / ref_dir).mkdir(parents=True, exist_ok=True)
        for ref_file in ("shaders/src/lang/migration.js",
                         "shaders/src/runtime/shaders-pragma.js",
                         "vendor/shade-mcp/harness/index.js"):
            (reference / ref_file).touch()
        shutil.copy2(SCRIPT, self.root / "scripts/parity-summary")
        for manifest in ("ledger.json", "refusal-cases.json"):
            shutil.copy2(ROOT / "parity" / manifest, self.root / "parity" / manifest)
        shutil.copy2(ROOT / "parity/sweep.sh", self.root / "parity/sweep.sh")
        (self.root / "parity/programs/a.dsl").write_text("noise(seed: 1).write(o0)\n")
        node = shutil.which("node")
        self.assertIsNotNone(node, "the timeout-wrapper fixture needs Node")
        self._executable("bin/node", "#!/bin/sh\n"
                         f'if [ "$1" = -e ]; then exec {shlex.quote(node)} "$@"; fi\n' + """
case "$1" in
  *node_modules/playwright/cli.js) exit "${MINT_FAIL:-0}" ;;
  */parity/export-and-render.mjs) ;;
  *) echo "unexpected fake-node invocation: $*" >&2; exit 2 ;;
esac
case=${2##*/}
case=${case%.dsl}
printf '{}' > "$3/$case.graph.json"
shift 3
run=0; every=0
while [ "$#" -gt 0 ]; do
  if [ "$1" = --run-seconds ]; then run=$2; shift 2
  elif [ "$1" = --sample-every ]; then every=$2; shift 2
  else shift; fi
done
if [ "$run" -gt 0 ] && [ "$every" -gt 0 ]; then
  t=$every
  while [ "$t" -le "$run" ]; do
    printf FRESH > "$PARITY_FIXTURE_ROOT/parity/out/$case.golden.t$t.png"
    t=$((t + every))
  done
else
  printf FRESH > "$PARITY_FIXTURE_ROOT/parity/out/$case.golden.png"
fi
if [ "${MINT_FAIL:-0}" = 1 ]; then exit 1; fi
""")
        self._executable("bin/godot", "#!/bin/sh\nexit 0\n")
        self._executable("parity/run.sh", """#!/bin/sh
cp "$PARITY_FIXTURE_ROOT/parity/out/$1.golden.png" "$PARITY_FIXTURE_ROOT/parity/out/$1.candidate.png"
if [ "${REPORT_MODE:-write}" = write ] || [ "${REPORT_MODE:-write}" = nonzero ]; then
  printf '{"passed":true,"name":"%s","max_abs_diff":0,"ssim":1,"tolerance":%s,"ssim_min":%s}' "$1" "$2" "$3" > "$PARITY_FIXTURE_ROOT/parity/out/$1.report.json"
elif [ "${REPORT_MODE:-write}" = near ]; then
  printf DIFFERENT > "$PARITY_FIXTURE_ROOT/parity/out/$1.candidate.png"
  printf '{"passed":true,"name":"%s","max_abs_diff":7,"ssim":0.9999,"tolerance":%s,"ssim_min":%s}' "$1" "$2" "$3" > "$PARITY_FIXTURE_ROOT/parity/out/$1.report.json"
elif [ "${REPORT_MODE:-write}" = malformed ]; then
  printf 'not-json' > "$PARITY_FIXTURE_ROOT/parity/out/$1.report.json"
fi
if [ "${REPORT_MODE:-write}" = nonzero ]; then exit 1; fi
""")
        self._executable("parity/run_samples.sh", """#!/bin/sh
name=$1; tol=$2; ssim=$3; run=$4; every=$5
t=$every
while [ "$t" -le "$run" ]; do
  if [ "$t" = "${TIMED_NEAR_SAMPLE:-}" ]; then
    printf DIFFERENT > "$PARITY_FIXTURE_ROOT/parity/out/$name.candidate.t$t.png"
    printf '{"passed":true,"name":"%s_t%s","max_abs_diff":7,"ssim":0.9999,"tolerance":%s,"ssim_min":%s}' "$name" "$t" "$tol" "$ssim" > "$PARITY_FIXTURE_ROOT/parity/out/$name.report.t$t.json"
  elif [ "$t" = "${TIMED_BAD_SAMPLE:-}" ]; then
    printf DIFFERENT > "$PARITY_FIXTURE_ROOT/parity/out/$name.candidate.t$t.png"
    printf '{"passed":true,"name":"%s_t%s","max_abs_diff":11,"ssim":0.9999,"tolerance":%s,"ssim_min":%s}' "$name" "$t" "$tol" "$ssim" > "$PARITY_FIXTURE_ROOT/parity/out/$name.report.t$t.json"
  else
    printf FRESH > "$PARITY_FIXTURE_ROOT/parity/out/$name.candidate.t$t.png"
    printf '{"passed":true,"name":"%s_t%s","max_abs_diff":0,"ssim":1,"tolerance":%s,"ssim_min":%s}' "$name" "$t" "$tol" "$ssim" > "$PARITY_FIXTURE_ROOT/parity/out/$name.report.t$t.json"
  fi
  t=$((t + every))
done
echo "=== SAMPLES: $name $((run/every))/$((run/every)) pass ==="
""")

    def _executable(self, relative_path, contents):
        path = self.root / relative_path
        path.write_text(contents)
        path.chmod(0o755)

    def _run(self, report_mode="write", mint_fail="0", rm_fail=False, case="a",
             timed_near_sample="", timed_bad_sample="", engine_deadline_ms=None):
        if rm_fail:
            self._executable("bin/rm", "#!/bin/sh\nexit 1\n")
        env = {key: value for key, value in os.environ.items()
               if key != "NM_ENGINE_DEADLINE_MS"}
        if engine_deadline_ms is not None:
            env["NM_ENGINE_DEADLINE_MS"] = engine_deadline_ms
        env = {**env,
               "NM_REFERENCE_ROOT": str(self.root / "reference"),
               "GODOT": str(self.root / "bin/godot"),
               "PYTHON": sys.executable,
               "PARITY_FIXTURE_ROOT": str(self.root),
               "REPORT_MODE": report_mode,
               "MINT_FAIL": mint_fail,
               "TIMED_NEAR_SAMPLE": timed_near_sample,
               "TIMED_BAD_SAMPLE": timed_bad_sample,
               "PATH": str(self.root / "bin") + os.pathsep + os.environ["PATH"]}
        return subprocess.run([str(self.root / "scripts/parity-summary"), case],
                              capture_output=True, text=True, env=env)

    def test_named_refusal_runs_both_checks_and_propagates_failure_without_minting(self):
        checker = self.root / "parity/test_refusal_cases.py"
        for code in (0, 1):
            checker.write_text("import sys\nassert sys.argv[1:] == ['--check-reference', 'solid']\n"
                               f"raise SystemExit({code})\n")
            result = self._run(case="solid")
            self.assertEqual(result.returncode == 0, code == 0, result.stdout + result.stderr)
            self.assertIn('"expected":0', result.stdout)
            self.assertFalse((self.root / "parity/out/solid.graph.json").exists())

    def test_existing_spiral_policy_accepts_rotated_boundary_ties(self):
        (self.root / "parity/programs/spiralRotated.dsl").write_text(
            "noise(seed: 1).spiral(rotation: 30).write(o0)\n")
        result = self._run(report_mode="near", case="spiralRotated")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[NEAR] spiralRotated", result.stdout)
        self.assertIn('"executed":1,"exact":0,"strict":0,"near":1', result.stdout)
        report = json.loads((self.root / "parity/out/spiralRotated.report.json").read_text())
        self.assertEqual(report["tolerance"], 8)
        self.assertEqual(report["ssim_min"], 0.99)

    def test_policy_lookup_has_one_machine_readable_line(self):
        self._executable("bin/uname", "#!/bin/sh\nif [ \"$1\" = -s ]; then echo Linux; else echo x86_64; fi\n")
        env = {**os.environ, "PATH": str(self.root / "bin") + os.pathsep + os.environ["PATH"]}
        result = subprocess.run(["bash", str(self.root / "parity/sweep.sh"),
                                 "--policy", "spiral"], capture_output=True, text=True,
                                env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1, result.stdout)
        self.assertEqual(result.stdout.split("\t")[:2], ["8", "0.99"])

    def test_timed_case_uses_sweep_sample_policy(self):
        (self.root / "parity/programs/navierStokes.dsl").write_text("noise(seed: 1).write(o0)\n")
        result = self._run(case="navierStokes")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('"expected":1,"executed":1,"exact":1', result.stdout)
        self.assertTrue((self.root / "parity/out/navierStokes.report.t30.json").exists())
        self.assertFalse((self.root / "parity/out/navierStokes.report.json").exists())
        report = json.loads((self.root / "parity/out/navierStokes.report.t30.json").read_text())
        self.assertEqual(report["tolerance"], 10.001)
        self.assertEqual(report["ssim_min"], 0.999)
        self.assertFalse((self.root / "parity/out/navierStokes.golden.png").exists())

    def _record_render_bounds(self):
        run_sh = self.root / "parity/run.sh"
        body = run_sh.read_text().split("\n", 1)[1]
        self._executable("parity/run.sh", "#!/bin/sh\n"
                         'printf "%s %s\\n" "${NM_GATE_DEADLINE_MS:-none}" "$NM_RENDER_BOUND_MS"'
                         ' > "$PARITY_FIXTURE_ROOT/parity/out/bounds.txt"\n' + body)

    def _render_bounds(self):
        return (self.root / "parity/out/bounds.txt").read_text().split()

    def test_gate_without_an_engine_deadline_has_no_gate_deadline(self):
        """A caller that names no engine deadline (the tests workflow, the
        export kit, a local run) gets no gate-wide deadline, so a full run is
        not cut short; each render keeps the fixed per-render bound."""
        self._record_render_bounds()
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[GATE] start (deadline none, cases a)", result.stdout)
        self.assertEqual(self._render_bounds(), ["none", "170000"])

    def test_engine_deadline_bounds_the_gate_when_the_caller_sets_one(self):
        self._record_render_bounds()
        result = self._run(engine_deadline_ms="60000")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[GATE] start (deadline 60000ms, cases a)", result.stdout)
        deadline, bound = self._render_bounds()
        self.assertEqual(deadline, "60000")
        self.assertGreater(int(bound), 0)
        self.assertLessEqual(int(bound), 50000)

    def test_timed_case_accepts_near_sample_within_named_policy(self):
        (self.root / "parity/programs/navierStokes.dsl").write_text("noise(seed: 1).write(o0)\n")
        result = self._run(case="navierStokes", timed_near_sample="25")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('"near":1', result.stdout)

    def test_timed_case_rejects_sample_beyond_named_policy(self):
        (self.root / "parity/programs/navierStokes.dsl").write_text("noise(seed: 1).write(o0)\n")
        result = self._run(case="navierStokes", timed_bad_sample="25")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('"fail":1', result.stdout)

    def test_timed_case_rejects_missing_sample_after_render(self):
        (self.root / "parity/programs/temporalAberration.dsl").write_text("noise(seed: 1).write(o0)\n")
        self._executable("parity/run_samples.sh", "#!/bin/sh\nexit 0\n")
        result = self._run(case="temporalAberration")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('"missing":1', result.stdout)

    def test_malformed_comparator_report_counts_as_failure(self):
        result = self._run(report_mode="malformed")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("[FAIL] a", result.stdout)
        self.assertIn('"fail":1', result.stdout)

    def test_nonzero_runner_cannot_pass_from_report_alone(self):
        result = self._run(report_mode="nonzero")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("[FAIL] a", result.stdout)
        self.assertIn('"fail":1', result.stdout)

    def test_existing_golden_is_regenerated_from_reference(self):
        out = self.root / "parity/out"
        (out / "a.golden.png").write_bytes(b"STALE")
        (out / "a.graph.json").write_text("stale")
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((out / "a.golden.png").read_bytes(), b"FRESH")
        self.assertEqual((out / "a.graph.json").read_text(), "{}")
        self.assertIn("[MINT] a", result.stdout)
        self.assertFalse((out / ".parity-summary.lock").exists())

    def test_missing_new_report_cannot_reuse_previous_report(self):
        out = self.root / "parity/out"
        (out / "a.report.json").write_text('{"passed":true}')
        result = self._run(report_mode="omit")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("comparator wrote no report", result.stdout)

    def test_failed_mint_cannot_leave_partial_golden_for_comparison(self):
        out = self.root / "parity/out"
        (out / "a.golden.png").write_bytes(b"STALE")
        result = self._run(mint_fail="1")
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[SKIP] a", result.stdout)
        self.assertFalse((out / "a.golden.png").exists())

    def test_failed_cleanup_cannot_compare_old_artifacts(self):
        out = self.root / "parity/out"
        (out / "a.golden.png").write_bytes(b"STALE")
        (out / "a.graph.json").write_text("stale")
        result = self._run(mint_fail="1", rm_fail=True)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("[PASS] a", result.stdout)

    def test_existing_run_lock_prevents_shared_artifact_comparison(self):
        out = self.root / "parity/out"
        (out / ".parity-summary.lock").mkdir()
        (out / "a.golden.png").write_bytes(b"STALE")
        result = self._run()
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("[RENDER] a", result.stdout)
        self.assertEqual((out / "a.golden.png").read_bytes(), b"STALE")

    def _prepared_reference_with_playwright(self):
        module = self.root / "reference/node_modules/playwright"
        module.mkdir(parents=True)
        (module / "cli.js").write_text("module.exports = {}\n")

    def test_prepared_reference_ensures_the_playwright_browser_build(self):
        self._prepared_reference_with_playwright()
        result = self._run()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("[REFERENCE] ensuring the playwright chromium build", result.stderr)
        self.assertIn('PARITY-SUMMARY {"expected":1,"executed":1,"exact":1', result.stdout)

    def test_unavailable_playwright_browser_build_blocks_before_mint(self):
        self._prepared_reference_with_playwright()
        result = self._run(mint_fail="1")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("the playwright chromium build is unavailable", result.stderr)
        self.assertIn('PARITY-SUMMARY {"expected":0,"executed":0', result.stdout)
        self.assertNotIn("[MINT] a", result.stdout)


class ParitySummaryReferenceCacheTests(ParitySummaryFreshArtifactTests):
    """The pin-clone block: cache reuse across a moved pin, fail-closed.

    These tests run the script WITHOUT NM_REFERENCE_ROOT, so the changed
    pin-clone path executes. A stub git emulates the surface the block uses
    (rev-parse/status/fetch/checkout/init/clone) so no test touches the
    network; a stub npm installs a marker node_modules/playwright tree.
    """

    PIN = re.search(r"^  PIN=([0-9a-f]{40})$", SCRIPT.read_text(), re.M).group(1)

    GIT_STUB = """#!/bin/sh
# Emulates the git surface parity-summary's pin-clone block uses, steered by
# GIT_MODE (reuse-ok, reuse-fail, reclone-ok) and GIT_STUB_STATE.
state=${GIT_STUB_STATE:?GIT_STUB_STATE required}
pin=${GIT_STUB_PIN:?GIT_STUB_PIN required}
is_depth=0
for a in "$@"; do
  if [ "$a" = "--depth" ]; then is_depth=1; fi
done
case "$*" in
  *" rev-parse HEAD")
    cat "$state/head" 2>/dev/null; exit 0;;
  *" status --porcelain")
    exit 0;;
  *" fetch"*)
    if [ "$is_depth" = 1 ]; then
      if [ "$GIT_MODE" = reclone-ok ]; then
        printf '%s\\n' "$pin" > "$state/head"; exit 0
      fi
      exit 1
    fi
    if [ "$GIT_MODE" = reuse-ok ]; then
      printf '%s\\n' "$pin" > "$state/head"; exit 0
    fi
    exit 1;;
  *" checkout"*)
    printf '%s\\n' "$pin" > "$state/head"; exit 0;;
  init*)
    if [ "$GIT_MODE" = reclone-ok ]; then
      last=""; for a in "$@"; do last=$a; done
      mkdir -p "$last"
      exit 0
    fi
    exit 1;;
  *" remote"*)
    exit 0;;
  clone*)
    exit 1;;
  *" clone"*)
    exit 1;;
  *)
    exit 0;;
esac
"""

    NPM_STUB = """#!/bin/sh
if [ "${NPM_FAIL:-0}" = 1 ]; then exit 1; fi
mkdir -p node_modules/playwright
printf '{}' > node_modules/playwright/package.json
exit 0
"""

    def setUp(self):
        super().setUp()
        self.cache = self.root / "refcache"
        self.git_state = self.root / "git-stub-state"
        self.git_state.mkdir()
        (self.git_state / "head").write_text("0" * 40 + "\n")
        self._executable("bin/git", self.GIT_STUB)
        self._executable("bin/npm", self.NPM_STUB)

    def _run_cache(self, git_mode, npm_fail="0"):
        env = {**os.environ,
               "PARITY_REFERENCE_CACHE": str(self.cache),
               "GODOT": str(self.root / "bin/godot"),
               "PYTHON": sys.executable,
               "PARITY_FIXTURE_ROOT": str(self.root),
               "REPORT_MODE": "write",
               "MINT_FAIL": "0",
               "TIMED_NEAR_SAMPLE": "",
               "TIMED_BAD_SAMPLE": "",
               "GIT_MODE": git_mode,
               "NPM_FAIL": npm_fail,
               "GIT_STUB_STATE": str(self.git_state),
               "GIT_STUB_PIN": self.PIN,
               "PATH": str(self.root / "bin") + os.pathsep + os.environ["PATH"]}
        return subprocess.run([str(self.root / "scripts/parity-summary"), "a"],
                              capture_output=True, text=True, env=env)

    def test_clean_cache_fast_forwards_to_a_moved_pin(self):
        # The cache exists, is clean, but sits at another revision: the reuse
        # branch must fast-forward it to the pin under the lock, ensure
        # node_modules, release the lock, and complete the case.
        (self.cache / ".git").mkdir(parents=True)
        (self.cache / ".git/HEAD").write_text("ref: refs/heads/main\n")
        result = self._run_cache("reuse-ok")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("fast-forwarded the clean cache to the pin", result.stderr)
        self.assertIn("installing playwright@1.63.0 into the reference clone",
                      result.stderr)
        self.assertIn('PARITY-SUMMARY {"expected":1,"executed":1,"exact":1,"strict":0',
                      result.stdout)
        self.assertEqual((self.git_state / "head").read_text().strip(), self.PIN)
        self.assertFalse((self.root / "refcache.lock/lock").exists())

    def test_failed_fast_forward_falls_back_and_releases_the_lock(self):
        # A cache at another revision whose fetch fails must not be trusted or
        # kept locked: the cold re-clone takes over and fails named here
        # (stubbed git refuses every clone), with the lock released.
        (self.cache / ".git").mkdir(parents=True)
        (self.cache / ".git/HEAD").write_text("ref: refs/heads/main\n")
        result = self._run_cache("reuse-fail")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertNotIn("fast-forwarded the clean cache", result.stderr)
        self.assertIn("cannot obtain the reference engine", result.stderr)
        self.assertIn('PARITY-SUMMARY {"expected":0,"executed":0', result.stdout)
        self.assertFalse((self.root / "refcache.lock/lock").exists())

    def test_fresh_clone_playwright_failure_releases_the_lock(self):
        # No cache at all, the clone succeeds (stubbed), and the playwright
        # install fails: the half-prepared cache is dropped AND the lock file
        # is released, so the next invocation is not bricked on a held lock.
        result = self._run_cache("reclone-ok", npm_fail="1")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("playwright unavailable for the reference harness",
                      result.stderr)
        self.assertIn('PARITY-SUMMARY {"expected":0,"executed":0', result.stdout)
        self.assertFalse(self.cache.exists())
        self.assertFalse((self.root / "refcache.lock/lock").exists())

    @staticmethod
    def _dead_pid():
        pid = 999999
        while pid < 10000000:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return pid
            except PermissionError:
                pid += 1
                continue
            pid += 1
        raise unittest.SkipTest("no dead pid available")

    def test_stale_lock_from_dead_pid_does_not_brick_the_gate(self):
        # A holder killed between acquiring the cache lock and releasing it
        # (a runner deadline kill during the bounded fetch or npm install,
        # where no EXIT trap runs) leaves the lock file with its pid behind.
        # The next invocation must take that stale lock and proceed instead
        # of exiting 2 until the file is deleted by hand.
        (self.cache / ".git").mkdir(parents=True)
        (self.cache / ".git/HEAD").write_text("ref: refs/heads/main\n")
        lockdir = self.root / "refcache.lock"
        lockdir.mkdir()
        pid = self._dead_pid()
        (lockdir / "lock").write_text(f"{pid}\n")
        result = self._run_cache("reuse-ok")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"was left by dead pid {pid}", result.stderr)
        self.assertFalse((lockdir / "lock").exists())

    def test_live_holder_still_blocks_the_cache_swap(self):
        # Mutual exclusion is unchanged: a lock whose recorded pid is alive
        # still blocks the swap, so concurrent invocations cannot move the
        # cache out from under each other.
        (self.cache / ".git").mkdir(parents=True)
        (self.cache / ".git/HEAD").write_text("ref: refs/heads/main\n")
        lockdir = self.root / "refcache.lock"
        lockdir.mkdir()
        sleeper = subprocess.Popen(["sleep", "30"])
        self.addCleanup(self._stop(sleeper))
        (lockdir / "lock").write_text(f"{sleeper.pid}\n")
        result = self._run_cache("reuse-ok")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("another invocation holds the reference cache lock",
                      result.stderr)
        self.assertIn('PARITY-SUMMARY {"expected":0,"executed":0', result.stdout)
        self.assertTrue((lockdir / "lock").exists())

    @staticmethod
    def _stop(process):
        def cleanup():
            process.kill()
            process.wait()
        return cleanup


class ParitySummaryShadeHeadlessTests(unittest.TestCase):
    """The entrypoint must resolve the mint's SHADE_HEADLESS default.

    The mint resolves windowed wherever a window server exists (the headless
    shell renders WebGL2 with SwiftShader, and a SwiftShader golden is not a
    GPU golden). scripts/parity-summary installs the browser build BEFORE the
    mint runs, so it must apply the same default first: an --only-shell
    install would leave a windowed mint without the full build it needs.
    """

    @staticmethod
    def _function_source():
        src = SCRIPT.read_text()
        i = src.index("resolve_shade_headless_default ()")
        j = src.index("\n}", i)
        return src[i:j + 2]

    def _resolved(self, env, uname="Linux"):
        stub = Path(self.tmpdir()) / "stubbin"
        stub.mkdir(exist_ok=True)
        (stub / "uname").write_text(f'#!/bin/sh\nprintf "%s\\n" "{uname}"\n')
        (stub / "uname").chmod(0o755)
        env = {**env, "PATH": str(stub) + os.pathsep + env.get("PATH", os.environ["PATH"])}
        script = (self._function_source()
                  + "\nresolve_shade_headless_default\n"
                  + 'echo "${SHADE_HEADLESS:-UNSET}"\n')
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                              env=env)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def tmpdir(self):
        return self.tmp.name

    def _clean_env(self):
        env = {k: v for k, v in os.environ.items()
               if k not in ("DISPLAY", "WAYLAND_DISPLAY", "SHADE_HEADLESS")}
        return env

    def test_linux_without_a_window_session_defaults_to_the_headless_shell(self):
        result = self._resolved(self._clean_env())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "1")

    def test_linux_with_a_window_session_defaults_windowed(self):
        for display in ("DISPLAY", "WAYLAND_DISPLAY"):
            env = self._clean_env()
            env[display] = ":99" if display == "DISPLAY" else "wayland-0"
            result = self._resolved(env)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "0", display)

    def test_darwin_and_windows_defaults_windowed(self):
        for uname in ("Darwin", "MINGW64_NT-10.0-19045"):
            result = self._resolved(self._clean_env(), uname=uname)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "0", uname)

    def test_explicit_value_always_wins(self):
        env = self._clean_env()
        env["DISPLAY"] = ":99"
        env["SHADE_HEADLESS"] = "1"
        self.assertEqual(self._resolved(env).stdout.strip(), "1")
        env = self._clean_env()
        env["SHADE_HEADLESS"] = "0"
        self.assertEqual(self._resolved(env).stdout.strip(), "0")

    def test_resolution_happens_before_the_browser_install(self):
        src = SCRIPT.read_text()
        self.assertLess(src.index("resolve_shade_headless_default\n"),
                        src.index("install chromium $shell_flag"))

    def test_resolved_value_is_exported_to_the_mint(self):
        self.assertIn("export SHADE_HEADLESS", self._function_source())


class ParitySummaryWindowedMintJobsTests(unittest.TestCase):
    def test_windowed_mints_run_one_at_a_time(self):
        src = SCRIPT.read_text()
        self.assertIn("0|false) mint_jobs=1 ;;", src)

    def test_a_failed_windowed_boot_retries_twice_before_skipping(self):
        src = SCRIPT.read_text()
        self.assertIn("if ! mint_once; then", src)
        self.assertEqual(src.count("mint_once"), 4)


class ParitySummaryScriptContractTests(unittest.TestCase):
    """Static contract checks on the entrypoint itself."""

    def test_script_is_executable(self):
        self.assertTrue(os.access(SCRIPT, os.X_OK))

    def test_summary_line_format(self):
        src = SCRIPT.read_text()
        self.assertIn('PARITY-SUMMARY {"expected"', src)
        for key in ("executed", "exact", "strict", "near", "defer", "skip",
                    "fail", "missing"):
            self.assertIn(key, src)

    def test_exit0_requires_all_passed(self):
        src = SCRIPT.read_text()
        self.assertIn('[ "$executed" -eq "$EXPECTED" ]', src)
        self.assertIn('[ "$((exact+strict+near))" -eq "$EXPECTED" ]', src)
        self.assertIn('[ "$fail" -eq 0 ]', src)

    def test_bash_syntax(self):
        r = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_stale_report_cleared_before_render(self):
        src = SCRIPT.read_text()
        self.assertIn("rm -f \"$ROOT/parity/out/$case.parity-summary.report.json\"",
                      src)


if __name__ == "__main__":
    unittest.main()
