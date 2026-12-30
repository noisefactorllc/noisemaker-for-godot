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
import re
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


# A dimension is a plain decimal integer. int() would also accept "1_6",
# "+16" and full-width digits, turning a corrupted log line into a plausible
# but fabricated size, so values are checked as text before conversion.
_DIM = re.compile(r"-?[0-9]+\Z")


def _parse_texdims(log):
    """{case_name: {tex_id: (w, h)}} from the probe's NM_TEXDIM lines.

    A log is read as evidence, so it can be truncated or noisy: a dimension
    line that is incomplete, non-numeric, or printed before any NM_CASE is
    data the run never produced. Those lines are skipped instead of raising,
    so a stalled or noisy launch still reports the sizes it did print and the
    suite fails on the missing case rather than on a parser traceback.
    """
    dims = {}
    case = None
    for line in log.splitlines():
        if line.startswith("NM_CASE name="):
            case = line[len("NM_CASE name="):].split(" ", 1)[0]
            dims.setdefault(case, {})
        elif line.startswith("NM_TEXDIM tex="):
            fields = {}
            malformed = False
            for part in line.split()[1:]:
                key, sep, value = part.partition("=")
                if not sep or not key:
                    malformed = True
                    break
                fields[key] = value
            if malformed or not {"tex", "w", "h"}.issubset(fields):
                continue
            if case is None or not fields["tex"]:
                continue
            if not (_DIM.match(fields["w"]) and _DIM.match(fields["h"])):
                continue
            try:
                size = (int(fields["w"]), int(fields["h"]))
            except ValueError:
                continue
            dims.setdefault(case, {})[fields["tex"]] = size
    return dims


# A runner with no display server cannot serve the windowed render at all;
# the failure names the display, not the function-sizing contract, so skip
# instead of reporting a false regression.
NO_DISPLAY_MARKERS = (
    "all display drivers failed",
    "Unable to create DisplayServer",
    "Can't create the Wayland display server",
    "Could not initialize the Wayland thread",
)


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
            if result.returncode != 0 and any(
                    marker in log for marker in NO_DISPLAY_MARKERS):
                raise unittest.SkipTest(
                    "no display server available for the windowed render")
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


class TexdimParsingTests(unittest.TestCase):
    """The log parser is pure, so its edge cases need no engine."""

    def test_well_formed_lines_are_grouped_by_case(self):
        dims = _parse_texdims(
            "NM_CASE name=a\n"
            "NM_TEXDIM tex=t1 w=16 h=32\n"
            "NM_CASE name=b\n"
            "NM_TEXDIM tex=t2 w=-4 h=0\n")
        self.assertEqual(dims, {"a": {"t1": (16, 32)}, "b": {"t2": (-4, 0)}})

    def test_case_line_without_trailing_fields_is_kept(self):
        self.assertEqual(_parse_texdims("NM_CASE name=only"), {"only": {}})
        self.assertEqual(
            _parse_texdims("NM_CASE name=only other NM_TEXDIM tex=t w=1 h=1"),
            {"only": {}})

    def test_malformed_dimension_lines_are_skipped(self):
        for bad in (
            "NM_TEXDIM tex=t w=16",          # missing h
            "NM_TEXDIM tex=t h=16",          # missing w
            "NM_TEXDIM w=16 h=16",           # missing tex
            "NM_TEXDIM tex=t w= h=16",       # empty value
            "NM_TEXDIM tex=t w=16 h=high",   # non-numeric
            "NM_TEXDIM tex=t w=16 h=",       # empty h
            "NM_TEXDIM tex=t junk w=16 h=16",  # field without '='
            "NM_TEXDIM tex= w=16 h=16",      # empty tex id
            "NM_TEXDIM  =16 h=16",           # empty key
        ):
            with self.subTest(line=bad):
                self.assertEqual(
                    _parse_texdims(f"NM_CASE name=a\n{bad}\n"), {"a": {}})

    def test_dimension_line_before_any_case_is_ignored(self):
        self.assertEqual(_parse_texdims("NM_TEXDIM tex=t w=16 h=16"), {})

    def test_last_value_for_a_texture_wins_and_noise_is_tolerated(self):
        dims = _parse_texdims(
            "Engine noise\n"
            "NM_CASE name=a\n"
            "NM_TEXDIM tex=t w=16 h=16\n"
            "libXcursor.so.1: cannot open shared object file\n"
            "NM_TEXDIM tex=t w=32 h=32\n"
            "NM_TEXDIM tex=u w=8 h=not=an=int\n")
        self.assertEqual(dims, {"a": {"t": (32, 32)}})

    def test_empty_log_parses_to_nothing(self):
        self.assertEqual(_parse_texdims(""), {})
        self.assertEqual(_parse_texdims("\n\n  \n"), {})

    def test_non_decimal_numeric_spellings_are_not_read_as_sizes(self):
        # int() alone would read each of these as a number, reporting a size
        # the engine never printed.
        for bad in ("1_6", "+16", "\uff11\uff16", "0b10000", "1_000", "16.0"):
            with self.subTest(value=bad):
                self.assertEqual(
                    _parse_texdims(f"NM_CASE name=a\nNM_TEXDIM tex=t w={bad} h=16\n"),
                    {"a": {}})
                self.assertEqual(
                    _parse_texdims(f"NM_CASE name=a\nNM_TEXDIM tex=t w=16 h={bad}\n"),
                    {"a": {}})

    def test_signed_and_zero_dimensions_are_still_accepted(self):
        # The probe prints ints from Vector2i, so a negative or zero axis is
        # reported rather than dropped; the suite compares it like any other.
        self.assertEqual(
            _parse_texdims("NM_CASE name=a\nNM_TEXDIM tex=t w=-4 h=0\n"),
            {"a": {"t": (-4, 0)}})

    def test_empty_case_name_does_not_merge_into_the_previous_case(self):
        # An empty name must not become a bucket that later lines overwrite.
        dims = _parse_texdims(
            "NM_CASE name=a\n"
            "NM_TEXDIM tex=t w=1 h=1\n"
            "NM_CASE name=\n"
            "NM_TEXDIM tex=t w=2 h=2\n")
        self.assertEqual(dims, {"a": {"t": (1, 1)}, "": {"t": (2, 2)}})

    def test_crlf_and_trailing_whitespace_do_not_hide_sizes(self):
        self.assertEqual(
            _parse_texdims("NM_CASE name=a\r\nNM_TEXDIM tex=t w=16 h=32\r\n"),
            {"a": {"t": (16, 32)}})
        self.assertEqual(
            _parse_texdims("NM_CASE name=a\nNM_TEXDIM tex=t w=16 h=32   \n"),
            {"a": {"t": (16, 32)}})

    def test_repeated_key_takes_the_last_occurrence(self):
        self.assertEqual(
            _parse_texdims("NM_CASE name=a\nNM_TEXDIM tex=t w=1 w=2 h=3\n"),
            {"a": {"t": (2, 3)}})

    def test_every_case_declares_a_usable_size_pair(self):
        # The suite's premise: each case sizes one texture to a positive
        # even width and expects exactly that (w, h) allocation.
        for name, _, _, frames, matches, expected in CASES:
            with self.subTest(case=name):
                self.assertGreater(frames, 0)
                self.assertEqual(len(expected), 2)
                self.assertTrue(all(isinstance(v, int) and v > 0 for v in expected))
                self.assertIsInstance(matches(f"prefix_{name}_suffix"), bool)


if __name__ == "__main__":
    unittest.main()
