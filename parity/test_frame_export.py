#!/usr/bin/env python3
"""Output-sink contracts and live asynchronous frame export."""

import os
import subprocess
import unittest
from pathlib import Path

try:
    from parity.godot_floor_noise import without_engine_exit_noise
except ImportError:  # direct discovery (unittest discover -s parity)
    from godot_floor_noise import without_engine_exit_noise

try:
    from parity.windowed import no_display_reason
except ImportError:  # direct discovery (unittest discover -s parity)
    from windowed import no_display_reason


REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))
PROBE = REPO / "parity" / "frame_export_probe.gd"
UNIT_PROBE = REPO / "parity" / "output_runtime_test.gd"


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class FrameExportTests(unittest.TestCase):
    def test_sink_manager_and_bounded_queue_contracts(self):
        result = subprocess.run(
            [
                str(GODOT),
                "--headless",
                "--path",
                str(REPO / "godot"),
                "--script",
                str(UNIT_PROBE),
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )

        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("OUTPUT_RUNTIME_TEST: PASS", output, output)
        self.assertNotIn("ERROR:", without_engine_exit_noise(output), output)

    def test_async_readback_preserves_metadata_and_premultiplies(self):
        result = subprocess.run(
            [
                str(GODOT),
                "--path",
                str(REPO / "godot"),
                "--script",
                str(PROBE),
                "--position",
                "5000,5000",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )

        output = result.stdout + result.stderr
        # Only a missing display server skips: the readback probe never ran, so
        # its absence is an environment fact, not a regression. Any other
        # non-zero exit keeps flowing into the assertions below.
        if result.returncode != 0:
            reason = no_display_reason(output)
            if reason:
                raise unittest.SkipTest(f"runner has no display server: {reason}")
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("FRAME_EXPORT_TEST: PASS", output, output)
        self.assertNotIn("ERROR:", without_engine_exit_noise(output), output)


if __name__ == "__main__":
    unittest.main()
