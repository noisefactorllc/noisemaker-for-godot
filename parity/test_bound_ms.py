"""Unit tests for the bound_ms TERM-then-SIGKILL escalation.

bound_ms in parity/run.sh, scripts/parity-summary and scripts/test bounds
every engine and network step. A child that ignores TERM must not survive the
bound: the bound escalates to SIGKILL 10s after the deadline on every branch,
so a stalled launch always exits 124 as a named failure instead of burning the
engine command's whole deadline. These tests extract the function text from
each changed script and run the real function against a TERM-ignoring child.
"""
import os
import re
import signal
import shlex
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# A child that ignores TERM and sleeps far past any reasonable deadline.
IGNORE_TERM = 'trap "" TERM; sleep 120'


def _extract(script: Path) -> str:
    """Return the exact bound_ms function text from a script."""
    src = script.read_text()
    m = re.search(r"^bound_ms \(\) \{.*?^\}", src, re.S | re.M)
    if not m:
        raise unittest.SkipTest(f"no bound_ms in {script}")
    return m.group(0)


def _exec_ok(directory: str) -> bool:
    """True when a chmod +x stub in directory actually runs."""
    probe = os.path.join(directory, "probe")
    Path(probe).write_text("#!/bin/sh\nexit 0\n")
    os.chmod(probe, 0o755)
    try:
        return subprocess.run([probe], capture_output=True, timeout=30).returncode == 0
    except OSError:
        return False


def _tmp_root():
    """A scratch directory whose files can be executed, or None.

    TMPDIR is a noexec mount on some CI hosts, which would make every stub
    launcher fail with 126 instead of exercising the bound. Probe each
    candidate rather than trusting TMPDIR to be usable.
    """
    candidates = [os.environ.get("NM_TEST_TMPDIR"), tempfile.gettempdir(),
                  os.path.join(str(ROOT), ".test-tmp"), "/var/tmp", "/dev/shm",
                  os.getcwd()]
    seen = set()
    for parent in candidates:
        if not parent:
            continue
        parent = os.path.abspath(parent)
        if parent in seen:
            continue
        seen.add(parent)
        try:
            os.makedirs(parent, exist_ok=True)
            directory = tempfile.mkdtemp(dir=parent)
        except OSError:
            continue
        if _exec_ok(directory):
            return directory
        shutil.rmtree(directory, ignore_errors=True)
    return None


class _ScratchTestCase(unittest.TestCase):
    """A test case whose scratch directory can execute its stub launchers."""

    def scratch(self):
        root = _tmp_root()
        if root is None:
            raise unittest.SkipTest(
                "no executable temp directory; set NM_TEST_TMPDIR to an exec mount")
        self.addCleanup(shutil.rmtree, root, True)
        return tempfile.TemporaryDirectory(dir=root)


def _extract_named(script: Path, name: str) -> str:
    """Return a bound function's text, also when it is defined indented."""
    src = script.read_text()
    m = re.search(rf"^([ \t]*){name} \(\) \{{.*?^\1\}}", src, re.S | re.M)
    if not m:
        raise AssertionError(f"no {name} function in {script}")
    return m.group(0)


