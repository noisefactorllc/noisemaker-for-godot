"""The 2.x branch's workflow contract.

The test jobs run on every push to ``2.x``, and every release, notice or
dispatch job runs only for ``main``. A job runs only for ``main`` when its
condition names ``refs/heads/main`` or a ``workflow_run`` head branch of
``main``, or when every trigger of its workflow is a ``schedule`` (which runs
only from the default branch) or a ``push`` or ``workflow_run`` filtered to
``main`` alone.

A workflow that holds both kinds of job is checked job by job: its test jobs
admit ``refs/heads/2.x``, and its release jobs run only for ``main`` by their
condition. The workflows are read as text, because the engine-free suite has
no YAML parser.
"""

import re
import tempfile
import textwrap
import unittest
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"

# Workflows whose jobs are test jobs, and must run on every 2.x push.
TEST_WORKFLOWS = ["tests.yml"]
# Workflows that hold both kinds of job: (test jobs, release jobs). The test
# jobs admit refs/heads/2.x; the release, notice or dispatch jobs run only for
# main by their condition.
MIXED_WORKFLOWS = {
    "export-kit.yml": (["parity"], ["dispatch"]),
}
# Manual-only 2.x export-kit dispatch jobs: never triggered by push or schedule,
# gated on refs/heads/2.x + workflow_dispatch + parity, and pinned to series=2.0.
MANUAL_2X_DISPATCH_JOBS = {
    "export-kit.yml": ["dispatch-2x"],
}

# A ref test, and a quoted scalar that may use either quote character. YAML
# treats ``'refs/heads/main'`` and ``"refs/heads/main"`` the same, so a
# double-quoted ref is the same gate. The quote groups pair up, so a mismatched
# ``'main"`` is not a scalar.
_REF = r"github\.(?:ref|event\.workflow_run\.head_branch)"

MAIN_ONLY_CONDITIONS = (
    re.compile(_REF + r"""\s*==\s*(?P<q>['"])refs/heads/main(?P=q)"""),
    re.compile(r"github\.event\.workflow_run\.head_branch\s*==\s*(?P<q>['\"])main(?P=q)"),
)

# A branch comparison in a condition: ``github.ref == 'refs/heads/X'``, or the
# same test on a ``workflow_run`` head branch. The operator matters: ``!=``
# admits every branch but the named one.
_BRANCH_TESTS = re.compile(
    _REF + r"""\s*(?P<op>==|!=)\s*(?P<q>['"])(?P<ref>[^'"]*)(?P=q)""")

# A negated branch test admits every branch the named one is not, so it is
# neither main-only nor a bar on 2.x.
NEGATED_BRANCH_TEST = re.compile(
    r"""(?:!|\bnot)\s*\(?\s*""" + _REF + r"""\s*==\s*['"]""")

# A substring test of the ref: ``startsWith``, ``endsWith`` or ``contains``.
# These do not compare against a branch exactly, so the named text is a pattern
# rather than a ref: ``startsWith(github.ref, 'refs/heads/main')`` also holds on
# ``refs/heads/mainline``. A *negated* one that names ``2.x`` is the dangerous
# direction, because it is false on a 2.x push while naming the branch this
# contract defends.
_REF_PREDICATE = re.compile(
    r"""(?:startsWith|endsWith|contains)\s*\(\s*""" + _REF
    + r"""\s*,\s*(?P<q>['\"])(?P<ref>[^'\"]*)(?P=q)\s*\)""")


def _strip_comments(text):
    """Drop comment spans, which start at a ``#`` outside a quoted scalar.

    A ``#`` inside a quoted scalar is data, so ``'refs/heads/main'`` after a
    trailing ``#`` is prose and never a branch test. An apostrophe inside a
    comment (``don't``) cannot open a quote either, because the scan stops at
    the ``#`` that starts the comment.
    """
    out, quote, index = [], None, 0
    while index < len(text):
        char = text[index]
        if quote is None and char == "#":
            while index < len(text) and text[index] != "\n":
                index += 1
            continue
        if char == quote:
            quote = None
        elif quote is None and char in "'\"":
            quote = char
        out.append(char)
        index += 1
    return "".join(out)


def _lines(name):
    lines = []
    for raw in (WORKFLOWS / name).read_text(encoding="utf-8").splitlines():
        if "#" in raw:
            raw = _strip_comments(raw).rstrip()
        if raw.strip() and not raw.lstrip().startswith("#"):
            lines.append((len(raw) - len(raw.lstrip(" ")), raw.strip()))
    return lines


def _children(lines, start, indent):
    """Return (key, value, index) for each key one level below lines[start]."""
    found = []
    child = None
    for index in range(start + 1, len(lines)):
        depth, text = lines[index]
        if depth <= indent:
            break
        if child is None:
            child = depth
        if depth == child and not text.startswith("- "):
            key, _, value = text.partition(":")
            found.append((key.strip().strip("'\""), value.strip(), index))
    return found


def _block(lines, index):
    """The scalar at lines[index]: inline, or a folded or literal block."""
    depth, text = lines[index]
    value = text.partition(":")[2].strip()
    if value[:1] not in (">", "|"):
        return value
    parts = []
    for later in range(index + 1, len(lines)):
        if lines[later][0] <= depth:
            break
        parts.append(lines[later][1])
    return " ".join(parts)


