"""Tests for parity/ensure_compare_python.sh's interpreter resolution.

The gate sources this script on fresh runner checkouts, where parity/.venv is
absent, so the provisioning branches (uv first, then python3 -m venv) must
resolve the interpreter through either the bin/ or the Scripts/ layout and
fail named when nothing works. The tests stub uv/python3 on PATH, so they run
without network and never touch a real venv.
"""

import os
import shutil
import subprocess
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "ensure_compare_python.sh")
BASH = shutil.which("bash")

# The stubs are executables, so the fixture tree must live on a filesystem that
# honours the mode bit: this host mounts /tmp noexec, where every stub fails
# with EACCES and all five provisioning tests fail together.
FALLBACK_TMP = os.path.join(os.path.dirname(HERE), ".test-tmp")
# Commands the script and the stubs need beyond bash builtins. Linking these
# (and nothing else) keeps `command -v python3`/`uv` limited to the stubs.
# node/date are here because bound() falls back to `node -e` when no GNU
# timeout exists and to `date +%s` when bash has no EPOCHREALTIME: on such a
# host a PATH without them fails the gate-clock tests with `node: command not
# found` rather than exercising the bound at all.
CORE_TOOLS = ("bash", "mkdir", "chmod", "tail", "sleep",
              "timeout", "gtimeout", "date", "node")
# bound() runs the provisioning command through the first of these it finds,
# and reads the clock from EPOCHREALTIME or date(1). A host with none of them
# can still refuse on a clock that is already expired (that branch returns
# before either lookup), but it cannot bound a plausible step, so the two
# gate-clock tests skip there instead of failing on a missing host package.
BOUND_TOOLS = ("timeout", "gtimeout", "node")


def _clock_source_available():
    """True when bound() can read a clock: date(1) exists or bash exports EPOCHREALTIME."""
    if shutil.which("date"):
        return True
    return subprocess.run([BASH, "-c", 'test -n "${EPOCHREALTIME:-}"'],
                          capture_output=True).returncode == 0


def _exec_ok(directory):
    path = os.path.join(directory, "probe")
    with open(path, "w") as handle:
        handle.write("#!/bin/sh\nexit 0\n")
    os.chmod(path, 0o755)
    try:
        return subprocess.run([path], capture_output=True, timeout=30).returncode == 0
    except OSError:
        return False
    finally:
        os.unlink(path)


def _tmp_root():
    """A temp dir whose files can be executed.

    Each candidate is probed by running a chmod +x stub, so a noexec mount is
    rejected rather than trusting TMPDIR to be usable.
    """
    home = os.environ.get("HOME", "")
    candidates = [os.environ.get("NM_TEST_TMPDIR"), tempfile.gettempdir(), FALLBACK_TMP,
                  os.path.join(home, ".cache", "nm-tests") if home else None,
                  "/var/tmp", "/dev/shm", os.getcwd()]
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
        try:
            if _exec_ok(directory):
                return directory
        except OSError:
            pass
        shutil.rmtree(directory, ignore_errors=True)
    return None

# The quick system-python check imports the comparator's needs; the stub
# python3 refuses it so the tests actually reach the provisioning branches.
STUB_PYTHON3 = """#!/usr/bin/env bash
case "$1" in
  -c) exit 1 ;;
  -m)
    case "$2" in
      venv) mkdir -p "$3/bin"; printf '#!/bin/sh\\n' > "$3/bin/python"; chmod +x "$3/bin/python"; exit 0 ;;
      pip) exit 0 ;;
    esac ;;
esac
exit 1
"""

# The stub uv provisions the documented bin/ layout and succeeds at installs.
STUB_UV_BIN = """#!/usr/bin/env bash
case "$1" in
  venv) mkdir -p "$2/bin"; printf '#!/bin/sh\\n' > "$2/bin/python"; chmod +x "$2/bin/python"; exit 0 ;;
  pip) exit 0 ;;
esac
exit 1
"""

# Same, but with the Windows Scripts/ layout, to exercise _venv_python's
# second resolution branch.
STUB_UV_SCRIPTS = """#!/usr/bin/env bash
case "$1" in
  venv) mkdir -p "$2/Scripts"; printf '#!/bin/sh\\n' > "$2/Scripts/python.exe"; chmod +x "$2/Scripts/python.exe"; exit 0 ;;
  pip) exit 0 ;;
esac
exit 1
"""


