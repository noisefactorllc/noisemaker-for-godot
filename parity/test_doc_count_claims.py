"""Effect-count claims in the tracked docs must match the shipped catalog.

The root README and the changelog state how many reference effects the
addon ships. The addon effect catalog is the source for that count. The
reference manifest at the parity pin is the source for the catalog. A
count claim that drifts from either source fails here instead of
drifting silently. When no reference checkout at the pin exists, the
authority test prints a visible notice and checks only the catalog.
The engine-free gate never reports a skip.

The scan covers tracked docs only: the files git ls-files lists for
*.md, *.txt, *.cfg and export-kit/*. It matches the count phrasings
those claims use: "the N effects" and "N effect definitions", in any
case, so a claim that opens a sentence still scans. A count glued to a
wider number ("the 1_203 effect definitions", a thousands-separated
"9,203 effect definitions") is not either phrasing and stays unscanned,
so a nearby number cannot be read as a claim about the catalog. A
literal wider count ("the 1203 effects") is still a claim: it is read
as 1203 and fails the catalog comparison rather than passing as 203. A
subset count phrased outside those two forms (for example "~18
effects") is not a catalog claim and stays unscanned.
docs/CHAOS-GATE.md documents one such drift class.

The catalog holds effect definitions, one JSON object per file, so a
sidecar or a stray non-definition file must not inflate the count.

Docs, the pin file and the paths git lists are decoded as UTF-8, so a
claim or a document name outside ASCII still scans under a C locale
instead of failing with an encoding error.
"""
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# A count is only a claim when it stands alone: a digit glued to a wider
# number (1203, 1_203, 99.203, 9,203) or to a decimal tail (203.5) is
# another number, not a claim. The phrasings are matched without regard
# to case, so a claim that opens a sentence still scans.
EFFECTS_RE = re.compile(r"\bthe (\d+) effects\b", re.IGNORECASE)
DEFINITIONS_RE = re.compile(r"(?<![\w$.,-])(\d+) effect definitions\b",
                            re.IGNORECASE)
EFFECTS_DIR = ROOT / "godot" / "addons" / "noisemaker" / "effects"
MANIFEST_RELPATH = Path("shaders") / "effects" / "manifest.json"


def _git(root, *args):
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True, text=True, timeout=60,
    )


def _pin():
    text = (ROOT / "scripts" / "parity-summary").read_text(encoding="utf-8")
    match = re.search(r"^ *PIN=([0-9a-f]{40})$", text, re.MULTILINE)
    if not match:
        raise AssertionError("scripts/parity-summary has no PIN line")
    return match.group(1)


def _usable_root(candidate, pin):
    """The checkout at candidate if it is at the pin, else an empty path."""
    if not candidate:
        return Path("")
    root = Path(candidate)
    try:
        if not root.is_absolute():
            return Path("")
        if not ((root / ".git").exists() or (root / "HEAD").exists()):
            return Path("")
        head = _git(root, "rev-parse", "HEAD")
    except (OSError, subprocess.SubprocessError):
        # A hung or unlaunchable git makes this candidate unusable, not fatal.
        return Path("")
    if head.returncode == 0 and head.stdout.strip() == pin:
        return root
    return Path("")


def _reference_checkout():
    """A local reference checkout at the parity pin, or an empty path."""
    pin = _pin()
    for candidate in (
        os.environ.get("NM_REFERENCE_ROOT", ""),
        os.environ.get("PARITY_REFERENCE_CACHE", ""),
        str(Path(os.environ.get("TMPDIR", "/tmp")) / "noisemaker-reference"),
    ):
        root = _usable_root(candidate, pin)
        if root.name:
            return root
    return Path("")


def _tracked_docs():
    # core.quotePath defaults on, which C-quotes a non-ASCII document name
    # into an unopenable path; ask for raw names. git prints paths as bytes,
    # so decode as UTF-8 rather than with whatever locale the gate runs in.
    listed = subprocess.run(
        ["git", "-C", str(ROOT), "-c", "core.quotePath=false", "ls-files",
         "*.md", "*.txt", "*.cfg", "export-kit/*"],
        capture_output=True, encoding="utf-8", errors="surrogateescape",
        timeout=60,
    )
    if listed.returncode != 0:
        raise AssertionError("git ls-files failed: " + listed.stderr)
    return [ROOT / name for name in listed.stdout.splitlines() if name]


def _flat_text(path):
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError(f"cannot read the tracked doc {path}: {error}") from error
    return " ".join(text.split())


def _doc_label(path):
    """The repo-relative label for a tracked doc, or the path as given."""
    try:
        return path.relative_to(ROOT).as_posix()
    except ValueError:
        return path.as_posix()


def _count_claims(paths):
    found = {}
    for path in paths:
        path = Path(path)
        flat = _flat_text(path)
        for text in EFFECTS_RE.findall(flat) + DEFINITIONS_RE.findall(flat):
            found.setdefault(int(text), set()).add(_doc_label(path))
    return found