class BoundMsEscalationTests(_ScratchTestCase):
    """The bound must kill a TERM-ignoring child and exit 124."""

    def _run_bound(self, script: Path, bound_ms: int, extra_path: str = None,
                   child: str = IGNORE_TERM):
        fn = _extract(script)
        cmd = (
            f"{fn}\n"
            f"bound_ms {bound_ms} bash -c '{child}'\n"
            f"echo RC=$?\n"
        )
        env = dict(os.environ)
        if extra_path is not None:
            env["PATH"] = extra_path
        start = time.monotonic()
        r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True,
                           timeout=60, env=env)
        elapsed = time.monotonic() - start
        return r, elapsed

    def _escalates(self, rel):
        r, elapsed = self._run_bound(ROOT / rel, 1000)
        self.assertIn("RC=124", r.stdout, f"exit: {r.returncode} {r.stderr}")
        self.assertLess(elapsed, 40, "SIGKILL escalation did not fire in time")

    def test_run_sh_escalates_to_sigkill(self):
        self._escalates("parity/run.sh")

    def test_parity_summary_escalates_to_sigkill(self):
        self._escalates("scripts/parity-summary")

    def test_scripts_test_escalates_to_sigkill(self):
        self._escalates("scripts/test")

    def test_node_fallback_branch_escapes_term_ignoring_child(self):
        """With no timeout(1) on PATH, the Node fallback must still
        end the bound with SIGKILL and exit 124. The child also
        writes a marker before it sleeps: a fallback whose argv is broken
        launches nothing and exits 124 at once, so only the marker proves
        the branch really ran the bounded command."""
        script = ROOT / "parity" / "run.sh"
        self._node_fallback_runs_child(script)

    def test_scripts_test_node_fallback_launches_the_bounded_command(self):
        """Same contract for the scripts/test copy added beside the smoke
        bound: with no timeout(1) on PATH the node branch must launch the
        bounded child, not exit 124 without running it."""
        self._node_fallback_runs_child(ROOT / "scripts" / "test")

    def _node_fallback_runs_child(self, script: Path):
        with self.scratch() as d:
            for exe in ("bash", "node"):
                src = next(Path(p) for p in ("/bin/bash", "/usr/bin/bash")
                           if Path(p).exists()) if exe == "bash" else \
                    subprocess.run(["sh", "-c", "command -v node"],
                                   capture_output=True, text=True).stdout.strip()
                launcher = Path(d) / exe
                if src:
                    launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(str(src))} "$@"\n')
                    launcher.chmod(0o755)
            # `:` and redirection are bash builtins and sleep(1) is named by
            # absolute path: the restricted PATH has neither.
            marker = Path(d) / "child-ran"
            child = f'trap "" TERM; : > {marker}; /bin/sleep 120'
            r, elapsed = self._run_bound(script, 1000, extra_path=d, child=child)
            ran = marker.exists()
        self.assertIn("RC=124", r.stdout, f"exit: {r.returncode} {r.stderr}")
        self.assertTrue(ran,
                        "the node fallback exited 124 without running the bounded command")
        self.assertLess(elapsed, 40, "node fallback did not end the bound")


