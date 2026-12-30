#!/usr/bin/env python3
"""Backend teardown and lifecycle contracts."""

import json
import os
import re
import subprocess
import tempfile
import textwrap
import unittest
try:
    from parity.windowed import run_windowed, no_display_reason
except ImportError:  # direct discovery (unittest discover -s parity)
    from windowed import run_windowed, no_display_reason
from pathlib import Path


REPO = Path(__file__).resolve().parents[1]
GODOT = Path(os.environ.get("GODOT", "/Applications/Godot.app/Contents/MacOS/Godot"))
PROBE = REPO / "parity" / "lifecycle_probe.gd"


def _headless_godot(script: str):
    with tempfile.TemporaryDirectory(prefix="nm-lifecycle-") as tmp:
        script_path = Path(tmp) / "lifecycle_test.gd"
        script_path.write_text(textwrap.dedent(script))
        return subprocess.run(
            [str(GODOT), "--headless", "--path", str(REPO / "godot"), "--script", str(script_path)],
            capture_output=True, text=True, timeout=30,
        )


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class HeadlessLifecycleTests(unittest.TestCase):
    """Static teardown seams (no RenderingDevice under --headless)."""

    def test_teardown_release_dedupes_shared_rids_and_clears_the_map(self):
        script = """
            extends SceneTree

            func _init() -> void:
                var backend_script = load("res://addons/noisemaker/runtime/nm_backend.gd")
                var frees := {}
                var free_rid := func(rid: RID) -> void:
                    frees[rid.get_id()] = int(frees.get(rid.get_id(), 0)) + 1
                # Pooling aliases share one storage RID; a second id carries an
                # invalid RID that must be skipped.
                var live := ImageTexture.new()
                var shared: RID = live.get_rid()
                var records := {"t1": shared, "t2": shared, "t3": RID()}
                backend_script.call("release_unique_rids", records, free_rid)
                var ok: bool = records.is_empty() \\
                    and int(frees.get(shared.get_id(), 0)) == 1 \\
                    and frees.size() == 1
                if ok:
                    print("LIFECYCLE_UNIT_TEST: PASS")
                    quit(0)
                else:
                    print("LIFECYCLE_UNIT_TEST: frees=", frees)
                    quit(1)
        """
        result = _headless_godot(script)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("LIFECYCLE_UNIT_TEST: PASS", output, output)
        self.assertNotIn("SCRIPT ERROR", output, output)

    def test_close_without_setup_is_flat_idempotent_and_guards_queues(self):
        script = """
            extends SceneTree

            func _init() -> void:
                var backend_script = load("res://addons/noisemaker/runtime/nm_backend.gd")
                var backend = backend_script.new()
                var ok: bool = int(backend.tracked_handle_count()) == 0
                backend.close()
                backend.close()  # idempotent
                ok = ok and int(backend.tracked_handle_count()) == 0
                ok = ok and bool(backend.get("sink_manager").get("_closed"))
                # Closed backend: new frame-export queues are refused.
                var queue = backend.create_frame_export_queue({})
                ok = ok and queue == null
                if ok:
                    print("LIFECYCLE_GUARD_TEST: PASS")
                    quit(0)
                else:
                    print("LIFECYCLE_GUARD_TEST: FAIL")
                    quit(1)
        """
        result = _headless_godot(script)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("LIFECYCLE_GUARD_TEST: PASS", output, output)
        self.assertNotIn("SCRIPT ERROR", output, output)

    def test_malformed_records_do_not_abort_a_teardown_walk(self):
        """A non-RID map value drops its own entry, never strands the rest.

        The static release helpers and the alias pass take caller-supplied
        maps, so a value that is not an RID is reachable by contract. Reading
        such a value straight into a typed `RID` raises a script error that
        aborts the whole enclosing function: the walk stops mid-map, every
        live RID after the bad key is never freed, and the map stays
        populated at teardown. Coercing each record must keep the walk whole
        and still free each distinct valid RID exactly once.
        """
        script = """
            extends SceneTree

            var fails := []

            func check(name: String, cond: bool) -> void:
                if not cond:
                    fails.append(name)

            func _init() -> void:
                var backend_script = load("res://addons/noisemaker/runtime/nm_backend.gd")
                var freed := {}
                var order := []
                var free_rid := func(rid: RID) -> void:
                    freed[rid.get_id()] = int(freed.get(rid.get_id(), 0)) + 1
                    order.append(rid.get_id())

                # 1. Malformed value between two live RIDs: both are freed.
                var t1 := ImageTexture.new()
                var t2 := ImageTexture.new()
                var r1: RID = t1.get_rid()
                var r2: RID = t2.get_rid()
                var records := {"a": r1, "junk": null, "c": r2}
                backend_script.call("release_unique_rids", records, free_rid)
                check("map_cleared", records.is_empty())
                check("r1_freed_once", int(freed.get(r1.get_id(), 0)) == 1)
                check("r2_freed_once", int(freed.get(r2.get_id(), 0)) == 1)
                check("only_two_frees", order.size() == 2)

                # 2. Empty map and all-malformed map: cleared, nothing freed.
                var empty := {}
                backend_script.call("release_unique_rids", empty, free_rid)
                check("empty_map_stays_empty", empty.is_empty() and order.size() == 2)
                var junk := {"x": RID(), "y": null, "z": 7}
                backend_script.call("release_unique_rids", junk, free_rid)
                check("junk_map_cleared", junk.is_empty() and order.size() == 2)

                # 3. Regrouped release: a dissolved group whose member slot is
                # malformed must not stop later groups from being freed.
                var t3 := ImageTexture.new()
                var t4 := ImageTexture.new()
                var r3: RID = t3.get_rid()
                var r4: RID = t4.get_rid()
                var tex := {"g0": RID(), "g1": null, "g2": r3, "g3": r4}
                var prev := {"g0": "g0", "g1": "g1", "g2": "g2", "g3": "g3"}
                var freed2 := {}
                var order2 := []
                var free2 := func(rid: RID) -> void:
                    freed2[rid.get_id()] = int(freed2.get(rid.get_id(), 0)) + 1
                    order2.append(rid.get_id())
                backend_script.call("release_regrouped_textures", tex, prev, {}, free2)
                check("regroup_all_members_erased", tex.size() == 0)
                check("regroup_r3_freed_once", int(freed2.get(r3.get_id(), 0)) == 1)
                check("regroup_r4_freed_once", int(freed2.get(r4.get_id(), 0)) == 1)
                check("regroup_two_frees", order2.size() == 2)

                # 4. An unchanged group keeps its shared RID: nothing freed.
                var kept := {"s": r4, "u": r4}
                var aliases_same := {"s": "s", "u": "s"}
                var freed3 := {}
                backend_script.call("release_regrouped_textures", kept, aliases_same,
                    aliases_same, func(rid: RID) -> void: freed3[rid.get_id()] = true)
                check("unchanged_group_kept", kept.size() == 2 and freed3.is_empty())

                # 5. Alias pass: malformed member slots are repointed, not fatal.
                var t5 := ImageTexture.new()
                var r5: RID = t5.get_rid()
                var alias_tex := {"s": r5, "m0": null, "m1": RID()}
                var aliases := {"s": "s", "m0": "s", "m1": "s"}
                var freed4 := {}
                backend_script.call("apply_texture_aliases", alias_tex, aliases,
                    func(rid: RID) -> void: freed4[rid.get_id()] = true)
                check("alias_m0_repointed", alias_tex.get("m0") == r5)
                check("alias_m1_repointed", alias_tex.get("m1") == r5)
                check("alias_no_spurious_free", freed4.is_empty())

                # 6. Alias pass still frees a replaced member RID exactly once.
                var t6 := ImageTexture.new()
                var t7 := ImageTexture.new()
                var r6: RID = t6.get_rid()
                var r7: RID = t7.get_rid()
                var alias_tex2 := {"s": r6, "m": r7}
                var freed5 := {}
                backend_script.call("apply_texture_aliases", alias_tex2,
                    {"s": "s", "m": "s"},
                    func(rid: RID) -> void: freed5[rid.get_id()] = int(freed5.get(rid.get_id(), 0)) + 1)
                check("alias_member_repointed", alias_tex2.get("m") == r6)
                check("alias_old_member_freed_once", int(freed5.get(r7.get_id(), 0)) == 1)

                # 7. Handle accounting tolerates a malformed cache record and
                # still counts the live ones.
                var backend = backend_script.new()
                var cache: Dictionary = backend.get("_textures")
                cache["live"] = r3
                cache["junk"] = null
                check("tracked_count_ignores_junk", int(backend.tracked_handle_count()) == 1)

                if fails.is_empty():
                    print("LIFECYCLE_RECORD_TEST: PASS")
                    quit(0)
                else:
                    print("LIFECYCLE_RECORD_TEST: FAIL ", fails, " freed=", freed)
                    quit(1)
        """
        result = _headless_godot(script)
        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("LIFECYCLE_RECORD_TEST: PASS", output, output)
        self.assertNotIn("SCRIPT ERROR", output, output)


