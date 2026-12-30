"""Noisemaker version claims in the tracked docs must name the parity pin.

The root README and the changelog state which Noisemaker release the addon
is synced to. scripts/parity-summary pins the reference revision the port
is bound to. For an untagged revision the claim names the first release
that contains it.

The check is offline first. When a local reference checkout holds the pin
commit (NM_REFERENCE_ROOT, PARITY_REFERENCE_CACHE or the pin-clone cache),
the release comes from that checkout's tags and no network is touched. A
checkout that has the pin but no tag to name its release with — a shallow
pin-clone cache carries no tags at all — cannot resolve the binding.
When no usable checkout exists the test prints a visible notice and checks
only that the tracked docs agree with one another, so the engine-free gate
never needs the network and never reports a skip. The remote-listing and
history-walk paths stay covered by the mocked tests below.

The scan covers the tracked docs that test_doc_count_claims scans, with
whitespace collapsed so a claim that wraps across lines still matches.
"""
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE = sys.modules[__name__]
ROOT = Path(__file__).resolve().parent.parent
REFERENCE_URL = "https://github.com/noisefactorllc/noisemaker"
# A release version, with an optional semver prerelease part such as -pre.22.
# The prerelease part ends at the last identifier, so a sentence period after
# the version is not part of it.
VERSION = r"\d+\.\d+\.\d+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
CLAIM_RE = re.compile(rf"Noisemaker ({VERSION})")
# A PIN line may be indented with spaces or tabs and may be shell-quoted.
# The optional \r keeps a CRLF checkout readable: "$" sits before \n, not
# before the \r that precedes it, so a bare "$" would miss the line.
PIN_RE = re.compile(r"^[ \t]*PIN=(['\"]?)([0-9a-f]{40})\1\r?$", re.MULTILINE)


def _pin():
    script = ROOT / "scripts" / "parity-summary"
    try:
        # Decode explicitly: the script carries non-ASCII text, so a C locale
        # or an ASCII-coerced interpreter must not decide whether this parses.
        text = script.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        # A non-UTF-8 byte in the script would otherwise escape as a bare
        # traceback and hide which file the pin scan could not parse.
        raise AssertionError(f"cannot read {script}: {error}") from error
    match = PIN_RE.search(text)
    if not match:
        raise AssertionError("scripts/parity-summary has no PIN line")
    return match.group(2)


def _releases_at(sha, ls_remote_output):
    """Release versions whose tag resolves to sha, from git ls-remote --tags output.

    An annotated tag appears twice, as the tag object and peeled with ^{}.
    The peeled line names the commit; a lightweight tag names it directly.
    """
    found = set()
    for line in ls_remote_output.splitlines():
        parts = line.split("\t")
        if len(parts) != 2 or parts[0] != sha:
            continue
        match = re.fullmatch(rf"refs/tags/v({VERSION})(\^\{{\}})?", parts[1])
        if match:
            found.add(match.group(1))
    return found


def _versions_from_tags(names):
    """Release versions among bare tag names such as v2.0.0-pre.24."""
    return [name[1:] for name in names if re.fullmatch(rf"v{VERSION}", name)]


def _is_parity_series(version):
    """True for a 2.x release, the only series parity is bound to.

    A 1.x tag in the same checkout names an unrelated product line; it can
    never be the release the 2.x parity pin belongs to.
    """
    return version.split(".")[0] == "2"


def _release_key(version):
    release, _, pre = version.partition("-")
    # Numeric identifiers sort before text. A final release follows its prereleases.
    identifiers = tuple((0, int(part)) if part.isdigit() else (1, part)
                        for part in pre.split(".") if part)
    return tuple(map(int, release.split("."))), not pre, identifiers


def _first_containing_release(pin):
    # Fetch commit history without trees or blobs. A depth cutoff can hide the pin.
    with tempfile.TemporaryDirectory() as directory:
        def git(*args):
            return subprocess.run(
                ["git", *args], cwd=directory, capture_output=True, text=True,
                timeout=120, check=True,
            ).stdout

        git("init", "--quiet", "--bare", "--initial-branch=main")
        git("fetch", "--quiet", "--no-tags", "--filter=tree:0", REFERENCE_URL,
            pin, "refs/tags/v2.*:refs/releases/v2.*")
        refs = git("for-each-ref", f"--contains={pin}", "--format=%(refname:strip=2)",
                   "refs/releases/")
    versions = _versions_from_tags(refs.splitlines())
    if not versions:
        raise AssertionError(f"no published Noisemaker 2.x release contains parity pin {pin}")
    return min(versions, key=_release_key)