def _top(lines, key):
    for index, (depth, text) in enumerate(lines):
        if depth == 0 and text.partition(":")[0].strip().strip("'\"") == key:
            return index
    raise AssertionError(f"no top-level {key!r}")


def triggers(name):
    """Map each trigger to its branch filter (None when it has none)."""
    lines = _lines(name)
    start = _top(lines, "on")
    _, header = lines[start]
    result = {}
    inline = header.partition(":")[2].strip()
    if inline[:1] in (">", "|"):
        # A block scalar keeps its events in folded or literal text, which this
        # reader does not parse; report no triggers rather than read the banner
        # words as event keys.
        return {}
    if inline.startswith("["):
        # A flow sequence: ``on: [push, workflow_dispatch]``. None of these
        # events carries a branch filter in this form.
        flow = inline.strip("[]")
        for event in re.split(r",\s*", flow):
            event = event.strip().strip("'\"")
            if event:
                result[event] = None
        return result
    for event, value, index in _children(lines, start, 0):
        branches = None
        for key, inline, child in _children(lines, index, lines[index][0]):
            if key != "branches":
                continue
            if inline.startswith("["):
                branches = [b.strip().strip("'\"") for b in inline.strip("[]").split(",") if b.strip()]
            else:
                branches = []
                for later in range(child + 1, len(lines)):
                    depth, text = lines[later]
                    if depth <= lines[child][0] and not text.startswith("- "):
                        break
                    if text.startswith("- "):
                        branches.append(text[2:].strip().strip("'\""))
        result[event] = branches
    return result


def jobs(name):
    """Map each job to its condition ('' when it has none)."""
    lines = _lines(name)
    start = _top(lines, "jobs")
    result = {}
    for job, _, index in _children(lines, start, 0):
        condition = ""
        for key, _, child in _children(lines, index, lines[index][0]):
            if key == "if":
                condition = _block(lines, child)
        result[job] = condition
    return result


def _negated_main_group(condition):
    """Whether a main ref test sits inside a negated parenthesised group.

    ``!(github.event_name == 'push' && github.ref == 'refs/heads/main')`` holds
    on a 2.x push, because the event half is true and the ref half is not. The
    ``!`` does not touch the ref test, so the group, not the ref, decides the
    gate: the order of the two conjuncts must not change the verdict, and a
    pair of them is unproven rather than main-only. A group wrapping the whole
    condition is walked into, so an outer ``(!cancelled() && !(...))`` is seen.
    """
    def walk(text):
        for start, _, inner in _groups(text):
            if _negations(text[:start]) % 2 == 1 and any(
                    pattern.search(inner) for pattern in MAIN_ONLY_CONDITIONS):
                return True
            if walk(inner):
                return True
        return False

    return walk(condition)


def condition_runs_only_for_main(condition):
    # Comment prose is not part of the condition, so a note that names main
    # cannot make a 2.x job read as main-only.
    condition = _strip_comments(condition)
    if _has_alternative(condition) or NEGATED_BRANCH_TEST.search(condition):
        return False
    if _negated_main_group(condition):
        return False
    # An exact main test holds only on main, whatever else the condition says
    # about main in prose. Note that `startsWith(github.ref, 'refs/heads/main')`
    # is not one: it also holds on `refs/heads/mainline`, and
    # MAIN_ONLY_CONDITIONS does not match it, so it never reads as a gate on
    # main alone.
    return any(pattern.search(condition) for pattern in MAIN_ONLY_CONDITIONS)


def runs_only_for_main(name, condition):
    # A condition with an alternative can hold outside main, so only the
    # triggers can make such a job main-only.
    if condition_runs_only_for_main(condition):
        return True
    found = triggers(name)
    if not found:
        # No readable trigger proves a limit to main, so claim nothing.
        return False
    for event, branches in found.items():
        if event == "schedule":
            continue
        if event in ("push", "workflow_run") and branches == ["main"]:
            continue
        return False
    return True


# The two kinds of test that decide whether a job can run on a 2.x push: the
# branch the ref names, and the event that started the run.
_EVENT_TESTS = re.compile(r"""github\.event_name\s*(?P<op>==|!=)\s*(?P<q>['"])(?P<ref>[^'"]*)(?P=q)""")
_PUSH_REF, _PUSH_EVENT = "refs/heads/2.x", "push"


def _tests(text):
    """Every branch and event comparison in ``text``, in text order."""
    return sorted([*_BRANCH_TESTS.finditer(text), *_EVENT_TESTS.finditer(text)],
                  key=lambda match: match.start())

# The run of negations at the end of a prefix: `!`, `not`, and any opening
# parenthesis that groups the test. `!cancelled()` ends before the `&&`.
_NEGATION_RUN = re.compile(r"(?:\s*(?:!|\bnot)\s*\(?\s*)+$")


