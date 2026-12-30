#!/usr/bin/env python3
"""Live GPU smoke coverage for the formerly missing Godot effect cohort."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
try:
    from parity.windowed import run_windowed
except ImportError:  # direct discovery (unittest discover -s parity)
    from windowed import run_windowed

try:
    from parity.godot_floor_noise import without_engine_exit_noise
except ImportError:  # direct discovery (unittest discover -s parity)
    from godot_floor_noise import without_engine_exit_noise


REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))
RENDERER = "res://addons/noisemaker/tools/render_graph.gd"
CONTENT_PROBE = REPO / "parity" / "image_content_probe.gd"
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
SEARCH = "search synth, filter, render, points, mixer, classicNoisedeck, synth3d, filter3d\n\n"
PROGRAMS = {
    "kaleido": "noise().kaleido().write(o0)",
    "shapes3d": "shapes3d().write(o0)",
    "grade": "noise().grade().write(o0)",
    "lensWarp": "noise().lensWarp().write(o0)",
    "pixelSort": "noise().pixelSort().write(o0)",
    "wormhole": "noise().wormhole().write(o0)",
    "attractor": "noise().pointsEmit(stateSize: x64).attractor().pointsRender(density: 100).write(o0)",
    "buddhabrot": "noise().pointsEmit(stateSize: x64).buddhabrot().pointsRender(density: 100).write(o0)",
    "dla": "noise().pointsEmit(stateSize: x64).dla().pointsRender(density: 100).write(o0)",
    "flock": "noise().pointsEmit(stateSize: x64).flock().pointsRender(density: 100).write(o0)",
    "hydraulic": "noise().pointsEmit(stateSize: x64).hydraulic().pointsRender(density: 100).write(o0)",
    "lenia": "noise().pointsEmit(stateSize: x64).lenia().pointsRender(density: 100).write(o0)",
    "life": "noise().pointsEmit(stateSize: x64).life().pointsRender(density: 100).write(o0)",
    "physarum": "noise().pointsEmit(stateSize: x64).physarum().pointsRender(density: 100).write(o0)",
    "physical": "noise().pointsEmit(stateSize: x64).physical().pointsRender(density: 100).write(o0)",
    "loop": "noise().loopBegin().blur().loopEnd().write(o0)",
    "mesh": "meshLoader().meshRender().write(o0)",
    "renderCubemap3d": "noise3d(volumeSize: x16).renderCubemap3d().write(o0)",
    "renderCubemapSurface": "noise3d(volumeSize: x16).renderCubemapSurface().write(o0)",
    "renderLit3d": "noise3d(volumeSize: x16).renderLit3d().write(o0)",
    "media": "media().write(o0)",
    "remap": "remap().write(o0)",
    "roll": "roll().write(o0)",
    "scope": "scope().write(o0)",
    "spectrum": "spectrum().write(o0)",
}


# A runner with no display server cannot serve the windowed render at all; the
# failure names the display, not the effect cohort, so skip instead of
# reporting a false regression.
NO_DISPLAY_MARKERS = (
    "all display drivers failed",
    "Unable to create DisplayServer",
    "Can't create the Wayland display server",
    "Could not initialize the Wayland thread",
)


def _write_rgba_png(path, width, height, pixel):
    """Write an RGBA8 PNG so probe edge cases need no imaging package."""
    import struct
    import zlib

    raw = bytearray()
    for y in range(height):
        raw.append(0)
        for x in range(width):
            raw.extend(bytes(pixel(x, y)))

    def chunk(tag, payload):
        return (struct.pack(">I", len(payload)) + tag + payload
                + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF))

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    path.write_bytes(PNG_SIGNATURE + chunk(b"IHDR", ihdr)
                     + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
                     + chunk(b"IEND", b""))


def _run_content_probe(manifest, timeout=30):
    """Run the content probe headlessly; it needs no device."""
    return subprocess.run(
        [
            str(GODOT),
            "--headless",
            "--path",
            str(REPO / "godot"),
            "--script",
            str(CONTENT_PROBE),
            "--",
            str(manifest),
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class MissingEffectsLiveTests(unittest.TestCase):
    def test_formerly_missing_effects_render_without_runtime_errors(self):
        with tempfile.TemporaryDirectory(prefix="nm-missing-effects-") as tmp:
            root = Path(tmp)
            entries = []
            for name, body in PROGRAMS.items():
                search = "search synth3d, render\n\n" if name.startswith("renderCube") or name == "renderLit3d" else SEARCH
                dsl = root / f"{name}.dsl"
                output = root / f"{name}.png"
                dsl.write_text(f"{search}{body}\n\nrender(o0)\n")
                entries.append({"name": name, "dsl": str(dsl), "out": str(output), "size": 32})

            manifest = root / "manifest.json"
            manifest.write_text(json.dumps({"entries": entries}))
            result = run_windowed(
                [
                    str(GODOT),
                    "--path",
                    str(REPO / "godot"),
                    "--script",
                    RENDERER,
                    "--position",
                    "5000,5000",
                    "--",
                    "--batch-manifest",
                    str(manifest),
                ],
                capture_output=True,
                text=True,
                timeout=90,
            )

            output_log = result.stdout + result.stderr
            if result.returncode != 0 and any(
                    marker in output_log for marker in NO_DISPLAY_MARKERS):
                raise unittest.SkipTest(
                    "no display server available for the windowed render")
            self.assertEqual(result.returncode, 0, output_log)
            self.assertNotIn("ERROR:", without_engine_exit_noise(output_log), output_log)
            self.assertNotIn("SCRIPT ERROR", output_log, output_log)
            for entry in entries:
                image = Path(entry["out"])
                self.assertTrue(image.is_file(), f"missing output for {entry['name']}\n{output_log}")
                self.assertEqual(image.read_bytes()[:8], b"\x89PNG\r\n\x1a\n", entry["name"])

            content_result = subprocess.run(
                [
                    str(GODOT),
                    "--headless",
                    "--path",
                    str(REPO / "godot"),
                    "--script",
                    str(CONTENT_PROBE),
                    "--",
                    str(manifest),
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
            content_log = content_result.stdout + content_result.stderr
            self.assertEqual(content_result.returncode, 0, content_log)
            self.assertIn("IMAGE_CONTENT_TEST: PASS", content_log, content_log)


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class ContentProbeManifestEdgeCaseTests(unittest.TestCase):
    """Manifest-shape edge cases of the content checker (no device needed).

    The probe is the only thing standing between a batch that wrote nothing
    and a green suite, so its own refusals are part of the contract.
    """

    def _run(self, manifest, timeout=30):
        return _run_content_probe(manifest, timeout=timeout)

    def _assert_refused(self, root, entries, fragment):
        manifest = self._manifest(root, json.dumps({"entries": entries}))
        try:
            result = self._run(manifest, timeout=15)
        except subprocess.TimeoutExpired:
            self.fail("content probe hung instead of refusing the manifest")
        log = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, log)
        self.assertNotIn("IMAGE_CONTENT_TEST: PASS", log, log)
        self.assertIn(fragment, log, log)

    def _manifest(self, root, payload):
        manifest = root / "manifest.json"
        manifest.write_text(payload)
        return manifest

    def test_missing_entries_key_is_refused_not_passed(self):
        with tempfile.TemporaryDirectory(prefix="nm-content-edge-") as tmp:
            manifest = self._manifest(Path(tmp), '{"entries_missing": []}')
            result = self._run(manifest)
            log = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, log)
            self.assertNotIn("IMAGE_CONTENT_TEST: PASS", log, log)

    def test_empty_entries_is_refused_not_passed(self):
        with tempfile.TemporaryDirectory(prefix="nm-content-edge-") as tmp:
            manifest = self._manifest(Path(tmp), '{"entries": []}')
            result = self._run(manifest)
            log = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0, log)
            self.assertNotIn("IMAGE_CONTENT_TEST: PASS", log, log)

    def test_non_list_entries_is_refused_and_exits(self):
        # A non-list iterable used to raise inside _init before quit(), so the
        # probe never terminated: the checker hung instead of refusing.
        for payload in ('{"entries": {"name": "media"}}',
                        '{"entries": 3}',
                        '{"entries": "media"}'):
            with self.subTest(payload=payload):
                with tempfile.TemporaryDirectory(prefix="nm-content-edge-") as tmp:
                    manifest = self._manifest(Path(tmp), payload)
                    result = self._run(manifest)
                    log = result.stdout + result.stderr
                    self.assertNotEqual(result.returncode, 0, log)
                    self.assertNotIn("IMAGE_CONTENT_TEST: PASS", log, log)

    def test_malformed_manifest_is_refused(self):
        with tempfile.TemporaryDirectory(prefix="nm-content-edge-") as tmp:
            manifest = self._manifest(Path(tmp), "not json")
            result = self._run(manifest)
            self.assertEqual(result.returncode, 1)
            self.assertIn("IMAGE_CONTENT_TEST: invalid manifest", result.stderr)

    def test_non_object_entry_is_named_and_failed(self):
        with tempfile.TemporaryDirectory(prefix="nm-content-edge-") as tmp:
            manifest = self._manifest(Path(tmp), '{"entries": ["media"]}')
            result = self._run(manifest)
            log = result.stdout + result.stderr
            self.assertEqual(result.returncode, 1, log)
            self.assertIn("IMAGE_CONTENT_TEST: FAIL", log, log)

    def test_loading_foreground_is_not_a_varying_image(self):
        # Only one pixel differs from the corner; a checker comparing against
        # a single sampled pixel would call this constant.
        with tempfile.TemporaryDirectory(prefix="nm-content-edge-") as tmp:
            root = Path(tmp)
            out = root / "varying.png"
            _write_rgba_png(out, 4, 4,
                            lambda x, y: (0, 0, 0, 255) if (x, y) != (2, 1)
                            else (255, 255, 255, 255))
            manifest = self._manifest(root, json.dumps({"entries": [
                {"name": "grade", "out": str(out), "size": 4}]}))
            result = self._run(manifest)
            log = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, log)
            self.assertIn("IMAGE_CONTENT_TEST: PASS entries=1", log, log)

    def test_constant_image_is_failed(self):
        with tempfile.TemporaryDirectory(prefix="nm-content-edge-") as tmp:
            root = Path(tmp)
            out = root / "constant.png"
            _write_rgba_png(out, 4, 4, lambda x, y: (7, 7, 7, 255))
            manifest = self._manifest(root, json.dumps({"entries": [
                {"name": "grade", "out": str(out), "size": 4}]}))
            result = self._run(manifest)
            log = result.stdout + result.stderr
            self.assertEqual(result.returncode, 1, log)
            self.assertIn("rendered a constant image", log, log)

    def test_wrong_dimensions_are_failed(self):
        with tempfile.TemporaryDirectory(prefix="nm-content-edge-") as tmp:
            root = Path(tmp)
            out = root / "square.png"
            _write_rgba_png(out, 4, 4,
                            lambda x, y: (x * 60, y * 60, 0, 255))
            manifest = self._manifest(root, json.dumps({"entries": [
                {"name": "grade", "out": str(out), "size": 8}]}))
            result = self._run(manifest)
            log = result.stdout + result.stderr
            self.assertEqual(result.returncode, 1, log)
            self.assertIn("dimensions=4x4 expected=8", log, log)

    def test_undeclared_zero_size_is_failed(self):
        # A missing "size" defaults to 0; a real render column must never
        # silently satisfy that default.
        with tempfile.TemporaryDirectory(prefix="nm-content-edge-") as tmp:
            root = Path(tmp)
            out = root / "render.png"
            _write_rgba_png(out, 4, 4,
                            lambda x, y: (x * 60, y * 60, 0, 255))
            manifest = self._manifest(root, json.dumps({"entries": [
                {"name": "grade", "out": str(out)}]}))
            result = self._run(manifest)
            log = result.stdout + result.stderr
            self.assertEqual(result.returncode, 1, log)
            self.assertIn("expected=0", log, log)

    def test_blank_fallback_must_be_black(self):
        # media/remap/roll legitimately fall back to black without input, but
        # a lit fallback must not pass as one.
        with tempfile.TemporaryDirectory(prefix="nm-content-edge-") as tmp:
            root = Path(tmp)
            black = root / "black.png"
            _write_rgba_png(black, 2, 2, lambda x, y: (0, 0, 0, 255))
            lit = root / "lit.png"
            _write_rgba_png(lit, 2, 2, lambda x, y: (255, 255, 255, 255))
            for name in ("media", "remap", "roll"):
                with self.subTest(name=name):
                    manifest = self._manifest(root, json.dumps({"entries": [
                        {"name": name, "out": str(black), "size": 2}]}))
                    result = self._run(manifest)
                    self.assertEqual(result.returncode, 0,
                                     result.stdout + result.stderr)

                    manifest = self._manifest(root, json.dumps({"entries": [
                        {"name": name, "out": str(lit), "size": 2}]}))
                    result = self._run(manifest)
                    log = result.stdout + result.stderr
                    self.assertEqual(result.returncode, 1, log)
                    self.assertIn("no-input fallback was not black", log, log)

    def test_mesh_background_clear_is_checked(self):
        with tempfile.TemporaryDirectory(prefix="nm-content-edge-") as tmp:
            root = Path(tmp)
            clear = root / "clear.png"
            _write_rgba_png(clear, 4, 4,
                            lambda x, y: (26, 26, 38, 255) if (x, y) != (3, 3)
                            else (90, 20, 20, 255))
            manifest = self._manifest(root, json.dumps({"entries": [
                {"name": "mesh", "out": str(clear), "size": 4}]}))
            result = self._run(manifest)
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)

            no_clear = root / "no-clear.png"
            _write_rgba_png(no_clear, 4, 4,
                            lambda x, y: (0, 0, 0, 255) if (x, y) != (3, 3)
                            else (90, 20, 20, 255))
            manifest = self._manifest(root, json.dumps({"entries": [
                {"name": "mesh", "out": str(no_clear), "size": 4}]}))
            result = self._run(manifest)
            log = result.stdout + result.stderr
            self.assertEqual(result.returncode, 1, log)
            self.assertIn("mesh background clear missing", log, log)

    def test_pass_line_reports_the_checked_entry_count(self):
        with tempfile.TemporaryDirectory(prefix="nm-content-edge-") as tmp:
            root = Path(tmp)
            entries = []
            for index in range(3):
                out = root / f"render{index}.png"
                _write_rgba_png(out, 2, 2,
                                lambda x, y: (x * 120, y * 120, 40, 255))
                entries.append({"name": f"grade{index}", "out": str(out),
                                "size": 2})
            manifest = self._manifest(root, json.dumps({"entries": entries}))
            result = self._run(manifest)
            log = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, log)
            self.assertIn("IMAGE_CONTENT_TEST: PASS entries=3", log, log)

    def test_null_size_is_refused_and_exits(self):
        # JSON null decodes to a null Variant, and int(null) has no constructor:
        # the cast raised inside _init before quit(), so the probe never
        # terminated and the checker hung instead of refusing.
        with tempfile.TemporaryDirectory(prefix="nm-content-edge-") as tmp:
            root = Path(tmp)
            out = root / "render.png"
            _write_rgba_png(out, 4, 4, lambda x, y: (x * 60, y * 60, 0, 255))
            self._assert_refused(
                root, [{"name": "grade", "out": str(out), "size": None}],
                "size is not an integer")

    def test_non_integer_size_is_refused(self):
        # bool is int-like in some languages and 3.7 truncates to 3, so both
        # must be refused by name rather than silently comparing to a width.
        with tempfile.TemporaryDirectory(prefix="nm-content-edge-") as tmp:
            root = Path(tmp)
            out = root / "render.png"
            _write_rgba_png(out, 4, 4, lambda x, y: (x * 60, y * 60, 0, 255))
            for size in (True, 4.9, "4", [4]):
                with self.subTest(size=size):
                    self._assert_refused(
                        root, [{"name": "grade", "out": str(out),
                                "size": size}],
                        "size is not an integer")

    def test_fractional_size_does_not_truncate_into_a_match(self):
        # 4.9 truncating to 4 would let a 4x4 render pass as an undeclared
        # size, so the refusal has to happen before any dimension compare.
        with tempfile.TemporaryDirectory(prefix="nm-content-edge-") as tmp:
            root = Path(tmp)
            out = root / "render.png"
            _write_rgba_png(out, 4, 4, lambda x, y: (x * 60, y * 60, 0, 255))
            self._assert_refused(
                root, [{"name": "grade", "out": str(out), "size": 4.9}],
                "size is not an integer")

    def test_every_bad_entry_is_reported_in_one_pass(self):
        # Entries after the first failure used to be skipped, so a batch could
        # hide a second, unrelated defect behind the first one.
        with tempfile.TemporaryDirectory(prefix="nm-content-edge-") as tmp:
            root = Path(tmp)
            constant = root / "constant.png"
            _write_rgba_png(constant, 4, 4, lambda x, y: (7, 7, 7, 255))
            good = root / "good.png"
            _write_rgba_png(good, 4, 4, lambda x, y: (x * 60, y * 60, 0, 255))
            manifest = self._manifest(root, json.dumps({"entries": [
                {"name": "first", "out": str(constant), "size": 4},
                {"name": "second", "out": str(good), "size": 4},
                {"name": "third", "out": str(root / "absent.png"),
                 "size": 4}]}))
            try:
                result = self._run(manifest, timeout=15)
            except subprocess.TimeoutExpired:
                self.fail("content probe hung instead of reporting failures")
            log = result.stdout + result.stderr
            self.assertEqual(result.returncode, 1, log)
            self.assertIn("first rendered a constant image", log, log)
            self.assertIn("third did not decode", log, log)
            self.assertNotIn("second", log, log)


if __name__ == "__main__":
    unittest.main()