class NodeFallbackLaunchTests(_ScratchTestCase):
    """With no timeout(1) or gtimeout(1) on PATH (a macOS host without
    coreutils), each bound helper falls back to Node. The
    fallback must launch the bounded command and return its exit code, and
    it must still end a stalled command with 124. A fallback that passes an
    extra word before the command launches nothing and exits 124 at once."""

    def _bound(self, script: Path, name: str, bound_ms: int, child: str):
        fn = _extract_named(script, name)
        node = shutil.which("node")
        if not node:
            raise unittest.SkipTest("node is not installed")
        with self.scratch() as d:
            # PATH holds only a node launcher, written as a regular file.
            launcher = Path(d) / "node"
            launcher.write_text(f'#!/bin/sh\nexec "{node}" "$@"\n')
            launcher.chmod(0o755)
            marker = Path(d) / "child-ran"
            body = child.replace("MARKER", str(marker))
            cmd = f"{fn}\n{name} {bound_ms} /bin/sh -c '{body}'\necho RC=$?\n"
            start = time.monotonic()
            r = subprocess.run(["/bin/bash", "-c", cmd], capture_output=True,
                               text=True, timeout=60, env={"PATH": d})
            elapsed = time.monotonic() - start
            ran = marker.exists()
        return r, elapsed, ran

    def _launches_and_bounds(self, rel: str, name: str):
        script = ROOT / rel
        r, _, ran = self._bound(script, name, 20000, ": > MARKER; exit 3")
        self.assertIn("RC=3", r.stdout, f"exit: {r.returncode} {r.stderr}")
        self.assertTrue(ran, "the node fallback did not run the bounded command")
        r, elapsed, ran = self._bound(script, name, 1000,
                                      'trap "" TERM; : > MARKER; exec /bin/sleep 120')
        self.assertIn("RC=124", r.stdout, f"exit: {r.returncode} {r.stderr}")
        self.assertTrue(ran, "the node fallback did not run the bounded command")
        self.assertLess(elapsed, 40, "the node fallback did not end the bound")

    def test_run_samples_node_fallback_launches_the_timed_render(self):
        self._launches_and_bounds("parity/run_samples.sh", "bound_ms")

    def test_comparator_provisioning_node_fallback_launches_the_install(self):
        self._launches_and_bounds("parity/ensure_compare_python.sh", "bound")

    def test_parity_summary_node_fallback_launches_the_command(self):
        self._launches_and_bounds("scripts/parity-summary", "bound_ms")

    def test_node_fallback_stops_descendants_before_closing_output(self):
        node = shutil.which("node")
        self.assertIsNotNone(node)
        helpers = [
            ("parity/run.sh", "bound_ms"),
            ("parity/run_samples.sh", "bound_ms"),
            ("scripts/parity-summary", "bound_ms"),
            ("scripts/test", "bound_ms"),
            ("parity/ensure_compare_python.sh", "bound"),
        ]
        for rel, name in helpers:
            with self.subTest(helper=rel), self.scratch() as tmp:
                root = Path(tmp)
                launcher = root / "node"
                launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(node)} "$@"\n')
                launcher.chmod(0o755)
                pid_file = root / "descendant.pid"
                child = (f'trap "" TERM; /bin/sleep 120 & '
                         f'echo $! > {shlex.quote(str(pid_file))}; wait')
                command = (f'{_extract_named(ROOT / rel, name)}\n'
                           f'{name} 200 /bin/sh -c {shlex.quote(child)}\n'
                           'echo RC=$?\n')
                try:
                    result = subprocess.run(
                        ["/bin/bash", "-c", command], env={"PATH": tmp},
                        capture_output=True, text=True, timeout=3,
                    )
                    self.assertIn("RC=124", result.stdout, result.stderr)
                    self.assertTrue(pid_file.exists(), "the child must actually start")
                    pid = int(pid_file.read_text())
                    status = subprocess.run(
                        ["/bin/ps", "-p", str(pid), "-o", "stat="],
                        capture_output=True, text=True,
                    ).stdout.strip()
                    self.assertTrue(not status or status.startswith("Z"),
                                    f"descendant {pid} remains active: {status}")
                finally:
                    if pid_file.exists():
                        try:
                            os.kill(int(pid_file.read_text()), 9)
                        except ProcessLookupError:
                            pass

    def test_node_fallback_stops_its_group_when_interrupted(self):
        node = shutil.which("node")
        self.assertIsNotNone(node)
        for sig in [signal.SIGINT, signal.SIGTERM]:
            with self.subTest(signal=sig), self.scratch() as tmp:
                root = Path(tmp)
                wrapper_pid = root / "wrapper.pid"
                leader_pid = root / "leader.pid"
                descendant_pid = root / "descendant.pid"
                launcher = root / "node"
                launcher.write_text(
                    f'#!/bin/sh\necho $$ > {shlex.quote(str(wrapper_pid))}\n'
                    f'exec {shlex.quote(node)} "$@"\n')
                launcher.chmod(0o755)
                child = (f'echo $$ > {shlex.quote(str(leader_pid))}; '
                         'trap "" TERM INT; /bin/sleep 120 & '
                         f'echo $! > {shlex.quote(str(descendant_pid))}; wait')
                command = (f'{_extract(ROOT / "parity/run.sh")}\n'
                           f'bound_ms 20000 /bin/sh -c {shlex.quote(child)}\nexit $?\n')
                process = subprocess.Popen(
                    ["/bin/bash", "-c", command], env={"PATH": tmp},
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    deadline = time.monotonic() + 3
                    while not descendant_pid.exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    self.assertTrue(descendant_pid.exists(), "the descendant must start")
                    os.kill(int(wrapper_pid.read_text()), sig)
                    stdout, stderr = process.communicate(timeout=3)
                    self.assertEqual(process.returncode, 128 + sig, stdout + stderr)
                    for pid_file in [leader_pid, descendant_pid]:
                        status = subprocess.run(
                            ["/bin/ps", "-p", pid_file.read_text().strip(), "-o", "stat="],
                            capture_output=True, text=True,
                        ).stdout.strip()
                        self.assertTrue(not status or status.startswith("Z"), status)
                finally:
                    for pid_file in [wrapper_pid, leader_pid, descendant_pid]:
                        if pid_file.exists():
                            try:
                                os.kill(int(pid_file.read_text()), signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                    if process.poll() is None:
                        process.kill()
                    process.communicate(timeout=3)


# A date(1) whose %3N drops leading zeros (uutils before its 2026-10-24 fix)
# makes a %s%3N clock run backwards. This stand-in reads seconds correctly
# and returns a %s%3N value five seconds behind, so a clock that reads that
# field is measurably wrong.
FAULTY_DATE = """#!/bin/sh
case "$1" in
  +%s%3N) echo "$(( $(/bin/date +%s) - 5 ))512" ;;
  *) exec /bin/date "$@" ;;
esac
"""


class BoundErrorContractTests(_ScratchTestCase):
    """A command that cannot be launched must not be reported as a bound
    timeout. 124 means "still running when the bound fired", so a mistyped or
    non-executable engine binary would otherwise be indistinguishable from a
    stall, and the run would report a false stall instead of a launch error."""

    HELPERS = [
        ("parity/run.sh", "bound_ms"),
        ("parity/run_samples.sh", "bound_ms"),
        ("scripts/parity-summary", "bound_ms"),
        ("scripts/test", "bound_ms"),
        ("parity/ensure_compare_python.sh", "bound"),
    ]

    def _node_only_path(self, d: str) -> str:
        node = shutil.which("node")
        if not node:
            raise unittest.SkipTest("node is not installed")
        launcher = Path(d) / "node"
        launcher.write_text(f'#!/bin/sh\nexec {shlex.quote(node)} "$@"\n')
        launcher.chmod(0o755)
        return d

    def _rc(self, rel: str, name: str, target: str, path: str) -> str:
        fn = _extract_named(ROOT / rel, name)
        cmd = f"{fn}\n{name} 20000 {shlex.quote(target)}\necho RC=$?\n"
        r = subprocess.run(["/bin/bash", "-c", cmd], capture_output=True,
                           text=True, timeout=60, env={"PATH": path})
        return r.stdout + r.stderr

    def test_unlaunchable_command_is_not_reported_as_a_timeout(self):
        for rel, name in self.HELPERS:
            with self.subTest(helper=rel, kind="missing"), \
                    self.scratch() as d:
                self.assertIn("RC=127", self._rc(rel, name, "/nonexistent/nm-probe",
                                                 self._node_only_path(d)))
            with self.subTest(helper=rel, kind="not-executable"), \
                    self.scratch() as d:
                target = Path(d) / "present-but-not-executable"
                target.write_text("#!/bin/sh\nexit 0\n")
                target.chmod(0o644)
                self.assertIn("RC=126", self._rc(rel, name, str(target),
                                                 self._node_only_path(d)))


class SubSecondBoundTests(unittest.TestCase):
    """A bound shorter than one second is still a bound. timeout(1) reads a
    duration of 0 as "no limit", so truncating the milliseconds to whole
    seconds would let a sub-second bound run unbounded."""

    def test_sub_second_bound_still_ends_the_command(self):
        fn = _extract_named(ROOT / "parity" / "run.sh", "bound_ms")
        cmd = (f"{fn}\nbound_ms 999 /bin/sh -c '/bin/sleep 30'\necho RC=$?\n")
        start = time.monotonic()
        r = subprocess.run(["/bin/bash", "-c", cmd], capture_output=True, text=True,
                           timeout=60, env={"PATH": "/usr/bin:/bin"})
        elapsed = time.monotonic() - start
        self.assertIn("RC=124", r.stdout, f"exit: {r.returncode} {r.stderr}")
        self.assertLess(elapsed, 15, "the sub-second bound did not end the command")


class NonPositiveBoundTests(_ScratchTestCase):
    """A zero (or negative) bound must still bound the command.

    timeout(1) reads a "0" duration as "no limit" and runs the command to
    completion, so a bound that rounds a sub-second or malformed request down
    to 0 seconds stops being a bound. Each helper must clamp its computed
    seconds to at least 1, so the command is still ended as 124.
    """

    HELPERS = [
        ("parity/run.sh", "bound_ms"),
        ("parity/run_samples.sh", "bound_ms"),
        ("scripts/parity-summary", "bound_ms"),
        ("scripts/test", "bound_ms"),
        ("parity/ensure_compare_python.sh", "bound"),
    ]

    def test_zero_bound_still_ends_the_command(self):
        # The child dies on TERM, so a bound that really fires ends it in
        # about a second; an unbounded run would sleep 10s and exit 0.
        for rel, name in self.HELPERS:
            with self.subTest(helper=rel), self.scratch() as d:
                fn = _extract_named(ROOT / rel, name)
                command = (f"{fn}\n{name} 0 /bin/sh -c '/bin/sleep 10'\n"
                           "echo RC=$?\n")
                start = time.monotonic()
                r = subprocess.run(["/bin/bash", "-c", command],
                                   capture_output=True, text=True, timeout=60)
                elapsed = time.monotonic() - start
                self.assertIn("RC=124", r.stdout,
                              f"{rel} ran a zero bound unbounded: {r.stdout} {r.stderr}")
                self.assertLess(elapsed, 8, f"{rel} did not end the zero bound")

    def test_negative_bound_still_ends_the_command(self):
        for rel, name in self.HELPERS:
            with self.subTest(helper=rel), self.scratch() as d:
                fn = _extract_named(ROOT / rel, name)
                command = (f"{fn}\n{name} -1000 /bin/sh -c '/bin/sleep 10'\n"
                           "echo RC=$?\n")
                r = subprocess.run(["/bin/bash", "-c", command],
                                   capture_output=True, text=True, timeout=60)
                self.assertIn("RC=124", r.stdout,
                              f"{rel} ran a negative bound unbounded: {r.stdout} {r.stderr}")


class MalformedBoundTests(_ScratchTestCase):
    """A non-canonical bound argument must not abort the helper.

    The bound's seconds come from shell arithmetic on $1. A zero-padded value
    such as 0900 is an invalid octal literal to that arithmetic, and a value
    such as 1.5 or 1e3 is a syntax error: the helper then dies with status 1
    and stderr noise instead of running (and bounding) the command at all.
    Only leading digits may reach the arithmetic, and the result must stay a
    real bound.
    """

    HELPERS = [
        ("parity/run.sh", "bound_ms"),
        ("parity/run_samples.sh", "bound_ms"),
        ("scripts/parity-summary", "bound_ms"),
        ("scripts/test", "bound_ms"),
        ("parity/ensure_compare_python.sh", "bound"),
    ]

    def _run(self, rel: str, name: str, bound: str, child: str):
        fn = _extract_named(ROOT / rel, name)
        cmd = f"{fn}\n{name} {bound} /bin/sh -c {shlex.quote(child)}\necho RC=$?\n"
        start = time.monotonic()
        r = subprocess.run(["/bin/bash", "-c", cmd], capture_output=True,
                           text=True, timeout=60,
                           env={"PATH": "/usr/bin:/bin:/usr/local/bin"})
        return r, time.monotonic() - start

    def test_zero_padded_bound_still_runs_the_command(self):
        for rel, name in self.HELPERS:
            with self.subTest(helper=rel), self.scratch():
                r, _ = self._run(rel, name, "0900", "exit 3")
                self.assertIn("RC=3", r.stdout,
                              f"{rel} aborted on a zero-padded bound: {r.stderr}")
                self.assertEqual(r.stderr.strip(), "", r.stderr)

    def test_non_numeric_bound_is_clamped_to_one_second(self):
        # A value that parses as no digits at all must fall back to the
        # smallest real bound (1s), not to an unparsed duration.
        for rel, name in self.HELPERS:
            with self.subTest(helper=rel), self.scratch():
                r, elapsed = self._run(rel, name, "abc", "/bin/sleep 20")
                self.assertIn("RC=124", r.stdout,
                              f"{rel} lost the bound on a non-numeric request: {r.stderr}")
                self.assertLess(elapsed, 10, f"{rel} did not end the bound")

    def test_fractional_bound_does_not_abort_the_helper(self):
        for rel, name in self.HELPERS:
            with self.subTest(helper=rel), self.scratch():
                r, _ = self._run(rel, name, "1.5", "exit 3")
                self.assertIn("RC=3", r.stdout,
                              f"{rel} aborted on a fractional bound: {r.stderr}")


class GateClockTests(_ScratchTestCase):
    """The gate clock must not read the %3N field of date(1)."""

    def _faulty_date_path(self, d: str) -> str:
        fake = Path(d) / "date"
        fake.write_text(FAULTY_DATE)
        fake.chmod(0o755)
        return d + os.pathsep + "/usr/bin:/bin"

    def test_parity_summary_clock_ignores_a_faulty_fractional_field(self):
        fn = _extract_named(ROOT / "scripts" / "parity-summary", "now_ms")
        with self.scratch() as d:
            r = subprocess.run(["bash", "-c", f"{fn}\nnow_ms\n"], capture_output=True,
                               text=True, timeout=60, env={"PATH": self._faulty_date_path(d)})
            real = time.time() * 1000
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(abs(int(r.stdout.strip()) - real), 1500, r.stdout)

    def test_comparator_provisioning_clock_ignores_a_faulty_fractional_field(self):
        """With a deadline whose remaining time is below the provisioning
        floor, the bound must refuse to launch; a clock that runs behind
        finds time left and launches the command instead."""
        fn = _extract_named(ROOT / "parity" / "ensure_compare_python.sh", "bound")
        with self.scratch() as d:
            env = {"PATH": self._faulty_date_path(d),
                   "NM_GATE_DEADLINE_MS": "60000",
                   "NM_GATE_START_MS": str(int(time.time() * 1000) - 47000)}
            r = subprocess.run(["bash", "-c", f"{fn}\nbound 20000 /bin/sh -c 'exit 3'\necho RC=$?\n"],
                               capture_output=True, text=True, timeout=60, env=env)
        self.assertIn("RC=124", r.stdout, f"exit: {r.returncode} {r.stderr}")
        self.assertIn("too little time left", r.stderr)


if __name__ == "__main__":
    unittest.main()