def _local_reference():
    """A local reference checkout that holds the pin commit, or None.

    Nothing is fetched: a checkout without the pin commit is unusable here.
    """
    pin = _pin()
    candidates = (
        os.environ.get("NM_REFERENCE_ROOT", ""),
        os.environ.get("PARITY_REFERENCE_CACHE", ""),
        str(Path(os.environ.get("TMPDIR", "/tmp")) / "noisemaker-reference"),
    )
    for candidate in candidates:
        root = Path(candidate)
        if not root.name or not ((root / ".git").exists() or (root / "HEAD").exists()):
            continue
        present = subprocess.run(
            ["git", "-C", str(root), "cat-file", "-e", f"{pin}^{{commit}}"],
            capture_output=True, text=True, timeout=60,
        )
        if present.returncode == 0:
            return root
    return None


def _release_from_checkout(root, pin):
    """Release version for the pin commit, from the local checkout's tags.

    Returns None when the checkout holds the pin commit but no tag names its
    release — a shallow pin clone carries the commit and no tags at all. That
    is an unresolvable binding, not a failure of the docs: the caller falls
    back to the offline notice instead of reporting a false mismatch.
    """
    def run(*args, check=True):
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True,
            timeout=60, check=check,
        ).stdout

    # for-each-ref --contains on an unknown commit exits 129, so prove the
    # commit is there and report the documented message instead of a traceback.
    if subprocess.run(
        ["git", "-C", str(root), "cat-file", "-e", f"{pin}^{{commit}}"],
        capture_output=True, text=True, timeout=60,
    ).returncode != 0:
        raise AssertionError(f"no published Noisemaker 2.x release contains parity pin {pin}")

    # A tag pointing at the commit names its release directly. An annotated
    # tag is peeled by git, so it is listed here too.
    exact = {v for v in _versions_from_tags(run("tag", "--points-at", pin).splitlines())
             if _is_parity_series(v)}
    if len(exact) == 1:
        return exact.pop()
    if exact:
        raise AssertionError(
            f"the parity pin {pin} resolves to {sorted(exact)} "
            f"release tags; expected exactly one"
        )
    refs = run("for-each-ref", f"--contains={pin}", "--format=%(refname:strip=2)",
               "refs/tags/")
    containing = [v for v in _versions_from_tags(refs.splitlines())
                  if _is_parity_series(v)]
    if not containing:
        return None
    return min(containing, key=_release_key)


def _pin_release():
    """Release for the pin, from the remote listing or a history walk."""
    pin = _pin()
    try:
        listed = subprocess.run(
            ["git", "ls-remote", "--tags", REFERENCE_URL],
            capture_output=True, text=True, timeout=120,
        )
    except subprocess.TimeoutExpired as error:
        raise AssertionError(
            f"git ls-remote --tags {REFERENCE_URL} timed out after {error.timeout}s"
        ) from error
    if listed.returncode != 0:
        raise AssertionError(
            f"git ls-remote --tags {REFERENCE_URL} failed "
            f"(exit {listed.returncode}): {listed.stderr.strip()}"
        )
    releases = _releases_at(pin, listed.stdout)
    if len(releases) == 1:
        return releases.pop()
    if releases:
        raise AssertionError(
            f"the parity pin {pin} resolves to {sorted(releases)} "
            f"release tags; expected exactly one"
        )
    return _first_containing_release(pin)


def _tracked_docs():
    listed = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "*.md", "*.txt", "*.cfg", "export-kit/*"],
        capture_output=True, text=True, timeout=60,
    )
    if listed.returncode != 0:
        raise AssertionError("git ls-files failed: " + listed.stderr)
    return [ROOT / name for name in listed.stdout.splitlines() if name]


def _version_claims(paths):
    found = {}
    for path in paths:
        try:
            relative = path.relative_to(ROOT).as_posix()
        except ValueError as error:
            # A path outside ROOT cannot be named relative to the docs root;
            # report it as a named failure, not a bare ValueError traceback.
            raise AssertionError(
                f"the doc scan listed {path}, which is outside {ROOT}"
            ) from error
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as error:
            # A tracked doc that cannot be read would otherwise escape as a
            # bare traceback and hide which file broke the claim scan.
            raise AssertionError(f"cannot read the tracked doc {relative}: {error}") from error
        flat = " ".join(text.split())
        for version in CLAIM_RE.findall(flat):
            found.setdefault(version, set()).add(relative)
    return found