def _negations(prefix):
    """Count the negations applied directly to the test after ``prefix``.

    Only the run of ``!`` and ``not`` at the very end of the prefix wraps the
    test, and two of them cancel. A ``!`` or ``not`` that ends an earlier
    conjunct (``!cancelled() &&``, ``!success() &&``) does not apply to this
    test, so treating it as an inversion would read a canonical main-only gate
    as a test that fails on main, and a real 2.x gate as one that never runs.
    The run may cross an opening parenthesis, which groups the test.
    """
    match = _NEGATION_RUN.search(prefix)
    return 0 if match is None else len(re.findall(r"!|\bnot\b", match.group(0)))


def _inverted(prefix, operator):
    """Whether a test is inverted: a ``!=`` operator, or odd negations."""
    return (operator == "!=") != (_negations(prefix) % 2 == 1)


def _has_alternative(text):
    """Whether ``text`` joins alternatives with a ``||`` that is an operator.

    A ``||`` inside a quoted scalar is data (``'a||b'`` in a commit message or
    a branch name), not an operator, so it never joins alternatives. One
    inside a parenthesised group joins alternatives of that group, which is an
    alternative set too, so it counts at any depth.
    """
    quote = None
    for index, char in enumerate(text[:-1]):
        if quote is not None:
            if char == quote:
                quote = None
            continue
        if char in "'\"":
            quote = char
        elif char == "|" and text[index + 1] == "|":
            return True
    return False


def _split_alternatives(text):
    """Split a condition at the ``||`` operators that join its alternatives.

    Only an operator outside a quoted scalar and outside a parenthesised group
    joins alternatives: a ``||`` inside a literal is data, and one inside a
    group belongs to that group.
    """
    parts, depth, quote, start, index = [], 0, None, 0, 0
    while index < len(text):
        char = text[index]
        if quote is not None:
            if char == quote:
                quote = None
        elif char in "'\"":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif char == "|" and depth == 0 and text[index + 1:index + 2] == "|":
            parts.append(text[start:index])
            index += 2
            start = index
            continue
        index += 1
    parts.append(text[start:])
    return parts


def _groups(text):
    """Yield (start, end, inner) for each outermost parenthesised group."""
    depth, quote, start = 0, None, None
    for index, char in enumerate(text):
        if quote is not None:
            if char == quote:
                quote = None
            continue
        if char in "'\"":
            quote = char
        elif char == "(":
            if depth == 0:
                start = index
            depth += 1
        elif char == ")" and depth:
            depth -= 1
            if depth == 0:
                yield start, index + 1, text[start + 1:index]


def _blank_spans(text, spans):
    """Replace each (start, end) span with spaces, keeping every index."""
    chars = list(text)
    for start, end in spans:
        chars[start:end] = " " * (end - start)
    return "".join(chars)


def _quoted_spans(text):
    """(start, end) of each quoted scalar, so literal data is told from code."""
    spans, quote, start = [], None, None
    for index, char in enumerate(text):
        if quote is None:
            if char in "'\"":
                quote, start = char, index
        elif char == quote:
            spans.append((start, index + 1))
            quote = None
    return spans


def _alternative_admits_2x(alternative):
    """Whether one alternative of a condition can hold on a 2.x push.

    A 2.x push names ``refs/heads/2.x`` and is a ``push`` event, so every
    branch and event test in the alternative is evaluated against that. An
    alternative that tests neither admits 2.x on its own: the gate this
    contract defends is a named ``main`` test, not the absence of a 2.x one.
    But an event test that excludes a push does exclude a 2.x push, so
    ``main || workflow_dispatch`` does not admit 2.x and is not a 2.x gate.

    A parenthesised group that holds alternatives of its own is an alternative
    set: the group must admit 2.x, and so must the tests beside it. A group
    this reader cannot prove, such as a negated one, admits nothing.
    """
    spans = []
    for start, end, inner in _groups(alternative):
        if spans and start < spans[-1][1]:
            continue  # inside a group already taken
        negated = _negations(alternative[:start]) % 2 == 1
        if _has_alternative(inner):
            # A parenthesised group that holds alternatives is an alternative
            # set: the group must admit 2.x. A negated one is unproven.
            if negated:
                return False
            if not any(_alternative_admits_2x(part) for part in _split_alternatives(inner)):
                return False
            spans.append((start, end))
            continue
        if negated and len(_tests(inner)) > 1:
            # `!(a && b)` is not a pair of inverted tests: it holds when
            # either half fails, so its truth does not follow from the tests
            # alone, and the order of the halves must not decide the verdict.
            return False
    # A substring test whose pattern names 2.x is not the exact 2.x comparison
    # the tests above evaluate, and a negated one is false on a 2.x push:
    # `!contains(github.ref, '2.x')` holds on a 1.x push and fails on the one
    # this contract defends. Such an alternative is unproven, so it admits
    # nothing, in either polarity. A `!` inside a quoted scalar is data, not an
    # operator, so the test is only read where it is code.
    quoted = _quoted_spans(alternative)
    for match in _REF_PREDICATE.finditer(alternative):
        if any(start <= match.start() < end for start, end in quoted):
            continue
        if "2.x" in match.group("ref") and _inverted(alternative[:match.start()], "=="):
            return False
    alternative = _blank_spans(alternative, spans) if spans else alternative
    for regex, expected in ((_BRANCH_TESTS, _PUSH_REF), (_EVENT_TESTS, _PUSH_EVENT)):
        for match in regex.finditer(alternative):
            operator, name = match.group("op"), match.group("ref")
            actual = expected
            if expected == _PUSH_REF and not name.startswith("refs/"):
                # A bare branch name, as on a ``workflow_run`` head branch.
                actual = "2.x"
            holds = actual == name
            if _inverted(alternative[:match.start()], operator):
                holds = not holds
            if not holds:
                return False
    # A mention of main that no branch comparison accounts for is not a gate
    # this reader can evaluate: `startsWith(github.ref, 'refs/heads/main')`
    # also holds on `refs/heads/mainline`, and a head-commit message may quote
    # the ref. Such an alternative is unproven, never a demonstrated 2.x gate.
    exact = [match.span() for match in _BRANCH_TESTS.finditer(alternative)
             if match.group("ref") in ("refs/heads/main", "refs/heads/2.x")]
    if "refs/heads/main" not in _blank_spans(alternative, exact):
        return True
    # Unless a branch comparison to 2.x holds beside it, which states the gate.
    return any(match.group("ref") == "refs/heads/2.x"
               for match in _BRANCH_TESTS.finditer(alternative))


