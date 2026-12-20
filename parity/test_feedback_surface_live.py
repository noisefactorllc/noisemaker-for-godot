#!/usr/bin/env python3
"""Live RenderingDevice tests for double-buffered user surfaces (GAP-053).

Covers the parts of the contract that need a real device: ping-pong allocation
for an undeclared feedback surface, sink submission and snapshot readback
through the active read half, PNG capture, and a flat non-feedback surface
continuing to resolve. The GPU-free plan and resolution checks run in
test_feedback_surfaces.py.
"""

import os
import unittest
from pathlib import Path

try:
    from parity.windowed import run_windowed
except ImportError:  # direct discovery (unittest discover -s parity)
    from windowed import run_windowed

REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))
PROBE = REPO / "parity" / "feedback_surface_probe.gd"


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class LiveFeedbackSurfaceTests(unittest.TestCase):
    """Live probe (needs a real window + device)."""

    def test_undeclared_feedback_surface_allocates_presents_and_snapshots(self):
        result = run_windowed(
            [str(GODOT), "--path", str(REPO / "godot"), "--script", str(PROBE),
             "--position", "5000,5000"],
            capture_output=True, text=True, timeout=120,
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("FEEDBACK_SURFACE_TEST: PASS", output, output)
        self.assertNotIn("SCRIPT ERROR", output, output)
        self.assertNotIn("render surface missing", output, output)


if __name__ == "__main__":
    unittest.main()
