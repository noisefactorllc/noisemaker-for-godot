#!/usr/bin/env python3
"""GAP-048 windowed suite: a function-valued stateSize, volumeSize or zoom
must size textures and render exactly as its fixed (xN) program.

Each case renders the function program and its fixed program through the
add-on's Orchestrator and nm_backend.gd in a windowed engine (RenderingDevice
required), then compares the last frames pixel-for-pixel and the allocated
texture dimensions against the reference's expected sizes:

  1. pointsEmit(stateSize: () => 128) allocates 128x128 particle state.
  2. noise3d(volumeSize: () => 16) allocates a 16x256 volume atlas.
  3. reactionDiffusion(zoom: () => 4) allocates 32x32 state at 128x128.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path

try:
    from parity.windowed import run_windowed
except ImportError:  # direct discovery (unittest discover -s parity)
    from windowed import run_windowed

REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))
PROBE = str(REPO / "parity" / "function_texture_size_probe.gd")

# name, function DSL, fixed DSL, frames, texture-id filter, expected (w, h)
CASES = [
    (
        "stateSize",
        'search synth, filter, render, points, mixer\n'
        'perlin(scale: 35, colorMode: rgb).write(o1)\n'
        'noise(scaleX: 80, scaleY: 80, seed: 5, speed: 30)'
        '.subchain(name: "agents", id: "agbasecolor") { '
        '.pointsEmit(stateSize: () => 128)'
        '.physarum(diffuseTex: read(o1))'
        '.pointsRender(density: 50, intensity: 80) }.write(o0)\n'
        'render(o0)\n',
        'search synth, filter, render, points, mixer\n'
        'perlin(scale: 35, colorMode: rgb).write(o1)\n'
        'noise(scaleX: 80, scaleY: 80, seed: 5, speed: 30)'
        '.subchain(name: "agents", id: "agbasecolor") { '
        '.pointsEmit(stateSize: x128)'
        '.physarum(diffuseTex: read(o1))'
        '.pointsRender(density: 50, intensity: 80) }.write(o0)\n'
        'render(o0)\n',
        120,
        lambda tex: tex.startswith("global_xyz"),
        (128, 128),
    ),
    (
        "volumeSize",
        'search synth3d, render\n'
        'noise3d(volumeSize: () => 16, seed: 1).render3d().write(o0)\n'
        'render(o0)\n',
        'search synth3d, render\n'
        'noise3d(volumeSize: x16, seed: 1).render3d().write(o0)\n'
        'render(o0)\n',
        2,
        lambda tex: "volumeCache" in tex,
        (16, 256),
    ),
    (
        "zoom",
        'search synth\n'
        'reactionDiffusion(zoom: () => 4, seed: 1).write(o0)\n'
        'render(o0)\n',
        'search synth\n'
        'reactionDiffusion(zoom: x4, seed: 1).write(o0)\n'
        'render(o0)\n',
        10,
        lambda tex: "rd_state" in tex,
        (32, 32),
    ),
]


def _parse_texdims(log):
    """{case_name: {tex_id: (w, h)}} from the probe's NM_TEXDIM lines."""
    dims = {}
    case = None
    for line in log.splitlines():
        if line.startswith("NM_CASE name="):
            case = line.split("name=", 1)[1].split(" ", 1)[0]
            dims.setdefault(case, {})
        elif line.startswith('NM_TEXDIM tex='):
            fields = dict(p.split("=", 1) for p in line.split()[1:])
            dims.setdefault(case, {})[fields["tex"]] = (
                int(fields["w"]), int(fields["h"]))
    return dims


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class FunctionTextureSizeTests(unittest.TestCase):
    def test_function_sized_programs_match_fixed_programs(self):
        with tempfile.TemporaryDirectory(prefix="nm-fn-texsize-") as tmp:
            root = Path(tmp)
            entries = []
            for name, fn_dsl, fixed_dsl, frames, _, _ in CASES:
                for kind, dsl in (("fn", fn_dsl), ("fixed", fixed_dsl)):
                    dsl_path = root / f"{name}_{kind}.dsl"
                    dsl_path.write_text(dsl)
                    entries.append({
                        "name": f"{name}_{kind}",
                        "dsl": str(dsl_path),
                        "out": str(root / f"{name}_{kind}.png"),
                        "size": 128,
                        "frames": frames,
                    })
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps({"entries": entries}))
            result = run_windowed(
                [
                    str(GODOT),
                    "--path", str(REPO / "godot"),
                    "--script", PROBE,
                    "--position", "5000,5000",
                    "--", "--batch-manifest", str(manifest),
                ],
                capture_output=True, text=True, timeout=280,
            )
            log = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, log)
            for entry in entries:
                self.assertIn(f'NM_FNCASE name={entry["name"]} ok=true', log, log)

            frames_png = {entry["name"]: entry["out"] for entry in entries}
            dims = _parse_texdims(log)
            for name, _, _, _, matches, expected in CASES:
                fn_key, fixed_key = f"{name}_fn", f"{name}_fixed"
                with self.subTest(case=name):
                    # Texture sizes: every matching texture id allocates at the
                    # expected size, identically in both programs.
                    fn_dims = {t: d for t, d in dims.get(fn_key, {}).items()
                               if matches(t)}
                    fixed_dims = {t: d for t, d in dims.get(fixed_key, {}).items()
                                  if matches(t)}
                    self.assertTrue(fn_dims, f"no matching texture for {name}: {dims}")
                    self.assertEqual(fn_dims, fixed_dims,
                                     f"{name}: texture sizes diverge")
                    self.assertIn(expected, set(fn_dims.values()),
                                  f"{name}: no texture at {expected}: {fn_dims}")

                    # Last frames: identical RGB pixels.
                    from PIL import Image
                    fn_img = Image.open(frames_png[fn_key]).convert("RGB")
                    fixed_img = Image.open(frames_png[fixed_key]).convert("RGB")
                    self.assertEqual(fn_img.size, fixed_img.size, name)
                    fn_bytes, fixed_bytes = fn_img.tobytes(), fixed_img.tobytes()
                    differing = sum(
                        1 for a, b in zip(fn_bytes, fixed_bytes) if a != b)
                    self.assertEqual(
                        differing, 0,
                        f"{name}: {differing} differing RGB bytes of {len(fn_bytes)}")


if __name__ == "__main__":
    unittest.main()