def admits_2x(condition):
    """Whether a job can run on a 2.x push: one alternative must admit it."""
    # Comment prose names refs too, so it is not part of the condition.
    condition = _strip_comments(condition)
    if not condition.strip():
        return True
    return any(_alternative_admits_2x(part) for part in _split_alternatives(condition))


class ContractReaderEdgeCaseTests(unittest.TestCase):
    """The reader's own contract, on throwaway workflow text."""

    def setUp(self):
        self._real = WORKFLOWS
        self._root = Path(tempfile.mkdtemp())
        globals()["WORKFLOWS"] = self._root
        self.addCleanup(self._restore)

    def _restore(self):
        globals()["WORKFLOWS"] = self._real

    def workflow(self, name, text):
        path = self._root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
        return name

    def test_a_comment_naming_another_ref_is_not_a_branch_test(self):
        # A trailing comment may quote any ref. It is prose, so it must not
        # turn a 2.x job into a main-only gate, nor a 2.x gate into a main
        # one: both verdicts on one scalar would be self-contradictory.
        name = self.workflow("hash.yml", """
            on:
              push:
              workflow_dispatch:

            jobs:
              shipped:
                if: github.ref == 'refs/heads/2.x' # was 'refs/heads/main'
                runs-on: ubuntu-latest
              happy:
                if: github.ref == 'refs/heads/2.x' # don't drop main
                runs-on: ubuntu-latest
              gated:
                if: github.ref == 'refs/heads/main'   # refs/heads/2.x is next
                runs-on: ubuntu-latest
            """)
        found = jobs(name)
        self.assertEqual(found["shipped"], "github.ref == 'refs/heads/2.x'")
        self.assertEqual(found["happy"], "github.ref == 'refs/heads/2.x'")
        self.assertEqual(found["gated"], "github.ref == 'refs/heads/main'")
        self.assertTrue(admits_2x(found["shipped"]), found["shipped"])
        self.assertFalse(condition_runs_only_for_main(found["shipped"]), found["shipped"])
        self.assertTrue(admits_2x(found["happy"]), found["happy"])
        self.assertTrue(condition_runs_only_for_main(found["gated"]), found["gated"])
        self.assertFalse(admits_2x(found["gated"]), found["gated"])

    def test_a_hash_inside_a_quoted_scalar_is_kept(self):
        # Only an unquoted `#` starts a comment; a quoted one is data.
        condition = ("github.ref == 'refs/heads/2.x' && "
                     "contains(github.event.head_commit.message, '#42')")
        self.assertTrue(admits_2x(condition), condition)
        self.assertFalse(condition_runs_only_for_main(condition), condition)

    def test_a_hash_comment_of_its_own_is_dropped(self):
        name = self.workflow("comment.yml", """
            # a leading comment
            on:
              push:
                branches: [main, 2.x]

            jobs:
              t:
                # a comment between keys
                runs-on: ubuntu-latest
            """)
        self.assertEqual(triggers(name), {"push": ["main", "2.x"]})
        self.assertEqual(jobs(name), {"t": ""})

    def test_a_negated_main_test_is_not_main_only(self):
        # `!= main` holds on 2.x; treating it as main-only would let a real
        # gate slip through.
        name = self.workflow("negated.yml", """
            on:
              push:
                branches: [main]

            jobs:
              t:
                if: github.ref != 'refs/heads/main'
                runs-on: ubuntu-latest
            """)
        condition = jobs(name)["t"]
        self.assertFalse(condition_runs_only_for_main(condition), condition)
        self.assertTrue(admits_2x(condition), condition)

    def test_a_bang_negated_main_test_is_not_main_only(self):
        condition = "! github.ref == 'refs/heads/main'"
        self.assertFalse(condition_runs_only_for_main(condition), condition)
        self.assertTrue(admits_2x(condition), condition)

    def test_a_prefixed_branch_name_is_not_main(self):
        # `refs/heads/mainline` and `refs/heads/main-2.x` are other branches.
        for ref in ("refs/heads/mainline", "refs/heads/main-2.x"):
            with self.subTest(ref=ref):
                condition = f"github.ref == '{ref}'"
                self.assertFalse(condition_runs_only_for_main(condition), condition)
                self.assertFalse(admits_2x(condition), condition)

    def test_a_flow_sequence_of_triggers_is_read(self):
        name = self.workflow("flow.yml", """
            on: [push, workflow_dispatch]

            jobs:
              t:
                runs-on: ubuntu-latest
            """)
        self.assertEqual(triggers(name), {"push": None, "workflow_dispatch": None})
        # A push trigger with no filter runs on every branch, so the reader
        # must not claim the job is limited to main by its triggers.
        self.assertFalse(runs_only_for_main(name, ""))

    def test_a_long_branch_list_is_read(self):
        name = self.workflow("list.yml", """
            on:
              push:
                branches:
                  - main
                  - 2.x
              workflow_run:
                workflows: ['Tests']
                branches: [main]

            jobs:
              t:
                runs-on: ubuntu-latest
            """)
        self.assertEqual(triggers(name), {"push": ["main", "2.x"], "workflow_run": ["main"]})

    def test_unreadable_triggers_never_prove_main_only(self):
        # An `on:` with nothing under it, or an empty flow list, reads as no
        # triggers; "every trigger allows main" must not be vacuously true.
        for text in ("on:\n\njobs:\n  t:\n    runs-on: x\n",
                     "on: []\n\njobs:\n  t:\n    runs-on: x\n"):
            name = self.workflow("empty.yml", text)
            with self.subTest(text=text):
                self.assertEqual(triggers(name), {})
                self.assertFalse(runs_only_for_main(name, ""))

    def test_an_on_block_scalar_has_no_readable_triggers(self):
        # `on: >` keeps its events in folded text, which this reader does not
        # parse; "every trigger allows main" must not be vacuously true.
        name = self.workflow("folded-on.yml", """
            on: >
              push

            jobs:
              t:
                runs-on: ubuntu-latest
            """)
        self.assertEqual(triggers(name), {})
        self.assertFalse(runs_only_for_main(name, ""))

    def test_a_not_or_bang_negated_group_admits_2x(self):
        # `not (...)` and `!(...)` are the same inversion as `!=`, so a
        # `not main` job runs on 2.x and is not a release gate.
        for condition in ("not (github.ref == 'refs/heads/main')",
                          "!(github.ref == 'refs/heads/main')"):
            with self.subTest(condition=condition):
                self.assertFalse(condition_runs_only_for_main(condition), condition)
                self.assertTrue(admits_2x(condition), condition)
        # A doubled negation is not an inversion of the whole test.
        self.assertFalse(admits_2x("! ! (github.ref == 'refs/heads/main')"))

    def test_a_negation_of_an_earlier_conjunct_is_not_an_inversion(self):
        # The canonical Actions guard `!cancelled()` ends a conjunct of its
        # own. It negates the run status, not the ref test after `&&`, so
        # neither verdict may flip: a main gate stays main-only, and a 2.x
        # gate stays a 2.x gate.
        for guard in ("!cancelled()", "!failure()", "!contains(github.event.head_commit.message, 'skip')"):
            main_only = f"{guard} && github.ref == 'refs/heads/main'"
            on_2x = f"{guard} && github.ref == 'refs/heads/2.x'"
            with self.subTest(guard=guard):
                self.assertTrue(condition_runs_only_for_main(main_only), main_only)
                self.assertFalse(admits_2x(main_only), main_only)
                self.assertFalse(condition_runs_only_for_main(on_2x), on_2x)
                self.assertTrue(admits_2x(on_2x), on_2x)
        # The same guard must not hide a real 2.x bar: `!= 2.x` excludes 2.x.
        self.assertFalse(admits_2x("!cancelled() && github.ref != 'refs/heads/2.x'"))
        # Nor may it rescue a conjunct that excludes a push event.
        self.assertFalse(admits_2x("!cancelled() && github.event_name == 'workflow_dispatch'"))

    def test_a_negation_directly_before_the_test_is_still_an_inversion(self):
        # The boundary the `!cancelled()` fix must not cross: a negation with
        # only whitespace and a grouping parenthesis between it and the test
        # does apply to that test, and two of them cancel.
        for condition in ("! github.ref == 'refs/heads/main'",
                          "!(github.ref == 'refs/heads/main')",
                          "not (github.ref == 'refs/heads/main')",
                          "!cancelled() && ! github.ref == 'refs/heads/main'"):
            with self.subTest(condition=condition):
                self.assertFalse(condition_runs_only_for_main(condition), condition)
                self.assertTrue(admits_2x(condition), condition)
        for condition in ("! ! (github.ref == 'refs/heads/main')",
                          "!cancelled() && ! ! (github.ref == 'refs/heads/main')",
                          "not not (github.ref == 'refs/heads/main')"):
            with self.subTest(condition=condition):
                self.assertFalse(admits_2x(condition), condition)

    def test_a_double_quoted_ref_is_the_same_branch_test(self):
        # YAML reads `"refs/heads/main"` and `'refs/heads/main'` alike, so a
        # double-quoted ref is the same gate in both directions.
        for ref in ("refs/heads/main", "main"):
            key = "github.ref" if ref.startswith("refs/") else "github.event.workflow_run.head_branch"
            with self.subTest(ref=ref):
                gated = f'{key} == "{ref}"'
                self.assertTrue(condition_runs_only_for_main(gated), gated)
                self.assertFalse(admits_2x(gated), gated)
                other = f'{key} != "{ref}"'
                self.assertFalse(condition_runs_only_for_main(other), other)
                self.assertTrue(admits_2x(other), other)
        self.assertTrue(admits_2x('github.ref == "refs/heads/2.x"'))
        self.assertFalse(admits_2x('github.ref == "refs/heads/1.x"'))
        self.assertFalse(condition_runs_only_for_main("not (github.ref == \"refs/heads/main\")"))

    def test_a_mismatched_quote_is_not_a_branch_test(self):
        # YAML has no scalar that opens with one quote character and closes
        # with the other, so `'main"` is not a ref test: it cannot make a job
        # main-only, and for the same reason it cannot demonstrate a 2.x gate
        # either. Unproven is not admitted: a job whose gate this reader
        # cannot read must fail the 2.x test rather than pass it.
        for condition in ("github.ref == 'refs/heads/main\"",
                          "github.ref == \"refs/heads/main'"):
            with self.subTest(condition=condition):
                self.assertFalse(condition_runs_only_for_main(condition), condition)
                self.assertFalse(admits_2x(condition), condition)
        # A readable ref test beside it still decides the conjunct.
        self.assertFalse(admits_2x("github.ref == \"refs/heads/main' && github.ref == 'refs/heads/main'"))

    def test_a_condition_naming_only_main_and_another_event_stays_main_only(self):
        # An event test beside a main ref does not widen the gate to 2.x.
        for event in ("github.event_name == 'schedule'",
                      "github.event_name == 'workflow_dispatch'",
                      "github.event_name == 'pull_request'"):
            condition = f"github.ref == 'refs/heads/main' || {event}"
            with self.subTest(condition=condition):
                self.assertFalse(condition_runs_only_for_main(condition), condition)
                self.assertFalse(admits_2x(condition), condition)

    def test_one_alternative_of_a_condition_can_admit_2x(self):
        condition = "github.ref == 'refs/heads/main' || github.ref == 'refs/heads/2.x'"
        self.assertFalse(condition_runs_only_for_main(condition), condition)
        self.assertTrue(admits_2x(condition), condition)
        # Every alternative excludes 2.x.
        self.assertFalse(admits_2x("github.ref == 'refs/heads/main' || github.ref == 'refs/heads/1.x'"))

    def test_a_double_pipe_inside_a_quoted_scalar_is_not_an_alternative(self):
        # `'a||b'` is a commit-message or branch-name literal, not a join, so
        # the ref test beside it still decides the gate in both directions.
        for literal in ("a||b", "refs/heads/2.x||junk"):
            data = f"contains(github.event.head_commit.message, '{literal}')"
            main_only = f"github.ref == 'refs/heads/main' && {data}"
            on_2x = f"github.ref == 'refs/heads/2.x' && {data}"
            with self.subTest(literal=literal):
                self.assertTrue(condition_runs_only_for_main(main_only), main_only)
                self.assertFalse(admits_2x(main_only), main_only)
                self.assertFalse(condition_runs_only_for_main(on_2x), on_2x)
                self.assertTrue(admits_2x(on_2x), on_2x)
        # A `||` in a quoted ref is data too: this is one branch test on a
        # branch named `a||b`, which is neither main nor 2.x.
        self.assertFalse(admits_2x("github.ref == 'refs/heads/a||b'"))
        self.assertFalse(condition_runs_only_for_main("github.ref == 'refs/heads/a||b'"))

    def test_a_grouped_alternative_is_an_alternative_set(self):
        # `(2.x || 1.x)` outside a push dispatch runs on neither a 2.x push
        # nor a 1.x one, so the whole condition admits no 2.x push even though
        # one member names refs/heads/2.x.
        excluded = "(github.ref == 'refs/heads/2.x' || github.ref == 'refs/heads/1.x')"
        condition = f"{excluded} && github.event_name == 'workflow_dispatch'"
        self.assertFalse(admits_2x(condition), condition)
        # A push is the same: the group admits it, but the outer conjunct
        # names a branch that is not 2.x.
        condition = f"{excluded} && github.ref == 'refs/heads/1.x'"
        self.assertFalse(admits_2x(condition), condition)
        # A group with no alternative is an ordinary conjunct.
        self.assertTrue(admits_2x("(github.ref == 'refs/heads/2.x') && github.event_name == 'push'"))
        # Nested groups are read as their own alternative set.
        self.assertFalse(admits_2x("((github.ref == 'refs/heads/2.x' || github.ref == 'refs/heads/1.x'))"
                                   " && github.event_name == 'workflow_dispatch'"))

    def test_a_grouped_alternative_admits_2x_only_when_one_member_does(self):
        condition = "(github.ref == 'refs/heads/main' || github.ref == 'refs/heads/2.x')"
        self.assertTrue(admits_2x(condition), condition)
        # The group joins alternatives, so the condition is not a main-only
        # gate even though its whole text names refs/heads/main.
        self.assertFalse(condition_runs_only_for_main(condition), condition)
        for text in ("(github.ref == 'refs/heads/main' || github.ref == 'refs/heads/1.x')",
                     "(github.ref == 'refs/heads/1.x' || github.ref == 'refs/heads/main')"):
            with self.subTest(condition=text):
                self.assertFalse(admits_2x(text), text)
                self.assertFalse(condition_runs_only_for_main(text), text)

    def test_a_negated_group_of_alternatives_is_unproven(self):
        # `!(a || b)` holds on refs that are neither a nor b. Proving which
        # ones is beyond this reader, so the group admits nothing: an
        # unprovable conjunct must never widen the contract, and the `!` also
        # keeps the condition out of main-only.
        for condition in ("!(github.ref == 'refs/heads/main' || github.ref == 'refs/heads/1.x')",
                          "!(github.ref == 'refs/heads/main' || github.ref == 'refs/heads/2.x')"):
            with self.subTest(condition=condition):
                self.assertFalse(admits_2x(condition), condition)
                self.assertFalse(condition_runs_only_for_main(condition), condition)

    def test_a_negated_group_of_a_main_test_and_another_conjunct_is_unproven(self):
        # `!(event == 'push' && ref == main)` holds on a 2.x push: the event
        # half is true, the ref half is not, so the negation is satisfied. The
        # `!` does not reach the ref test, so the group must not read as a
        # main-only gate, and swapping the two halves must not change that.
        for condition in ("!(github.event_name == 'push' && github.ref == 'refs/heads/main')",
                          "!(github.ref == 'refs/heads/main' && github.event_name == 'push')",
                          "!(always() && github.ref == 'refs/heads/main')",
                          "(!cancelled() && !(github.event_name == 'push' && github.ref == 'refs/heads/main'))"):
            with self.subTest(condition=condition):
                self.assertFalse(condition_runs_only_for_main(condition), condition)
                self.assertFalse(admits_2x(condition), condition)
        # The same negation with only the ref test inside is a real inversion,
        # which admits 2.x, so the group rule must not swallow that case.
        self.assertTrue(admits_2x("!(github.ref == 'refs/heads/main')"))

    def test_a_negated_substring_test_of_2x_is_not_admitted(self):
        # A substring test is a pattern, not an exact branch comparison, so it
        # never proves a 2.x gate. A negated one is worse than useless: it is
        # false on the very push this contract defends, so admitting it would
        # let a 2.x job that skips 2.x pass the suite.
        for condition in ("!contains(github.ref, '2.x')",
                          "not contains(github.ref, '2.x')",
                          "!startsWith(github.ref, 'refs/heads/2.x')",
                          "!endsWith(github.ref, 'refs/heads/2.x')",
                          "!(contains(github.ref, '2.x'))",
                          "!contains(github.ref, '2.x') && github.event_name == 'push'",
                          "!startsWith(github.event.workflow_run.head_branch, '2.x')"):
            with self.subTest(condition=condition):
                self.assertFalse(admits_2x(condition), condition)
                self.assertFalse(condition_runs_only_for_main(condition), condition)
        # Two negations cancel, so the pair states the 2.x gate again.
        self.assertTrue(admits_2x("!!contains(github.ref, '2.x')"))
        self.assertTrue(admits_2x("contains(github.ref, '2.x')"))
        # A negated substring test of some other branch is no bar on 2.x.
        for condition in ("!contains(github.ref, 'hotfix')",
                          "!contains(github.ref, 'refs/heads/1.x')"):
            with self.subTest(condition=condition):
                self.assertTrue(admits_2x(condition), condition)
        # A negated test executed on a commit message is not a ref gate at all.
        self.assertTrue(admits_2x("github.ref == 'refs/heads/2.x' && "
                                  "contains(github.event.head_commit.message,"
                                  " 'x !contains(github.ref, 2.x)')"))
        # The `!` inside a literal is data, so the literal's mention of 2.x
        # cannot make the alternative unproven.
        self.assertTrue(admits_2x(
            "contains(github.event.head_commit.message, '!contains(github.ref, 2.x)')"))

    def test_a_prefix_test_of_main_is_not_a_main_only_gate(self):
        # `startsWith(github.ref, 'refs/heads/main')` also holds on
        # `refs/heads/mainline`, weird but real; `contains` likewise matches
        # `refs/heads/not-main`. Neither names main alone, and neither states a
        # 2.x gate, so the reader claims neither verdict for them.
        for condition in ("startsWith(github.ref, 'refs/heads/main')",
                          "contains(github.ref, 'refs/heads/main')",
                          "contains(github.event.head_commit.message, 'refs/heads/main')"):
            with self.subTest(condition=condition):
                self.assertFalse(condition_runs_only_for_main(condition), condition)
                self.assertFalse(admits_2x(condition), condition)
        # The 2.x spelling of the same call is still read as a 2.x gate.
        self.assertTrue(admits_2x("startsWith(github.ref, 'refs/heads/2.x')"))
        # A prefix test beside an exact 2.x comparison states the gate.
        self.assertTrue(admits_2x("startsWith(github.ref, 'refs/heads/main')"
                                  " && github.ref == 'refs/heads/2.x'"))

    def test_an_unbalanced_condition_never_raises(self):
        # A truncated condition is unproven, but reading it must not raise and
        # must not claim a 2.x push the tests do not show.
        for condition in ("github.ref == 'refs/heads/2.x' && (contains(github.event.head_commit.message, 'a')",
                          "github.ref == 'refs/heads/2.x') && (github.ref == 'refs/heads/1.x'",
                          "github.ref == 'refs/heads/2.x' || ",
                          "|| github.ref == 'refs/heads/2.x'"):
            with self.subTest(condition=condition):
                admits_2x(condition)
                condition_runs_only_for_main(condition)

    def test_a_folded_condition_keeps_its_words(self):
        name = self.workflow("folded.yml", """
            on:
              schedule:
                - cron: "17 8 * * 1"

            jobs:
              rel:
                if: >-
                  github.ref == 'refs/heads/main' &&
                  github.event_name != 'workflow_dispatch'
                runs-on: ubuntu-latest
            """)
        condition = jobs(name)["rel"]
        self.assertIn("github.ref == 'refs/heads/main'", condition)
        self.assertTrue(condition_runs_only_for_main(condition), condition)

    def test_a_scheduled_workflow_with_no_branch_test_is_main_only_by_default(self):
        name = self.workflow("sched.yml", """
            on:
              schedule:
                - cron: "17 8 * * 1"

            jobs:
              t:
                runs-on: ubuntu-latest
            """)
        self.assertTrue(runs_only_for_main(name, ""))


