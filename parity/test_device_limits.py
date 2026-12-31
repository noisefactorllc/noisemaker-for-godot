#!/usr/bin/env python3
"""Live RenderingDevice coverage for texture and MRT limit handling."""

import os
import subprocess
import tempfile
import textwrap
import unittest
try:
    from parity.windowed import run_windowed, no_display_reason
except ImportError:  # direct discovery (unittest discover -s parity)
    from windowed import run_windowed, no_display_reason
from pathlib import Path

try:
    from parity.godot_floor_noise import without_engine_exit_noise
except ImportError:  # direct discovery (unittest discover -s parity)
    from godot_floor_noise import without_engine_exit_noise


REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))
PROBE = REPO / "parity" / "device_limits_probe.gd"


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class DeviceLimitTests(unittest.TestCase):
    def test_device_limits_are_probed_and_applied_to_a_live_mrt_render(self):
        result = run_windowed(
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
        # Only a missing display server skips: that is an environment fact, not
        # a regression, and the device probe never ran. Any other non-zero exit
        # keeps flowing into the assertions below.
        if result.returncode != 0:
            reason = no_display_reason(output)
            if reason:
                raise unittest.SkipTest(f"runner has no display server: {reason}")
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("DEVICE_LIMITS_TEST: PASS", output, output)
        self.assertNotIn("ERROR:", without_engine_exit_noise(output), output)
        self.assertNotIn("SCRIPT ERROR", output, output)


def _headless_godot(script: str):
    with tempfile.TemporaryDirectory(prefix="nm-device-limits-") as tmp:
        path = Path(tmp) / "device_limits_unit.gd"
        path.write_text(textwrap.dedent(script))
        return subprocess.run(
            [
                str(GODOT),
                "--headless",
                "--path",
                str(REPO / "godot"),
                "--script",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class DeviceLimitUnitTests(unittest.TestCase):
    """Volume-size clamping under limits the live probe cannot reach.

    The live probe only ever sees one real device limit, so the small-budget
    corner - a square texel limit below 16*16 - is unreachable there. These
    cases call the same backend methods headless (they need no
    RenderingDevice) and pin the invariant the atlas depends on: the result is
    a power of two, never exceeds the requested size, and its square never
    exceeds the limit.
    """

    def test_volume_size_clamp_stays_inside_any_texture_limit(self):
        result = _headless_godot(
            '''
            extends SceneTree

            const Backend := preload("res://addons/noisemaker/runtime/nm_backend.gd")

            var failures := []

            func _init() -> void:
                var limits := [16, 64, 100, 225, 256, 1024, 16384]
                var values := [4, 8, 12, 16, 20, 64, 65, 100, 128, 300]
                for limit in limits:
                    for value in values:
                        var backend = Backend.new()
                        var got = backend.call("_clamp_volume_size", value, limit)
                        if got > value:
                            failures.append("grew %s past the requested %s at limit %s" % [got, value, limit])
                        if float(got) * float(got) > float(limit):
                            failures.append("%s texels exceed the limit %s (value %s)" % [got, limit, value])
                        if value * value > limit and got > 1 and int(got) & int(got - 1) != 0:
                            failures.append("%s is not a power of two (value %s, limit %s)" % [got, value, limit])
                        if value * value <= limit and got != value:
                            failures.append("%s shrank under a limit %s that already fits it" % [value, limit])
                        var graph := {"passes": [{"uniforms": {
                            "volumeSize": value,
                            "volumeSize_chain_0": value,
                            "volumeSize_node_3": value,
                            "unrelated": value,
                        }}], "textures": {}}
                        backend.call("_clamp_graph_volume_sizes", graph, limit)
                        var uniforms: Dictionary = graph["passes"][0]["uniforms"]
                        for key in ["volumeSize", "volumeSize_chain_0", "volumeSize_node_3"]:
                            if uniforms[key] != got:
                                failures.append("graph clamp %s=%s differs from %s (value %s)" % [
                                    key, uniforms[key], got, value,
                                ])
                        if uniforms["unrelated"] != value:
                            failures.append("graph clamp rewrote an unrelated uniform at value %s" % value)
                # Unknown and non-positive limits must pass the value through.
                var backend = Backend.new()
                for limit in [0, -8]:
                    for value in [12, 128]:
                        if backend.call("_clamp_volume_size", value, limit) != value:
                            failures.append("value %s changed under unknown limit %s" % [value, limit])
                # Non-numeric sizes keep their historical pass-through.
                if backend.call("_clamp_volume_size", "64", 1024) != "64":
                    failures.append("a non-numeric volume size was rewritten")
                if failures:
                    for failure in failures:
                        print("  FAIL ", failure)
                    printerr("DEVICE_LIMITS_UNIT_TEST: FAIL")
                    quit(1)
                    return
                print("DEVICE_LIMITS_UNIT_TEST: PASS")
                quit(0)
            '''
        )
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("DEVICE_LIMITS_UNIT_TEST: PASS", output, output)
        self.assertNotIn("  FAIL ", output, output)


if __name__ == "__main__":
    unittest.main()
