"""The exported kit releases its RenderingDevice once the program has rendered.

The addon README requires `backend.close()` and then freeing the device:
"Freeing the device first leaks backend handles" (godot/addons/noisemaker/
README.md, Ownership). The kit's main.gd captures every still as an Image, so
it needs neither the backend nor the device once rendering is done. These
checks read the template; parity/test_kit_playback.py checks the same release
in Godot.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAIN = ROOT / "export-kit" / "kit" / "main.gd"


def function_body(text: str, name: str):
    """The indented lines of `func name(...)`, comments removed, or None if it is not defined."""
    match = re.search(
        rf"^func {name}\([^)]*\)(?:\s*->\s*\w+)?\s*:\n((?:(?:\t[^\n]*)?\n)*)", text, re.M)
    if not match:
        return None
    return "\n".join(line.split("#", 1)[0].rstrip() for line in match.group(1).splitlines())


class KitReleaseTests(unittest.TestCase):

    def setUp(self):
        self.text = MAIN.read_text()

    def test_release_closes_the_backend_before_freeing_the_device(self):
        body = function_body(self.text, "_release")
        self.assertIsNotNone(body, "main.gd defines no _release()")
        close = body.find("_backend.close()")
        free = body.find("_rd.free()")
        self.assertGreaterEqual(close, 0, "_release() does not close the backend")
        self.assertGreaterEqual(free, 0, "_release() does not free the device")
        self.assertLess(close, free, "_release() frees the device before closing the backend")

    def test_every_path_after_setup_releases_before_it_ends(self):
        # The release must sit at the top level of _ready(), after the last
        # render and before any later return, so that no path after setup,
        # successful or not, can skip it.
        body = function_body(self.text, "_ready")
        self.assertIsNotNone(body, "main.gd defines no _ready()")
        lines = body.splitlines()
        setup = next((i for i, line in enumerate(lines) if "_backend.setup(" in line), None)
        self.assertIsNotNone(setup, "_ready() does not set the backend up as _backend")
        renders = [i for i, line in enumerate(lines) if "render_samples(" in line]
        self.assertTrue(renders, "_ready() does not render")
        release = next((i for i in range(renders[-1] + 1, len(lines))
                        if lines[i] == "\t_release()"), None)
        self.assertIsNotNone(release, "_ready() has no top-level _release() after its last render")
        for line in lines[setup + 1:release]:
            self.assertIsNone(re.search(r"\breturn\b", line),
                              f"_ready() returns before releasing: {line.strip()}")

    def test_leaving_the_tree_releases_as_well(self):
        body = function_body(self.text, "_exit_tree")
        self.assertIsNotNone(body, "main.gd defines no _exit_tree()")
        self.assertIn("_release()", body)

    def test_release_is_defined_once_at_the_top_level(self):
        # function_body() matches `^func`, so a nested definition would hand
        # every check above the wrong body. Pin both halves of that contract.
        self.assertIsNone(re.search(r"^\t+func ", self.text, re.M),
                          "main.gd nests a func definition; function_body() only reads top-level ones")
        self.assertEqual(len(re.findall(r"^func _release\(", self.text, re.M)), 1,
                         "main.gd must define _release() exactly once at column 0")

    def test_release_rebinds_both_fields_so_a_second_call_is_a_no_op(self):
        # _exit_tree() calls _release() after _ready() already did; the guards
        # and the `_rd = null` are what make that safe.
        body = function_body(self.text, "_release")
        self.assertIsNotNone(body, "main.gd defines no _release()")
        lines = body.splitlines()
        close = next(i for i, line in enumerate(lines) if "_backend.close()" in line)
        free = next(i for i, line in enumerate(lines) if "_rd.free()" in line)
        self.assertIn("_backend != null", lines[close - 1],
                      "_release() closes the backend without a null guard")
        self.assertIn("_rd != null", lines[free - 1],
                      "_release() frees the device without a null guard")
        nulled = [i for i, line in enumerate(lines) if line.strip() == "_rd = null"]
        self.assertTrue(nulled, "_release() frees the device but leaves _rd bound to it")
        self.assertGreater(nulled[-1], free, "_release() clears _rd before freeing the device")


class FunctionBodyTests(unittest.TestCase):
    """The parser every check above depends on."""

    TEXT = "func _ready() -> void:\n\tsetup()\n\nfunc _release() -> void:\n\tif _backend != null:\n\t\t_backend.close()\n\nfunc _ready_all() -> void:\n\tother()\n"

    def test_unnamed_prefix_does_not_match_a_longer_function(self):
        self.assertIsNone(function_body(self.TEXT, "_read"),
                          "function_body() matched a longer function name")

    def test_body_stops_at_the_next_definition(self):
        # Lines keep their tabs and the trailing blank line; the next func
        # never bleeds in.
        self.assertEqual(function_body(self.TEXT, "_ready"), "\tsetup()\n")
        self.assertNotIn("other()", function_body(self.TEXT, "_ready"))
        self.assertNotIn("setup()", function_body(self.TEXT, "_ready_all"))

    def test_comments_are_not_code(self):
        text = "func _release() -> void:\n\t# _backend.close()\n\t_rd.free()\n"
        body = function_body(text, "_release")
        self.assertNotIn("_backend.close()", body,
                         "a commented-out call satisfies the ordering check")
        self.assertIn("_rd.free()", body)

    def test_a_header_without_a_trailing_newline_is_undefined(self):
        # Observed contract: the regex needs the header's newline, so a bare
        # header reads as "not defined" rather than an empty body. Pinned so a
        # rewrite cannot silently start returning "" and satisfy the None
        # checks in KitReleaseTests.
        self.assertIsNone(function_body("func _release() -> void:", "_release"))

    def test_a_header_with_a_newline_but_no_body_is_empty_not_undefined(self):
        # The dash in "header-without-a-trailing-newline" is load-bearing: with
        # the newline present the function *is* defined and the body is "".
        # Empty differs from None, so a caller testing `body is None` must not
        # silently accept a declared-but-unimplemented release.
        self.assertEqual(function_body("func _release() -> void:\n", "_release"), "")
        self.assertEqual(
            function_body("func _release() -> void:\n\nfunc other():\n\tx()\n", "_release"), "")

    def test_the_real_release_bodies_are_non_empty(self):
        # Guards the empty/None distinction against this file: every body the
        # ordering checks inspect must be real code, never "" that would make
        # find() return -1 for both calls and pass for the wrong reason.
        text = MAIN.read_text()
        for name in ("_ready", "_exit_tree", "_release"):
            body = function_body(text, name)
            self.assertIsNotNone(body, f"main.gd defines no {name}()")
            self.assertNotEqual(body, "", f"main.gd's {name}() is empty")


if __name__ == "__main__":
    unittest.main()