class WorkflowContractTests(unittest.TestCase):

    def test_the_test_jobs_run_on_every_2x_push(self):
        for name in TEST_WORKFLOWS:
            with self.subTest(workflow=name):
                found = triggers(name)
                # A push trigger with no branch filter runs on every branch.
                self.assertTrue("push" in found and (found["push"] is None or "2.x" in found["push"]),
                                f"{name} does not run on a 2.x push")
                for job, condition in jobs(name).items():
                    self.assertTrue(admits_2x(condition), f"{name} job {job} runs only for main: {condition}")

    def test_every_job_of_a_mixed_workflow_is_a_test_job_or_a_release_job(self):
        for name, (test_jobs, release_jobs) in MIXED_WORKFLOWS.items():
            manual_2x = MANUAL_2X_DISPATCH_JOBS.get(name, [])
            with self.subTest(workflow=name):
                self.assertEqual(sorted(jobs(name)), sorted(test_jobs + release_jobs + manual_2x),
                                 f"{name} has a job that is neither a listed test job nor a listed release job")

    def test_the_test_jobs_of_a_mixed_workflow_admit_2x(self):
        for name, (test_jobs, _) in MIXED_WORKFLOWS.items():
            found = jobs(name)
            for job in test_jobs:
                with self.subTest(workflow=name, job=job):
                    self.assertIn(job, found, f"{name} has no job {job}")
                    self.assertTrue(admits_2x(found[job]), f"{name} job {job} runs only for main: {found[job]}")

    def test_every_release_notice_or_dispatch_job_runs_only_for_main(self):
        for name, (_, release_jobs) in MIXED_WORKFLOWS.items():
            found = jobs(name)
            for job in release_jobs:
                with self.subTest(workflow=name, job=job):
                    self.assertIn(job, found, f"{name} has no job {job}")
                    self.assertTrue(condition_runs_only_for_main(found[job]),
                                    f"{name} job {job} can run outside main: {found[job]}")
                    self.assertTrue(runs_only_for_main(name, found[job]), f"{name} job {job} can run outside main")

    def test_manual_2x_dispatch_jobs_run_only_on_2x_workflow_dispatch(self):
        for name, job_names in MANUAL_2X_DISPATCH_JOBS.items():
            found = jobs(name)
            text = (WORKFLOWS / name).read_text(encoding="utf-8")
            for job in job_names:
                with self.subTest(workflow=name, job=job):
                    self.assertIn(job, found, f"{name} has no job {job}")
                    cond = found[job]
                    self.assertNotIn("||", cond, f"{name} job {job} condition has alternative: {cond}")
                    self.assertRegex(cond, r"github\.event_name\s*==\s*'workflow_dispatch'")
                    self.assertRegex(cond, r"github\.ref\s*==\s*'refs/heads/2\.x'")
                    self.assertIn("-f series=2.0", text)

    def test_the_contract_reader_finds_every_workflow_trigger_and_job(self):
        for name in TEST_WORKFLOWS + list(MIXED_WORKFLOWS):
            with self.subTest(workflow=name):
                self.assertTrue(triggers(name), f"no triggers read from {name}")
                self.assertTrue(jobs(name), f"no jobs read from {name}")
        self.assertIn("parity", jobs("export-kit.yml"))
        self.assertIn("dispatch", jobs("export-kit.yml"))
        self.assertIn("dispatch-2x", jobs("export-kit.yml"))
        self.assertIn("push", triggers("tests.yml"))
        self.assertIn("schedule", triggers("export-kit.yml"))


if __name__ == "__main__":
    unittest.main()