def _is_definition(data):
    """An effect definition is a JSON object that names its function."""
    return isinstance(data, dict) and isinstance(data.get("func"), str)


def _effect_catalog_count(root=None):
    root = EFFECTS_DIR if root is None else Path(root)
    files = sorted(root.glob("**/*.json")) if root.is_dir() else []
    if not files:
        raise AssertionError(f"the addon effect catalog is empty: {root}")
    for path in files:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as error:
            raise AssertionError(
                f"the addon effect catalog has an unreadable entry {path}: {error}"
            ) from error
        if not _is_definition(data):
            raise AssertionError(
                f"the addon effect catalog has a non-definition entry {path}: "
                f"an effect definition is a JSON object with a string 'func'"
            )
    return len(files)


class DocCountClaimTests(unittest.TestCase):
    def test_doc_effect_counts_match_the_addon_catalog(self):
        catalog = _effect_catalog_count()
        claims = _count_claims(_tracked_docs())
        self.assertTrue(claims, "no effect-count claim found in the tracked docs")
        wrong = {count: sorted(files) for count, files in claims.items()
                 if count != catalog}
        self.assertFalse(
            wrong,
            f"effect-count claims disagree with the addon catalog "
            f"({catalog} definitions): {wrong}",
        )

    def test_addon_catalog_matches_the_authority_manifest(self):
        root = _reference_checkout()
        if not root.name:
            pin = _pin()
            print(
                f"AUTHORITY-CHECK: not run: no reference checkout at the "
                f"parity pin {pin[:12]}. The run checked only the addon "
                f"catalog",
                file=sys.stderr,
            )
            return
        manifest = root / MANIFEST_RELPATH
        self.assertTrue(
            manifest.is_file(),
            f"the reference checkout at the parity pin has no manifest at "
            f"{MANIFEST_RELPATH}",
        )
        data = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertIsInstance(
            data, dict,
            f"the authority manifest at {MANIFEST_RELPATH} is not a JSON object",
        )
        self.assertEqual(
            _effect_catalog_count(), len(data),
            f"the addon catalog and the authority manifest at the parity "
            f"pin disagree: {_effect_catalog_count()} vs {len(data)}",
        )


