"""Noisemaker version claims in the tracked docs must name the parity pin.

The root README and the changelog state which Noisemaker release the addon
is synced to. scripts/parity-summary pins the reference revision the port
is bound to, and that revision's release tag is the source for the claim.
A claim that drifts from the pin release fails here.

The release number exists only as the tag on the pinned commit, so the
test reads the reference repository's tags with git ls-remote. When the
tags cannot be read, the test fails instead of skipping.

The scan covers the tracked docs that test_doc_count_claims scans, with
whitespace collapsed so a claim that wraps across lines still matches.
"""
import re
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REFERENCE_URL = "https://github.com/noisefactorllc/noisemaker"
# A release version, with an optional semver prerelease part such as -pre.22.
# The prerelease part ends at the last identifier, so a sentence period after
# the version is not part of it.
VERSION = r"\d+\.\d+\.\d+(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
CLAIM_RE = re.compile(rf"Noisemaker ({VERSION})")


def _pin():
    text = (ROOT / "scripts" / "parity-summary").read_text()
    match = re.search(r"^ *PIN=([0-9a-f]{40})$", text, re.MULTILINE)
    if not match:
        raise AssertionError("scripts/parity-summary has no PIN line")
    return match.group(1)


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


def _newest_release(ls_remote_output):
    """The newest release version in ls-remote --tags output, or None."""
    found = set()
    for line in ls_remote_output.splitlines():
        parts = line.split("\t")
        if len(parts) != 2:
            continue
        match = re.fullmatch(rf"refs/tags/v({VERSION})(\^\{{\}})?", parts[1])
        if match:
            found.add(match.group(1))
    if not found:
        return None
    def key(version):
        release, _, pre = version.partition("-")
        numbers = [int(part) for part in release.split(".")]
        # A prerelease sorts before its own release; prerelease identifiers
        # compare numerically when they are numeric.
        pre_key = [int(part) if part.isdigit() else part
                   for part in pre.split(".") if part] if pre else None
        return (numbers, pre_key is not None, pre_key or [])
    return max(found, key=key)


def _pin_release():
    pin = _pin()
    listed = subprocess.run(
        ["git", "ls-remote", "--tags", REFERENCE_URL],
        capture_output=True, text=True, timeout=120,
    )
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
    # Between releases the pin may sit ahead of the newest release tag: the
    # sync moves the pin to the reference commit the port was ported from
    # before upstream tags that commit. The claims must still name the newest
    # release, and must not drift from it while the pin runs ahead.
    newest = _newest_release(listed.stdout)
    if newest is None:
        raise AssertionError(
            f"the parity pin {pin} resolves to no release tags and the "
            f"reference publishes none"
        )
    return newest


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
        flat = " ".join(path.read_text(encoding="utf-8").split())
        for version in CLAIM_RE.findall(flat):
            found.setdefault(version, set()).add(path.relative_to(ROOT).as_posix())
    return found


class DocVersionClaimTests(unittest.TestCase):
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

    def test_doc_version_claims_name_the_parity_pin_release(self):
        release = _pin_release()
        claims = _version_claims(_tracked_docs())
        self.assertTrue(claims, "no Noisemaker version claim found in the tracked docs")
        wrong = {version: sorted(files) for version, files in claims.items()
                 if version != release}
        self.assertFalse(
            wrong,
            f"Noisemaker version claims disagree with the parity pin "
            f"release {release}: {wrong}",
        )


if __name__ == "__main__":
    unittest.main()
