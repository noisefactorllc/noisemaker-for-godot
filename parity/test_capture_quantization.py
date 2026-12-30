#!/usr/bin/env python3
"""Capture quantization conforms to the reference capture spec.

Image.set_pixel truncates on RGBA8 (0.5 -> 127), which would bias every
float-surface candidate PNG 1 LSB low on about half the pixels. This suite
runs the real nm_backend._capture_byte used by _snapshot_surface and judges
its bytes against a Python transliteration of the reference capture spec
(JS Math.round(v*255): half-up on exact f64, clamped to [0,255]). It also
asserts the truncation discriminators (0.5 -> 127, 0.253 -> 64) do not occur.
Like test_kit_playback.py, the suite fails loudly when no Godot binary is
available instead of passing as a vacuous 0-test run.
"""

import math
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
PROBE = REPO / "parity" / "capture_quantization_probe.gd"


def _godot():
    env = os.environ.get("GODOT")
    if env:
        return Path(env)
    for name in ("Godot", "godot", "Godot4", "godot4"):
        found = shutil.which(name)
        if found:
            return Path(found)
    candidate = Path("/Applications/Godot.app/Contents/MacOS/Godot")
    return candidate if candidate.exists() else None


def _oracle(i):
    v = i / 20000.0
    # JS Math.round is half-up on the exact f64 v*255; clamp like the
    # reference's Math.max(0, Math.min(255, ...)).
    return min(255, max(0, math.floor(v * 255.0 + 0.5)))


# Saturation edges emitted by the probe as QUANT_EDGE lines. Mirrors the
# reference exactly: Math.max(0, Math.min(255, Math.round(v*255))), where
# Math.round(NaN) is NaN and the byte-buffer store turns it into 0.
EDGE_VALUES = [
    -math.inf, -1.0, -0.5, -0.002, 0.0, 0.0019, 1.0, 1.001, 1.5, 2.0, 255.0,
    1e15, 3.617008641903834e16, 1e20, math.inf, math.nan,
]


def _edge_oracle(v):
    if math.isnan(v):
        return 0
    # Clamp in float first: this is what the reference's Math.min/Math.max do,
    # and math.floor(inf) raises instead of saturating.
    return math.floor(min(255.0, max(0.0, v * 255.0 + 0.5)))


class CaptureQuantizationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.godot = _godot()
        if cls.godot is None:
            # As test_kit_playback.py: fail loudly,
            # never pass as a vacuous 0-test run.
            raise RuntimeError(
                "capture quantization gate requires a Godot binary "
                "(set GODOT or put godot/Godot on PATH)"
            )

    def test_capture_byte_matches_reference_math_round(self):
        result = subprocess.run(
            [
                str(self.godot),
                "--headless",
                "--path",
                str(REPO / "godot"),
                "--script",
                str(PROBE),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )

        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        pairs = {
            int(m.group(1)): int(m.group(2))
            for m in re.finditer(r"^QUANT (\d+) (\d+)$", output, re.M)
        }
        self.assertEqual(
            len(pairs), 20001, f"probe emitted {len(pairs)} of 20001 points: {output[-400:]}"
        )
        mismatches = {i: b for i, b in pairs.items() if b != _oracle(i)}
        self.assertEqual(
            mismatches, {}, f"{len(mismatches)} bytes deviate from the reference capture spec"
        )
        # Defect discriminators (Image.set_pixel truncation must not occur):
        self.assertEqual(pairs[10000], 128, "0.5 must quantize to 128, not the truncation value 127")
        self.assertEqual(pairs[5060], 65, "0.253 must quantize to 65, not the truncation value 64")

    def test_capture_byte_saturates_like_reference(self):
        """Out-of-range inputs must clamp after rounding, matching the reference.

        The 0..1 sweep above cannot catch an int-conversion overflow: floori()
        saturates to INT64_MIN once v*255+0.5 exceeds 2^63 (v > ~3.6e16), which
        an int-side clamp then pins to 0 instead of 255.
        """
        result = subprocess.run(
            [
                str(self.godot),
                "--headless",
                "--path",
                str(REPO / "godot"),
                "--script",
                str(PROBE),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        edges = {
            int(m.group(1)): int(m.group(2))
            for m in re.finditer(r"^QUANT_EDGE (\d+) (\d+)$", output, re.M)
        }
        self.assertEqual(
            len(edges), len(EDGE_VALUES), f"probe emitted {len(edges)} of {len(EDGE_VALUES)} edges"
        )
        for i, v in enumerate(EDGE_VALUES):
            self.assertEqual(edges[i], _edge_oracle(v), f"_capture_byte({v!r})")
        # Named discriminators: the int64 overflow collapse and the float clamp.
        self.assertEqual(edges[13], 255, "1e20 must saturate to 255, not collapse to 0")
        self.assertEqual(edges[14], 255, "+INF must saturate to 255")
        self.assertEqual(edges[0], 0, "-INF must saturate to 0")
        self.assertEqual(edges[15], 0, "NaN must store as 0, as the reference byte buffer does")


if __name__ == "__main__":
    unittest.main()