class DocVersionClaimTests(unittest.TestCase):
    def test_untagged_pin_uses_first_containing_release_despite_newer_tags(self):
        pin = "d" * 40
        versions = ["2.0.0-pre.8", "2.0.0-pre.9", "2.0.0-pre.10", "2.0.0"]
        listing = "\n".join(f"{i:040x}\trefs/tags/v{v}" for i, v in enumerate(versions, 1))
        containing = "v2.0.0\nv2.0.0-pre.10\nv2.0.0-pre.9\n"

        def run(args, **kwargs):
            if "ls-remote" in args:
                output = listing
            elif "for-each-ref" in args:
                self.assertIn(f"--contains={pin}", args)
                output = containing
            else:
                self.assertTrue("init" in args or "fetch" in args)
                output = ""
            return subprocess.CompletedProcess(args, 0, output, "")

        with patch.object(MODULE, "_pin", return_value=pin), patch.object(subprocess, "run", run):
            self.assertEqual(_pin_release(), "2.0.0-pre.9")
            containing = ""
            with self.assertRaisesRegex(AssertionError, "no published .* release contains"):
                _pin_release()

    def test_release_tags_resolve_peeled_and_lightweight(self):
        sha = "a" * 40
        output = "\n".join([
            f"{'b' * 40}\trefs/tags/v1.0.10",
            f"{sha}\trefs/tags/v1.0.10^{{}}",
            f"{sha}\trefs/tags/kit-1",
            f"{'c' * 40}\trefs/tags/v1.0.11",
        ])
        self.assertEqual(_releases_at(sha, output), {"1.0.10"})
        self.assertEqual(_releases_at("c" * 40, output), {"1.0.11"})
        self.assertEqual(_releases_at("d" * 40, output), set())
        # A trailing carriage return, as a Windows-side listing carries, must
        # not hide the peeled line the pin needs.
        self.assertEqual(_releases_at(sha, output.replace("\n", "\r\n")), {"1.0.10"})
        # Malformed lines are ignored rather than raising.
        self.assertEqual(_releases_at(sha, "junk\n\n\trefs/tags/v2.0.0\n"), set())

    def test_prerelease_tags_and_claims_keep_their_prerelease_part(self):
        sha = "e" * 40
        output = "\n".join([
            f"{'f' * 40}\trefs/tags/v2.0.0-pre.22",
            f"{sha}\trefs/tags/v2.0.0-pre.22^{{}}",
            f"{'a' * 40}\trefs/tags/v2.0.0-pre.21^{{}}",
        ])
        self.assertEqual(_releases_at(sha, output), {"2.0.0-pre.22"})
        self.assertEqual(
            CLAIM_RE.findall("synced to Noisemaker 2.0.0-pre.22. Noisemaker 1.5.46, Noisemaker 2.0.0"),
            ["2.0.0-pre.22", "1.5.46", "2.0.0"],
        )
        # A version glued to a path or a tag prefix is not a claim of its own.
        self.assertEqual(CLAIM_RE.findall("Noisemaker 2.0.0-pre.24-rc"), ["2.0.0-pre.24-rc"])

    def test_release_key_orders_numeric_identifiers_then_final_release(self):
        ordered = ["2.0.0-pre.9", "2.0.0-pre.10", "2.0.0-pre.10.1",
                   "2.0.0-pre.beta", "2.0.0"]
        self.assertEqual(sorted(reversed(ordered), key=_release_key), ordered)
        # The case the pin walk depends on: pre.9 precedes pre.10 numerically.
        self.assertLess(_release_key("2.0.0-pre.9"), _release_key("2.0.0-pre.10"))
        # A final release sorts after every prerelease of the same version.
        for pre in ("2.0.0-pre.10", "2.0.0-pre.beta", "2.0.0-1"):
            self.assertLess(_release_key(pre), _release_key("2.0.0"))

    def test_pin_parsing_accepts_tabs_and_quotes_and_rejects_short_shas(self):
        cases = {
            "  PIN=" + "a" * 40 + "\n": "a" * 40,
            "\tPIN='" + "b" * 40 + "'\n": "b" * 40,
            'PIN="' + "c" * 40 + '"\n': "c" * 40,
            # A CRLF checkout: "$" alone would stop at the \r and miss the line.
            "  PIN=" + "e" * 40 + "\r\n": "e" * 40,
        }
        for text, expected in cases.items():
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "scripts").mkdir()
                (root / "scripts" / "parity-summary").write_text(text, encoding="utf-8")
                with patch.object(MODULE, "ROOT", root):
                    self.assertEqual(_pin(), expected)
        with patch.object(Path, "read_text", return_value="PIN=" + "d" * 40 + "\n") as reader:
            self.assertEqual(_pin(), "d" * 40)
            self.assertEqual(reader.call_args.kwargs.get("encoding"), "utf-8",
                             "the pin read must name its encoding")
        for text in ("PIN=" + "a" * 39 + "\n", "PIN=" + "A" * 40 + "\n",
                     "PIN=${PIN:-" + "a" * 40 + "}\n", "# PIN=" + "a" * 40 + "\n"):
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "scripts").mkdir()
                (root / "scripts" / "parity-summary").write_text(text, encoding="utf-8")
                with patch.object(MODULE, "ROOT", root):
                    with self.assertRaisesRegex(AssertionError, "no PIN line"):
                        _pin()

    def test_version_claims_flatten_wrapped_claims_and_name_the_bad_doc(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good = root / "a.md"
            good.write_text("synced to Noisemaker\n   2.0.0-pre.24\n", encoding="utf-8")
            with patch.object(MODULE, "ROOT", root):
                self.assertEqual(_version_claims([good]), {"2.0.0-pre.24": {"a.md"}})
            bad = root / "b.md"
            bad.write_bytes("caf\u00e9 Noisemaker 2.0.0\n".encode("latin-1"))
            with patch.object(MODULE, "ROOT", root):
                with self.assertRaisesRegex(AssertionError, "cannot read the tracked doc b.md"):
                    _version_claims([bad])
                missing = root / "gone.md"
                with self.assertRaisesRegex(AssertionError, "cannot read the tracked doc gone.md"):
                    _version_claims([missing])
                # A path outside ROOT must fail as a named assertion, not as a
                # bare ValueError that hides which listing broke the scan.
                outside = Path(tempfile.gettempdir()) / "outside-claims.md"
                with self.assertRaisesRegex(AssertionError, "outside"):
                    _version_claims([outside])

    def _checkout(self, directory, commits=1):
        def git(*args):
            result = subprocess.run(
                ["git", "-C", directory, "-c", "commit.gpgsign=false", *args],
                capture_output=True, text=True, timeout=60,
                env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
                     "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"},
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout.strip()

        git("init", "--quiet")
        for index in range(commits):
            git("commit", "--quiet", "--allow-empty", "-m", f"c{index}")
        return git("rev-parse", "HEAD")

    def test_checkout_tags_resolve_lightweight_and_annotated_offline(self):
        with tempfile.TemporaryDirectory() as directory:
            head = self._checkout(directory)

            def git(*args):
                result = subprocess.run(
                    ["git", "-C", directory, "-c", "commit.gpgsign=false", *args],
                    capture_output=True, text=True, timeout=60,
                    env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
                         "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"},
                )
                self.assertEqual(result.returncode, 0, result.stderr)

            git("tag", "kit-1")
            git("tag", "v2.0.0-pre.24")
            self.assertEqual(_release_from_checkout(directory, head), "2.0.0-pre.24")
            # An annotated tag lands at the same commit; its own release must win.
            git("tag", "-a", "-m", "note", "v2.0.0")
            with self.assertRaisesRegex(AssertionError, "resolves to .* expected exactly one"):
                _release_from_checkout(directory, head)

    def test_checkout_falls_back_to_containing_release_for_a_bare_pin(self):
        with tempfile.TemporaryDirectory() as directory:
            def git(*args):
                result = subprocess.run(
                    ["git", "-C", directory, "-c", "commit.gpgsign=false", *args],
                    capture_output=True, text=True, timeout=60,
                    env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
                         "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()

            git("init", "--quiet")
            git("commit", "--quiet", "--allow-empty", "-m", "c0")
            pin = git("rev-parse", "HEAD")
            git("commit", "--quiet", "--allow-empty", "-m", "c1")
            git("tag", "v2.0.0-pre.24")
            self.assertEqual(_release_from_checkout(directory, pin), "2.0.0-pre.24")
            git("tag", "v2.0.0-pre.25")
            self.assertEqual(_release_from_checkout(directory, pin), "2.0.0-pre.24")
            with self.assertRaisesRegex(AssertionError, "no published .* release contains"):
                _release_from_checkout(directory, "f" * 40)

    def test_shallow_pin_clone_without_tags_is_unresolvable_not_a_failure(self):
        """A pin-clone cache (git init + fetch --depth 1 + checkout --detach)
        holds the pin commit but no tags, exactly as scripts/parity-summary
        builds it. It must resolve to None so the notice path runs, not raise.
        """
        with tempfile.TemporaryDirectory() as source, \
                tempfile.TemporaryDirectory() as cache:
            def source_git(*args):
                result = subprocess.run(
                    ["git", "-C", source, "-c", "commit.gpgsign=false", *args],
                    capture_output=True, text=True, timeout=60,
                    env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
                         "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()

            source_git("init", "--quiet")
            source_git("commit", "--quiet", "--allow-empty", "-m", "c0")
            pin = source_git("rev-parse", "HEAD")
            source_git("tag", "v2.0.0-pre.24")

            def cache_git(*args):
                result = subprocess.run(
                    ["git", "-C", cache, *args],
                    capture_output=True, text=True, timeout=60,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()

            cache_git("init", "--quiet")
            cache_git("remote", "add", "origin", source)
            cache_git("fetch", "--quiet", "--depth", "1", "origin", pin)
            cache_git("checkout", "--quiet", "--detach", pin)
            # The pin commit is present; no tag survives the shallow fetch.
            self.assertEqual(cache_git("rev-parse", "HEAD"), pin)
            self.assertEqual(cache_git("tag", "-l"), "")
            self.assertIsNone(_release_from_checkout(cache, pin))

    def test_end_to_end_tagless_cache_takes_the_notice_path(self):
        """With a tagless pin clone at $TMPDIR/noisemaker-reference the check
        must pass on correct docs and print the notice, never fail on them."""
        with tempfile.TemporaryDirectory() as source, \
                tempfile.TemporaryDirectory() as tmp:
            def source_git(*args):
                result = subprocess.run(
                    ["git", "-C", source, "-c", "commit.gpgsign=false", *args],
                    capture_output=True, text=True, timeout=60,
                    env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
                         "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()

            source_git("init", "--quiet")
            source_git("commit", "--quiet", "--allow-empty", "-m", "c0")
            pin = source_git("rev-parse", "HEAD")
            cache = Path(tmp) / "noisemaker-reference"
            cache.mkdir()
            for args in (("init", "--quiet"),
                         ("remote", "add", "origin", source),
                         ("fetch", "--quiet", "--depth", "1", "origin", pin),
                         ("checkout", "--quiet", "--detach", pin)):
                result = subprocess.run(["git", "-C", str(cache), *args],
                                        capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)

            with patch.dict(os.environ, {"TMPDIR": tmp, "NM_REFERENCE_ROOT": "",
                                         "PARITY_REFERENCE_CACHE": ""}), \
                    patch.object(MODULE, "_pin", return_value=pin):
                self.assertEqual(_local_reference(), cache)
                # Correct docs naming the release the pin belongs to. Before
                # the fix this raised 'no published release contains the pin'
                # on a machine whose docs were right.
                with patch.object(MODULE, "_version_claims",
                                  return_value={"2.0.0-pre.24": {"README.md"}}), \
                        patch.object(MODULE, "_tracked_docs", return_value=[]):
                    self.test_doc_version_claims_name_the_parity_pin_release()

    def test_pin_reports_a_non_utf8_script_as_a_named_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            (root / "scripts" / "parity-summary").write_bytes(
                b"# caf\xe9\nPIN=" + b"a" * 40 + b"\n")
            with patch.object(MODULE, "ROOT", root):
                with self.assertRaisesRegex(AssertionError, "cannot read .*parity-summary"):
                    _pin()

    def test_checkout_with_only_unrelated_tags_is_also_unresolvable(self):
        with tempfile.TemporaryDirectory() as directory:
            def git(*args):
                result = subprocess.run(
                    ["git", "-C", directory, "-c", "commit.gpgsign=false", *args],
                    capture_output=True, text=True, timeout=60,
                    env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@e",
                         "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@e"},
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                return result.stdout.strip()

            git("init", "--quiet")
            git("commit", "--quiet", "--allow-empty", "-m", "c0")
            pin = git("rev-parse", "HEAD")
            git("tag", "kit-1")
            git("tag", "v1.5.46")
            # Tags exist but none is a 2.x release, so nothing names the pin.
            self.assertEqual(git("tag", "-l"), "kit-1\nv1.5.46")
            self.assertIsNone(_release_from_checkout(directory, pin))
            # A 1.x tag on the pin itself must not be reported as its release.
            git("tag", "v1.5.47")
            self.assertIsNone(_release_from_checkout(directory, pin))
            # Once a 2.x release exists it wins, even beside the 1.x tags.
            git("tag", "v2.0.0-pre.24")
            self.assertEqual(_release_from_checkout(directory, pin), "2.0.0-pre.24")

    def test_tracked_docs_asks_git_for_the_documented_globs(self):
        calls = []

        def run(args, **kwargs):
            calls.append(list(args))
            return subprocess.CompletedProcess(args, 0, "README.md\nexport-kit/kit/README.template.md\n", "")

        with patch.object(subprocess, "run", run):
            docs = _tracked_docs()
        self.assertEqual(len(calls), 1)
        self.assertIn("-C", calls[0])
        for pathspec in ("*.md", "*.txt", "*.cfg", "export-kit/*"):
            self.assertIn(pathspec, calls[0], f"the doc scan dropped {pathspec}")
        # A listed path is joined onto the repo root, never used relative to cwd.
        self.assertEqual([doc.relative_to(ROOT).as_posix() for doc in docs],
                         ["README.md", "export-kit/kit/README.template.md"])
        failure = subprocess.CompletedProcess([], 1, "", "fatal: not a repo")
        with patch.object(subprocess, "run", lambda *a, **k: failure):
            with self.assertRaisesRegex(AssertionError, "git ls-files failed"):
                _tracked_docs()

    def test_offline_fallback_reports_notice_and_rejects_disagreeing_docs(self):
        def check(claims):
            with patch.object(MODULE, "_local_reference", return_value=None), \
                    patch.object(MODULE, "_version_claims", return_value=claims), \
                    patch.object(MODULE, "_tracked_docs", return_value=[]), \
                    patch.object(MODULE, "_pin", return_value="d" * 40):
                self.test_doc_version_claims_name_the_parity_pin_release()

        check({"2.0.0-pre.24": {"a.md"}})
        with self.assertRaisesRegex(AssertionError, "more than one Noisemaker version"):
            check({"2.0.0-pre.24": {"a.md"}, "2.0.0": {"b.md"}})
        # Agreeing docs are not enough: the single claim must be a 2.x release,
        # or a docs set that drifted to 1.x would pass the offline gate.
        for off_series in ("1.5.46", "9.9.9", "3.0.0-pre.1"):
            with self.assertRaisesRegex(AssertionError, "not a 2.x release"):
                check({off_series: {"a.md"}})

    def test_doc_version_claims_name_the_parity_pin_release(self):
        pin = _pin()
        claims = _version_claims(_tracked_docs())
        self.assertTrue(claims, "no Noisemaker version claim found in the tracked docs")
        root = _local_reference()
        release = _release_from_checkout(root, pin) if root is not None else None
        if release is None:
            # Offline: no checkout holds the pin commit, or the checkout that
            # holds it carries no tag naming the release (a shallow pin clone
            # has no tags at all), so the pin-to-release binding cannot be
            # resolved without the network. The docs must still agree with one
            # another, and the gap is reported, not hidden.
            import sys
            print(
                f"PIN-RELEASE-CHECK: not run: no local reference checkout resolves the "
                f"parity pin {pin[:12]} to a release. The run checked only that the "
                f"tracked docs agree with one another",
                file=sys.stderr,
            )
            self.assertEqual(
                len(claims), 1,
                f"the tracked docs name more than one Noisemaker version: {claims}",
            )
            # One claim is not enough: parity is bound to the 2.x line, so a
            # docs set whose only claim is a 1.x (or any other) version has
            # drifted off the series even though the docs agree with each
            # other. Catch that here, or the gate cannot report it offline.
            only = next(iter(claims))
            self.assertTrue(
                _is_parity_series(only),
                f"the tracked docs name Noisemaker {only}, which is not a "
                f"2.x release of the series the 2.x parity pin belongs to",
            )
            return
        wrong = {version: sorted(files) for version, files in claims.items()
                 if version != release}
        self.assertFalse(
            wrong,
            f"Noisemaker version claims disagree with the parity pin "
            f"release {release}: {wrong}",
        )


if __name__ == "__main__":
    unittest.main()