def _require_live_render(result):
    """Skip only when the runner has no display server; fail otherwise.

    A display-less runner cannot exercise the windowed contract, so its
    non-zero exit is an environment fact, not a regression. Every other
    failure keeps flowing into the caller's assertions.
    """
    output = result.stdout + (result.stderr or "")
    if result.returncode != 0:
        reason = no_display_reason(output)
        if reason:
            raise unittest.SkipTest(f"runner has no display server: {reason}")
    return output


@unittest.skipUnless(GODOT.exists(), f"Godot binary not found: {GODOT}")
class LiveLifecycleTests(unittest.TestCase):
    """Live RenderingDevice probe (needs a real window + device)."""

    def test_repeated_lifecycles_are_flat_cancel_active_exports_and_free_clean(self):
        result = run_windowed(
            [str(GODOT), "--path", str(REPO / "godot"), "--script", str(PROBE),
             "--position", "5000,5000"],
            capture_output=True, text=True, timeout=120,
        )
        output = _require_live_render(result)
        self.assertEqual(result.returncode, 0, output)
        self.assertIn("LIFECYCLE_TEST: PASS", output, output)
        self.assertNotIn("SCRIPT ERROR", output, output)
        # No leaked-handle warnings from the device free
        # (or any other backend teardown step). Precise warning signatures,
        # not a blanket "ERROR:" scan: this floor's engine exit prints an
        # unrelated macOS certificate-store noise line (see test_shader_import,
        # which never loads the backend and fails the same scan).
        for needle in ["Attempted to free invalid ID", "eaked instance",
                       "eaked resource", "till registered in the device",
                       "eaked RID", "till in use",
                       "ObjectDB instances were leaked at exit"]:
            self.assertNotIn(needle, output, output)

    def test_batch_render_releases_each_request_device(self):
        # A batch renders every request on its own local RenderingDevice. Without
        # releasing them, an NVIDIA Vulkan driver refused the 23rd device
        # (VK_ERROR_DEVICE_LOST) and the process crashed.
        requests = 40
        with tempfile.TemporaryDirectory(prefix="nm-batch-") as tmp:
            dsl = Path(tmp) / "solid.dsl"
            dsl.write_bytes(b"search synth\nnoise(seed: 1).write(o0)\nrender(o0)\n")
            manifest = Path(tmp) / "manifest.json"
            manifest.write_text(json.dumps({"entries": [
                {"name": f"r{i}", "dsl": dsl.as_posix(), "out": (Path(tmp) / f"r{i}.png").as_posix(),
                 "size": 32, "run_seconds": 0, "sample_every": 0}
                for i in range(requests)]}))
            result = run_windowed(
                [str(GODOT), "--path", str(REPO / "godot"), "--script",
                 "res://addons/noisemaker/tools/render_graph.gd", "--position", "5000,5000",
                 "--", "--batch-manifest", manifest.as_posix()],
                capture_output=True, text=True, timeout=90,
            )
            output = _require_live_render(result)
            self.assertEqual(result.returncode, 0, output[-4000:])
            self.assertEqual(len(re.findall(r"^NM_BATCH name=r\d+ ok=true$", output, re.M)), requests,
                             output[-4000:])
            self.assertEqual(len(list(Path(tmp).glob("r*.png"))), requests)
            self.assertNotIn("Couldn't create Vulkan device", output)
            self.assertNotIn("ObjectDB instances were leaked at exit", output, output[-4000:])


if __name__ == "__main__":
    unittest.main()
