"""scripts/test runs the windowed suites with --godot-windowed.

The windowed suites (GODOT_WINDOWED) need a Godot binary with a window and a
GPU. --godot-windowed runs exactly that group through run_unittest, which
fails on any failure, error, skip or empty run, and it fails by name when no
usable Godot binary is given. These checks run scripts/test without a Godot.
"""

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "test"


def run_script(*args, godot=None, pythonpath=None):
    env = {key: value for key, value in os.environ.items()
           if key not in ("GODOT", "NM_CHANGED_FILES", "NM_SHARD_COUNT", "NM_SHARD_INDEX")}
    if godot is not None:
        env["GODOT"] = godot
    if pythonpath is not None:
        env["PYTHONPATH"] = pythonpath
    # scripts/test checks the python3 on PATH; use the interpreter running this suite.
    env["PATH"] = os.pathsep.join([str(Path(sys.executable).parent), env.get("PATH", "")])
    return subprocess.run([str(SCRIPT), *args], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=180)


class WindowedModeTests(unittest.TestCase):

    def test_windowed_mode_without_godot_fails_by_name(self):
        result = run_script("--godot-windowed")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("--godot-windowed needs GODOT=", result.stderr)

    def test_windowed_mode_with_a_missing_binary_fails_by_name(self):
        result = run_script("--godot-windowed", godot=str(ROOT / "no-such-godot"))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("GODOT is not an executable file", result.stderr)

    def test_windowed_mode_runs_every_windowed_suite_and_fails_when_godot_fails(self):
        # A stand-in Godot that exits 1 makes every windowed suite fail. The
        # mode must run them all, report a non-empty run and exit 1.
        text = SCRIPT.read_text()
        group = re.search(r"^GODOT_WINDOWED=\(\n(.*?)^\)", text, re.S | re.M)
        self.assertIsNotNone(group, "scripts/test defines no GODOT_WINDOWED group")
        entries = group.group(1).split()
        self.assertTrue(entries)
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "godot"
            stub.write_text("#!/bin/sh\nexit 1\n")
            stub.chmod(0o755)
            # Stand-in numpy and PIL packages let the interpreter resolution
            # (parity/ensure_compare_python.sh) settle on this python3 without
            # provisioning parity/.venv over the network.
            for package in ("numpy", "PIL"):
                (Path(tmp) / package).mkdir()
                (Path(tmp) / package / "__init__.py").write_text("")
            result = run_script("--godot-windowed", godot=str(stub), pythonpath=tmp)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output[-4000:])
        # The mode names the interpreter it resolved: parity/.venv's python
        # when the checkout has one, else this python3.
        chosen = re.search(r"^== Godot windowed suites \(python: (.+)\)$", output, re.M)
        self.assertIsNotNone(chosen, output[-4000:])
        self.assertTrue(chosen.group(1).endswith(("python3", "python", "python.exe")), chosen.group(1))
        ran = re.search(r"^SUMMARY: ran=(\d+) ", output, re.M)
        self.assertIsNotNone(ran, output[-4000:])
        self.assertGreater(int(ran.group(1)), 0)
        for entry in entries:
            module = entry.split(".")[1]
            # A suite that cannot import shows as unittest's _FailedTest.
            self.assertRegex(output, rf"\((?:parity\.{module}\.|unittest\.loader\._FailedTest\.{module}\))",
                             f"{entry} did not run")

    def test_windowed_mode_runs_the_windowed_group_through_run_unittest(self):
        text = SCRIPT.read_text()
        body = re.search(r"^run_godot_windowed\(\) \{\n(.*?)^\}", text, re.S | re.M)
        self.assertIsNotNone(body, "scripts/test defines no run_godot_windowed")
        self.assertIn('select_suites "${GODOT_WINDOWED[@]}"', body.group(1))
        self.assertRegex(body.group(1), r'run_unittest "\$\{godot_windowed\[@\]\}"')
        self.assertRegex(text, r"(?m)^\t--godot-windowed\)\n\t\trun_godot_windowed\n")

    def test_windowed_mode_runs_under_the_comparator_interpreter(self):
        # The windowed suites import numpy and pillow (test_tiled_render), which
        # parity/README.md keeps in parity/.venv. The mode resolves that
        # interpreter with the comparator's own resolver before it runs the
        # group, and runs the group under it, so it needs no extra environment.
        text = SCRIPT.read_text()
        body = re.search(r"^run_godot_windowed\(\) \{\n(.*?)^\}", text, re.S | re.M).group(1)
        resolve = body.find('source "$ROOT/parity/ensure_compare_python.sh" "$ROOT"')
        run = body.find('UNITTEST_PYTHON="$PY" run_unittest "${godot_windowed[@]}"')
        self.assertGreaterEqual(resolve, 0, "run_godot_windowed does not resolve the comparator interpreter")
        self.assertGreater(run, resolve, "the windowed group does not run under the resolved interpreter")
        self.assertIn('"${UNITTEST_PYTHON:-python3}" -c', text)
        # The other groups keep python3 on PATH.
        for group in ("run_engine_free", "run_godot_headless"):
            other = re.search(rf"^{group}\(\) \{{\n(.*?)^\}}", text, re.S | re.M)
            self.assertIsNotNone(other, group)
            self.assertNotIn("UNITTEST_PYTHON", other.group(1), group)


if __name__ == "__main__":
    unittest.main()