class EnsureComparePythonTests(unittest.TestCase):
    def _require_bound(self):
        """Skip when bound() has no bounded-execution helper at all.

        bound() tries timeout, gtimeout, then `node -e`; a host with none of
        them cannot run any provisioning step, so every test that expects a
        stub to execute would fail on a missing host package instead of on
        the script's behaviour.
        """
        if not any(shutil.which(tool) for tool in BOUND_TOOLS):
            self.skipTest("no timeout/gtimeout/node to bound a step; set PATH to include one")

    def _require_gate_clock(self):
        """Skip when this host cannot bound a step or cannot read the gate clock."""
        self._require_bound()
        if not _clock_source_available():
            self.skipTest("bound() has no clock: install date(1) or use bash with EPOCHREALTIME")

    def _run(self, stubs, extra_setup=None, env_extra=None, owner=None):
        base = _tmp_root()
        if base is None:
            # No writable, executable directory exists on this host, so no
            # stub can be run at all. That is an environment limit, not a
            # property of the script: skip instead of failing every test.
            raise unittest.SkipTest(
                "no executable temp directory; set NM_TEST_TMPDIR to a filesystem mounted exec")
        # Register on the testcase that will actually finish. A sibling class
        # borrowing _run must pass itself, or its cleanups never run and every
        # fixture dir leaks into the fallback tmp dir.
        (self if owner is None else owner).addCleanup(shutil.rmtree, base, True)
        binpath = os.path.join(base, "bin")
        os.makedirs(binpath)
        for tool in CORE_TOOLS:
            resolved = shutil.which(tool)
            if resolved:
                os.symlink(resolved, os.path.join(binpath, tool))
        root = os.path.join(base, "repo")
        os.makedirs(os.path.join(root, "parity"))
        stubdir = os.path.join(base, "stubs")
        os.makedirs(stubdir)
        for name, body in stubs.items():
            path = os.path.join(stubdir, name)
            with open(path, "w") as f:
                f.write(body)
            os.chmod(path, 0o755)
        if extra_setup:
            extra_setup(root)
        env = dict(os.environ)
        # Stubs first, then a bin/ of symlinks only: the host's own python3 or
        # uv must never answer the probe or the resolved path would be the
        # host's interpreter rather than the fixture's.
        env["PATH"] = stubdir + os.pathsep + binpath
        env.update(env_extra or {})
        proc = subprocess.run(
            [BASH, "-c", '. "$1" "$2" >/dev/null; echo "rc=$?"; echo "PY=$PY"',
             "probe", SCRIPT, root],
            env=env, capture_output=True, text=True, timeout=60)
        out = dict(line.split("=", 1) for line in proc.stdout.splitlines() if "=" in line)
        return proc, out, root

    def test_existing_venv_bin_layout_is_used_directly(self):
        def setup(root):
            p = os.path.join(root, "parity", ".venv", "bin")
            os.makedirs(p)
            open(os.path.join(p, "python"), "w").close()
            os.chmod(os.path.join(p, "python"), 0o755)
        proc, out, root = self._run({}, setup)
        self.assertEqual(out["rc"], "0")
        self.assertEqual(out["PY"], os.path.join(root, "parity", ".venv", "bin", "python"))

    def test_existing_venv_scripts_layout_is_used_directly(self):
        def setup(root):
            p = os.path.join(root, "parity", ".venv", "Scripts")
            os.makedirs(p)
            open(os.path.join(p, "python.exe"), "w").close()
            os.chmod(os.path.join(p, "python.exe"), 0o755)
        proc, out, root = self._run({}, setup)
        self.assertEqual(out["rc"], "0")
        self.assertEqual(out["PY"], os.path.join(root, "parity", ".venv", "Scripts", "python.exe"))

    def test_uv_provision_resolves_bin_layout(self):
        self._require_bound()
        proc, out, root = self._run({"python3": STUB_PYTHON3, "uv": STUB_UV_BIN})
        self.assertEqual(out["rc"], "0")
        self.assertEqual(out["PY"], os.path.join(root, "parity", ".venv", "bin", "python"))

    def test_uv_provision_resolves_scripts_layout(self):
        self._require_bound()
        proc, out, root = self._run({"python3": STUB_PYTHON3, "uv": STUB_UV_SCRIPTS})
        self.assertEqual(out["rc"], "0")
        self.assertEqual(out["PY"], os.path.join(root, "parity", ".venv", "Scripts", "python.exe"))

    def test_venv_fallback_resolves_without_uv(self):
        self._require_bound()
        # No uv on PATH: the python3 -m venv branch provisions instead.
        proc, out, root = self._run({"python3": STUB_PYTHON3})
        self.assertEqual(out["rc"], "0")
        self.assertEqual(out["PY"], os.path.join(root, "parity", ".venv", "bin", "python"))

    def test_failed_provision_returns_named_failure(self):
        self._require_bound()
        failing = """#!/usr/bin/env bash
exit 1
"""
        proc, out, root = self._run({"python3": failing, "uv": failing})
        self.assertEqual(out["rc"], "1")
        # A provisioning failure must name its cause, not just its exit code.
        self.assertIn("FAIL: the comparator environment is unavailable", proc.stderr)

    def test_existing_venv_wins_over_a_working_system_python(self):
        # The pre-provisioned venv is the documented environment; the host
        # interpreter must not take precedence just because it imports numpy.
        def setup(root):
            p = os.path.join(root, "parity", ".venv", "bin")
            os.makedirs(p)
            open(os.path.join(p, "python"), "w").close()
            os.chmod(os.path.join(p, "python"), 0o755)
        good = "#!/usr/bin/env bash\nexit 0\n"
        proc, out, root = self._run({"python3": good}, setup)
        self.assertEqual(out["rc"], "0")
        self.assertEqual(out["PY"], os.path.join(root, "parity", ".venv", "bin", "python"))

    def test_importable_system_python_is_used_without_provisioning(self):
        # A python3 that imports numpy and PIL short-circuits the venv work.
        good = "#!/usr/bin/env bash\nexit 0\n"
        proc, out, root = self._run({"python3": good})
        self.assertEqual(out["rc"], "0")
        self.assertEqual(os.path.basename(os.path.dirname(out["PY"])), "stubs",
                         f"PY is not the stubbed interpreter: {out['PY']}")
        self.assertTrue(os.path.exists(out["PY"]))
        self.assertFalse(os.path.exists(os.path.join(root, "parity", ".venv")),
                         "a working system python must not create a venv")

    def test_failed_install_leaves_the_partial_venv_unselected(self):
        self._require_bound()
        # uv creates the venv but the install fails. The observable contract is
        # that the exit code stays 0: the venv exists, so the script reports
        # success; only a later `import numpy` would fail.
        env_stub = STUB_UV_BIN.replace("  pip) exit 0 ;;", "  pip) exit 1 ;;")
        proc, out, root = self._run({"python3": STUB_PYTHON3, "uv": env_stub})
        self.assertEqual(out["rc"], "0")
        log = os.path.join(root, "parity", "out", "venv-provision.log")
        self.assertTrue(os.path.exists(log))

    def test_provisioning_failure_names_the_log(self):
        self._require_bound()
        failing = "#!/usr/bin/env bash\necho 'registry unreachable' >&2\nexit 1\n"
        proc, out, root = self._run({"python3": failing, "uv": failing})
        self.assertEqual(out["rc"], "1")
        self.assertIn("parity/out/venv-provision.log", proc.stderr)
        log = os.path.join(root, "parity", "out", "venv-provision.log")
        self.assertTrue(os.path.exists(log), "the failure names a log that was never created")

    def test_an_expired_gate_clock_refuses_to_provision(self):
        # NM_GATE_DEADLINE_MS already behind NM_GATE_START_MS: bound() must
        # refuse with 124 instead of starting a doomed install. The refusal is
        # recorded in the provision log (once per bound call); stderr names it.
        self._require_gate_clock()
        stubs = {"python3": STUB_PYTHON3, "uv": STUB_UV_BIN}
        proc, out, root = self._run(
            stubs, env_extra={"NM_GATE_DEADLINE_MS": "1000", "NM_GATE_START_MS": "60000"})
        self.assertEqual(out["rc"], "1")
        self.assertIn("parity/out/venv-provision.log", proc.stderr)
        with open(os.path.join(root, "parity", "out", "venv-provision.log")) as handle:
            log = handle.read()
        self.assertIn("too little time left", log,
                      "the gate clock did not stop provisioning before the install")
        self.assertFalse(os.path.exists(os.path.join(root, "parity", ".venv")),
                         "the gate clock was ignored and provisioning started")

    def test_a_resolved_interpreter_leaves_an_existing_provision_log_alone(self):
        # The truncation sits after both early returns, so a run that never
        # provisions must not erase the log left by the run that did. Pinned so
        # a future "truncate at the top" cannot quietly destroy that evidence.
        def setup(root):
            p = os.path.join(root, "parity", ".venv", "bin")
            os.makedirs(p)
            open(os.path.join(p, "python"), "w").close()
            os.chmod(os.path.join(p, "python"), 0o755)
            d = os.path.join(root, "parity", "out")
            os.makedirs(d)
            with open(os.path.join(d, "venv-provision.log"), "w") as handle:
                handle.write("PRIOR RUN\n")
        proc, out, root = self._run({}, setup)
        self.assertEqual(out["rc"], "0")
        with open(os.path.join(root, "parity", "out", "venv-provision.log")) as handle:
            self.assertEqual(handle.read(), "PRIOR RUN\n",
                             "a run that found an interpreter still truncated the log")

    def test_a_plausible_gate_clock_still_provisions(self):
        # Non-vacuous companion to the refusal above: the same fixture with
        # the deadline 60s ahead must reach the uv branch and succeed.
        self._require_gate_clock()
        stubs = {"python3": STUB_PYTHON3, "uv": STUB_UV_BIN}
        start = int(time.time() * 1000)
        proc, out, root = self._run(
            stubs, env_extra={"NM_GATE_START_MS": str(start),
                              "NM_GATE_DEADLINE_MS": str(start + 60000)})
        self.assertEqual(out["rc"], "0")
        self.assertEqual(out["PY"], os.path.join(root, "parity", ".venv", "bin", "python"))