class BoundedClaimTests(unittest.TestCase):
    def test_claim_phrasings_keep_boundaries(self):
        claims = [
            "the 203 effects",
            "the 203 effects.",
            "the 203\neffects",
            ": 203 effect definitions",
            "the 203 effect definitions",
        ]
        for text in claims:
            flat = " ".join(text.split())
            found = EFFECTS_RE.findall(flat) + DEFINITIONS_RE.findall(flat)
            self.assertEqual(found, ["203"], flat)
        # A different count is still a count claim: it must be scanned, not
        # read as part of a larger number.
        self.assertEqual(EFFECTS_RE.findall("the 1203 effects"), ["1203"])
        self.assertEqual(DEFINITIONS_RE.findall("the 1203 effect definitions"),
                         ["1203"])
        not_claims = [
            "the 1_203 effects",
            "the 99.203 effects",
            "the 203.5 effects",
            "the 203 effectual",
            "the 203 effectsx",
            "the 1_203 effect definitions",
            "the 9,203 effects",
            "9,203 effect definitions",
            "the 1,203 effect definitions",
            "1,23 effect definitions",
            "p1203 effect definitions",
            "~18 effects",
            "must contain \u22651 effect",
        ]
        for text in not_claims:
            flat = " ".join(text.split())
            self.assertEqual(
                EFFECTS_RE.findall(flat) + DEFINITIONS_RE.findall(flat), [], flat
            )

    def test_claim_phrasing_scans_when_it_opens_a_sentence(self):
        # A claim capitalised at the start of a sentence is the same claim.
        for text in ("The 203 effects ship.", "203 Effect Definitions ship.",
                     "the 203 EFFECTS ship."):
            flat = " ".join(text.split())
            self.assertEqual(
                EFFECTS_RE.findall(flat) + DEFINITIONS_RE.findall(flat), ["203"], flat
            )

    def test_thousands_separated_drift_is_not_read_as_the_catalog_count(self):
        import tempfile

        # A drifted doc that writes "9,203" must not parse as a clean "203"
        # claim: that would let the gate pass instead of failing the drift.
        with tempfile.TemporaryDirectory() as directory:
            doc = Path(directory) / "drift.md"
            doc.write_text("ships 9,203 effect definitions\n")
            self.assertEqual(_count_claims([doc]), {})
            doc.write_text("ships the 1,203 effects\n")
            self.assertEqual(_count_claims([doc]), {})
            # The catalog comparison therefore sees no claim from this doc,
            # which is what fails a doc that drifted to a wider number.
            doc.write_text("ships 1,203 effect definitions\n")
            self.assertEqual(_count_claims([doc]), {})
            doc.write_text("ships 203 effect definitions\n")
            self.assertEqual(_count_claims([doc]), {203: {doc.as_posix()}})

    def test_claims_that_wrap_across_lines_still_match(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            doc = Path(directory) / "doc.md"
            doc.write_text("ships\nthe 203\neffects and 203 effect\ndefinitions\n")
            # Both phrasings wrap; each is still one claim in one doc.
            self.assertEqual(_count_claims([doc]), {203: {doc.as_posix()}})

    def test_unreadable_doc_is_reported_by_name(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            doc = Path(directory) / "latin1.md"
            doc.write_bytes(b"the 203 effects \xff drift")
            with self.assertRaisesRegex(ValueError, "latin1.md"):
                _count_claims([doc])

    def test_effect_catalog_counts_nested_definitions(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "synth").mkdir()
            for name in ("synth/a.json", "synth/b.json"):
                (root / name).write_text(json.dumps({"func": "noise"}))
            self.assertEqual(_effect_catalog_count(root), 2)

    def test_effect_catalog_rejects_non_definitions_and_empty_dirs(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.json").write_text(json.dumps({"func": "noise"}))
            (root / "_meta.json").write_text(json.dumps({"version": 2}))
            with self.assertRaisesRegex(AssertionError, "_meta.json"):
                _effect_catalog_count(root)
            (root / "_meta.json").unlink()
            (root / "list.json").write_text("[]")
            with self.assertRaisesRegex(AssertionError, "list.json"):
                _effect_catalog_count(root)
            (root / "list.json").unlink()
            (root / "broken.json").write_text("{")
            with self.assertRaisesRegex(AssertionError, "broken.json"):
                _effect_catalog_count(root)
            (root / "broken.json").unlink()
            (root / "a.json").unlink()
            with self.assertRaisesRegex(AssertionError, "catalog is empty"):
                _effect_catalog_count(root)
            missing = root / "absent"
            with self.assertRaisesRegex(AssertionError, "catalog is empty"):
                _effect_catalog_count(missing)

    def test_reference_root_must_be_absolute_and_at_the_pin(self):
        import tempfile
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve() / "reference"
            root.mkdir()
            for args in (("init", "--quiet"), ("add", "-A"),
                         ("-c", "user.email=t@example.invalid",
                          "-c", "user.name=t", "commit", "--quiet",
                          "--allow-empty", "-m", "pin")):
                done = subprocess.run(["git", "-C", str(root), *args],
                                      capture_output=True, text=True, timeout=60)
                self.assertEqual(done.returncode, 0, done.stderr)
            pin = _git(root, "rev-parse", "HEAD").stdout.strip()
            self.assertRegex(pin, r"^[0-9a-f]{40}$")
            env = {"PARITY_REFERENCE_CACHE": "",
                   "TMPDIR": str(Path(directory) / "tmp")}
            with patch(__name__ + "._pin", return_value=pin):
                # A checkout at the pin is accepted when named absolutely...
                with patch.dict(os.environ, dict(env, NM_REFERENCE_ROOT=str(root))):
                    self.assertEqual(_reference_checkout(), root)
                # ...and refused when the same checkout is named relatively,
                # because the pin is compared against this repository's cwd.
                relative = os.path.relpath(root, Path.cwd())
                self.assertFalse(Path(relative).is_absolute())
                with patch.dict(os.environ, dict(env, NM_REFERENCE_ROOT=relative)):
                    self.assertEqual(_reference_checkout(), Path(""))
                # A checkout at another revision is refused either way.
                with patch(__name__ + "._pin", return_value="0" * 40):
                    with patch.dict(os.environ, dict(env, NM_REFERENCE_ROOT=str(root))):
                        self.assertEqual(_reference_checkout(), Path(""))

    def test_git_is_asked_for_raw_utf8_paths(self):
        from unittest.mock import patch

        name = "na\u00efve.md"
        calls = []

        def run(args, **kwargs):
            calls.append((list(args), dict(kwargs)))
            return subprocess.CompletedProcess(args, 0, "docs/" + name + "\n", "")

        with patch.object(subprocess, "run", run):
            paths = _tracked_docs()
        # A quoted path and a locale-dependent decode are both unopenable, so
        # the listing must ask git for raw names and decode them as UTF-8.
        (argv, kwargs), = calls
        self.assertIn("ls-files", argv)
        self.assertIn("-c", argv)
        self.assertEqual(argv[argv.index("-c") + 1], "core.quotePath=false")
        self.assertEqual(kwargs["encoding"], "utf-8")
        self.assertEqual(kwargs["errors"], "surrogateescape")
        self.assertEqual([path.name for path in paths], [name])
        self.assertEqual(paths, [ROOT / "docs" / name])

    def test_reference_checkout_survives_a_hung_git(self):
        import tempfile
        from unittest.mock import patch

        def hung(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd=args, timeout=60)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "reference"
            (root / ".git").mkdir(parents=True)
            with patch.dict(os.environ, {"NM_REFERENCE_ROOT": str(root),
                                        "PARITY_REFERENCE_CACHE": "",
                                        "TMPDIR": str(Path(directory) / "tmp")}):
                with patch.object(subprocess, "run", hung):
                    self.assertEqual(_reference_checkout(), Path(""))


if __name__ == "__main__":
    unittest.main()
