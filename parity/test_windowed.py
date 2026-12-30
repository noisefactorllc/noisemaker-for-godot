"""Tests for the bounded windowed-spawn helper.

A stalled windowed launch must fail named inside the operator's 300-second
engine-command cap and mark the process so later windowed launches fail
immediately; a malformed call must raise its own named error without
touching that state. These tests prove both with a stub command, without an
engine.
"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import windowed  # direct import: the helper sits next to this test


def true_command():
    """An absolute succeed-command, or None when no true(1) is installed.

    Tests that only need "a launch that succeeds" use this instead of a
    hard-coded /bin/true, so a runner without it skips rather than errors.
    """
    for candidate in (Path("/bin/true"), Path("/usr/bin/true")):
        if candidate.exists():
            return [str(candidate)]
    return None


class WindowedBoundTests(unittest.TestCase):
    def setUp(self):
        os.environ.pop(windowed.STALL_FLAG, None)

    def tearDown(self):
        os.environ.pop(windowed.STALL_FLAG, None)

    def test_fast_launch_passes_through(self):
        command = true_command()
        if command is None:
            self.skipTest("no true(1) is installed")
        result = windowed.run_windowed(command, timeout=30)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn(windowed.STALL_FLAG, os.environ)

    def test_stall_raises_named_and_sets_flag(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            windowed.run_windowed(["sleep", "30"], timeout=1)
        self.assertEqual(os.environ.get(windowed.STALL_FLAG), "1")

    def test_later_launch_after_stall_fails_immediately(self):
        os.environ[windowed.STALL_FLAG] = "1"
        command = true_command()
        if command is None:
            self.skipTest("no true(1) is installed")
        with self.assertRaises(RuntimeError) as ctx:
            windowed.run_windowed(command, timeout=30)
        self.assertIn("stalled past its bound", str(ctx.exception))

    def test_flag_does_not_block_a_fresh_process(self):
        # A new process (a new suite run) starts clean: the flag is not
        # inherited unless the parent exported it.
        result = subprocess.run(
            [sys.executable, "-c",
             "import sys; sys.path.insert(0, %r); import windowed; "
             "print(windowed.run_windowed([%r], timeout=30).returncode)"
             % (str(Path(__file__).resolve().parent), sys.executable)],
            capture_output=True, text=True, timeout=60,
            env={k: v for k, v in os.environ.items() if k != windowed.STALL_FLAG})
        self.assertEqual(result.stdout.strip(), "0")


class WindowedBoundEdgeTests(unittest.TestCase):
    """Exit codes, exception shape, and stall-flag life cycle."""

    def setUp(self):
        self._saved = os.environ.pop(windowed.STALL_FLAG, None)

    def tearDown(self):
        os.environ.pop(windowed.STALL_FLAG, None)
        if self._saved is not None:
            os.environ[windowed.STALL_FLAG] = self._saved

    def test_nonzero_exit_is_returned_not_treated_as_a_stall(self):
        result = windowed.run_windowed(["sh", "-c", "exit 3"], timeout=30)
        self.assertEqual(result.returncode, 3)
        self.assertNotIn(windowed.STALL_FLAG, os.environ)

    def test_signal_death_is_returned_not_treated_as_a_stall(self):
        result = windowed.run_windowed(["sh", "-c", "kill -9 $$"], timeout=30)
        self.assertEqual(result.returncode, -9)
        self.assertNotIn(windowed.STALL_FLAG, os.environ)

    def test_sub_millisecond_bound_still_expires_and_names_the_command(self):
        with self.assertRaises(subprocess.TimeoutExpired) as ctx:
            windowed.run_windowed(["sleep", "2"], timeout=0.001)
        self.assertEqual(ctx.exception.cmd, ["sleep", "2"])
        self.assertEqual(os.environ.get(windowed.STALL_FLAG), "1")

    def test_one_stall_blocks_the_next_valid_launch_before_it_spawns(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "launched"
            with self.assertRaises(subprocess.TimeoutExpired):
                windowed.run_windowed(["sleep", "30"], timeout=1)
            with self.assertRaises(RuntimeError):
                windowed.run_windowed(["sh", "-c", f": > {marker}"], timeout=30)
            self.assertFalse(marker.exists(), "a blocked launch must not spawn")

    def test_any_exported_flag_value_blocks(self):
        # The helper tests presence, not equality: an exported "0" is still
        # a marked process and must fail fast rather than spawn.
        command = true_command()
        if command is None:
            self.skipTest("no true(1) is installed")
        os.environ[windowed.STALL_FLAG] = "0"
        with self.assertRaises(RuntimeError):
            windowed.run_windowed(command, timeout=30)

    def test_check_true_failure_is_not_a_stall(self):
        with self.assertRaises(subprocess.CalledProcessError) as ctx:
            windowed.run_windowed(["sh", "-c", "exit 3"], timeout=30, check=True)
        self.assertEqual(ctx.exception.returncode, 3)
        self.assertNotIn(windowed.STALL_FLAG, os.environ)

    def test_path_like_command_word_is_accepted(self):
        command = true_command()
        if command is None:
            self.skipTest("no true(1) is installed")
        self.assertEqual(windowed.run_windowed([Path(command[0])], timeout=30).returncode, 0)


class WindowedBoundaryTests(unittest.TestCase):
    """The timeout must sit inside the operator's engine-command cap."""

    def setUp(self):
        self._saved = os.environ.pop(windowed.STALL_FLAG, None)

    def tearDown(self):
        os.environ.pop(windowed.STALL_FLAG, None)
        if self._saved is not None:
            os.environ[windowed.STALL_FLAG] = self._saved

    def test_cap_is_under_the_operator_limit(self):
        self.assertEqual(windowed.ENGINE_CAP_SECONDS, 300)
        self.assertLess(windowed.ENGINE_CAP_SECONDS, 300 + 1)

    def test_bound_at_the_cap_is_accepted(self):
        command = true_command()
        if command is None:
            self.skipTest("no true(1) is installed")
        result = windowed.run_windowed(command, timeout=windowed.ENGINE_CAP_SECONDS)
        self.assertEqual(result.returncode, 0)
        self.assertNotIn(windowed.STALL_FLAG, os.environ)

    def test_bound_above_the_cap_is_rejected_before_spawning(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "launched"
            with self.assertRaises(ValueError) as ctx:
                windowed.run_windowed(["sh", "-c", f": > {marker}"],
                                      timeout=windowed.ENGINE_CAP_SECONDS + 0.5)
            self.assertIn("engine-command cap", str(ctx.exception))
            self.assertFalse(marker.exists(), "a rejected bound must not spawn")
            self.assertNotIn(windowed.STALL_FLAG, os.environ)

    def test_zero_and_negative_bounds_are_rejected(self):
        command = true_command() or [sys.executable, "-c", "pass"]
        for bound in (0, -1, -0.5):
            with self.subTest(timeout=bound):
                with self.assertRaises(ValueError):
                    windowed.run_windowed(command, timeout=bound)
                self.assertNotIn(windowed.STALL_FLAG, os.environ)


class WindowedOptionRejectionTests(unittest.TestCase):
    """Malformed options raise TypeError/ValueError and never spawn."""

    def setUp(self):
        self._saved = os.environ.pop(windowed.STALL_FLAG, None)

    def tearDown(self):
        os.environ.pop(windowed.STALL_FLAG, None)
        if self._saved is not None:
            os.environ[windowed.STALL_FLAG] = self._saved

    def test_string_command_is_rejected_not_split(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "launched"
            with self.assertRaises(TypeError) as ctx:
                windowed.run_windowed(f"sh -c ': > {marker}'", timeout=30)
            self.assertIn("sequence of command words", str(ctx.exception))
            self.assertFalse(marker.exists(), "a bare string must not be spawned")
            self.assertNotIn(windowed.STALL_FLAG, os.environ)

    def test_empty_command_is_rejected(self):
        with self.assertRaises(ValueError):
            windowed.run_windowed([], timeout=30)
        self.assertNotIn(windowed.STALL_FLAG, os.environ)

    def test_non_string_command_words_are_rejected(self):
        for args in (["true", 1], ["true", None], [b"true"]):
            with self.subTest(args=args):
                with self.assertRaises(TypeError):
                    windowed.run_windowed(args, timeout=30)
                self.assertNotIn(windowed.STALL_FLAG, os.environ)

    def test_non_numeric_timeout_is_rejected(self):
        for bound in ("30", None, [30], object()):
            with self.subTest(timeout=bound):
                with self.assertRaises(TypeError):
                    windowed.run_windowed(["true"], timeout=bound)
                self.assertNotIn(windowed.STALL_FLAG, os.environ)

    def test_boolean_timeout_is_rejected(self):
        # bool is an int subclass; True would silently become a 1s bound.
        with self.assertRaises(TypeError):
            windowed.run_windowed(["true"], timeout=True)

    def test_non_finite_timeouts_are_rejected_before_spawning(self):
        # NaN compares False against both the positivity check and the cap,
        # so without an explicit finiteness check it reaches the spawn and
        # no bound ever fires. -inf is already caught as non-positive, so
        # the shared contract is the ValueError plus the missing spawn.
        for bound, fragment in ((float("nan"), "finite"), (float("inf"), "finite"),
                                (float("-inf"), "positive")):
            with self.subTest(timeout=bound):
                with tempfile.TemporaryDirectory() as d:
                    marker = Path(d) / "launched"
                    with self.assertRaises(ValueError) as ctx:
                        windowed.run_windowed([sys.executable, "-c",
                                               f"open({str(marker)!r}, 'w')"],
                                              timeout=bound)
                    self.assertIn(fragment, str(ctx.exception))
                    self.assertFalse(marker.exists(), "a rejected bound must not spawn")
                    self.assertNotIn(windowed.STALL_FLAG, os.environ)

    def test_one_shot_iterable_args_are_consumed_once(self):
        # Validation materialises the words; a stale exhausted iterator
        # forwarded to subprocess.run would raise IndexError from the spawn
        # instead of running the command.
        words = (word for word in [sys.executable, "-c", "pass"])
        result = windowed.run_windowed(words, timeout=30)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(tuple(result.args), (sys.executable, "-c", "pass"))
        self.assertNotIn(windowed.STALL_FLAG, os.environ)

    def test_empty_one_shot_iterable_is_rejected(self):
        with self.assertRaises(ValueError):
            windowed.run_windowed(iter(()), timeout=30)
        self.assertNotIn(windowed.STALL_FLAG, os.environ)

    def test_timeout_is_keyword_only(self):
        with self.assertRaises(TypeError):
            windowed.run_windowed(["true"], 30)
        self.assertNotIn(windowed.STALL_FLAG, os.environ)

    def test_malformed_call_does_not_mask_an_earlier_stall(self):
        os.environ[windowed.STALL_FLAG] = "1"
        with self.assertRaises(TypeError):
            windowed.run_windowed("true", timeout=30)
        self.assertEqual(os.environ.get(windowed.STALL_FLAG), "1")


if __name__ == "__main__":
    unittest.main()