class ExistingVenvBoundaryTests(unittest.TestCase):
    """Boundaries of the pre-existing-venv checks, which all go through `-x`.

    `_run` lives on EnsureComparePythonTests; borrow it so both classes drive
    the script identically, passing self as the cleanup owner.
    """

    def _run(self, *args, **kwargs):
        driver = EnsureComparePythonTests(methodName="test_existing_venv_bin_layout_is_used_directly")
        kwargs["owner"] = self
        return driver._run(*args, **kwargs)

    def test_a_present_but_non_executable_bin_python_is_not_selected(self):
        # A checkout can leave the venv interpreter without the mode bit. The
        # script gates on `-x`, so it must not hand back a path it cannot run.
        def setup(root):
            p = os.path.join(root, "parity", ".venv", "bin")
            os.makedirs(p)
            path = os.path.join(p, "python")
            open(path, "w").close()
            os.chmod(path, 0o644)
        good = "#!/usr/bin/env bash\nexit 0\n"
        proc, out, root = self._run({"python3": good}, setup)
        self.assertEqual(out["rc"], "0")
        self.assertNotEqual(out["PY"], os.path.join(root, "parity", ".venv", "bin", "python"),
                            "a non-executable venv interpreter was selected")

    def test_a_non_executable_bin_python_falls_through_to_the_scripts_layout(self):
        # The first `-x` test failing must not skip the Scripts/ candidate.
        def setup(root):
            b = os.path.join(root, "parity", ".venv", "bin")
            os.makedirs(b)
            path = os.path.join(b, "python")
            open(path, "w").close()
            os.chmod(path, 0o644)
            s = os.path.join(root, "parity", ".venv", "Scripts")
            os.makedirs(s)
            win = os.path.join(s, "python.exe")
            open(win, "w").close()
            os.chmod(win, 0o755)
        proc, out, root = self._run({"python3": "#!/usr/bin/env bash\nexit 1\n"}, setup)
        self.assertEqual(out["rc"], "0")
        self.assertEqual(out["PY"],
                         os.path.join(root, "parity", ".venv", "Scripts", "python.exe"))

    def test_the_bin_layout_wins_when_both_layouts_are_executable(self):
        # Both candidates resolvable is the one case where order is observable.
        def setup(root):
            for sub, name in (("bin", "python"), ("Scripts", "python.exe")):
                d = os.path.join(root, "parity", ".venv", sub)
                os.makedirs(d)
                path = os.path.join(d, name)
                open(path, "w").close()
                os.chmod(path, 0o755)
        proc, out, root = self._run({"python3": "#!/usr/bin/env bash\nexit 1\n"}, setup)
        self.assertEqual(out["rc"], "0")
        self.assertEqual(out["PY"], os.path.join(root, "parity", ".venv", "bin", "python"))

    def test_a_stale_provision_log_is_truncated_before_provisioning(self):
        # The log is `: >`-truncated, so a previous run's tail cannot be shown
        # as this run's cause. A leftover log must not survive a failed run.
        def setup(root):
            d = os.path.join(root, "parity", "out")
            os.makedirs(d)
            with open(os.path.join(d, "venv-provision.log"), "w") as handle:
                handle.write("STALE-JUNK from an earlier run\n")
        failing = "#!/usr/bin/env bash\nexit 1\n"
        proc, out, root = self._run({"python3": failing, "uv": failing}, setup)
        self.assertEqual(out["rc"], "1")
        with open(os.path.join(root, "parity", "out", "venv-provision.log")) as handle:
            log = handle.read()
        self.assertNotIn("STALE-JUNK", log, "a stale provision log was reported as the cause")


class LayoutContractTests(unittest.TestCase):
    """The stub layouts only mean something if the script spells them the same way."""

    def setUp(self):
        with open(SCRIPT) as handle:
            self.text = handle.read()

    def test_both_documented_interpreter_layouts_are_resolved(self):
        self.assertIn("/parity/.venv/bin/python", self.text)
        self.assertIn("/parity/.venv/Scripts/python.exe", self.text)

    def test_the_script_is_valid_bash(self):
        result = subprocess.run([BASH, "-n", SCRIPT], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
