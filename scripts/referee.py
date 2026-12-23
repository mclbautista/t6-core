#!/usr/bin/env python3
"""Fail a pull request that weakens its own tests or CI.

Run from a checkout of any git repository:

    python3 scripts/referee.py --base <sha> --head <sha> --labels '["bug"]'

The script reads the diff only. It never imports, builds or runs the code
under review. Rules:

1. test-removed: a test file is deleted or moved to a non-test path.
2. skip-marker: an added line skips a test (in test files, workflows and test config) or lets a check fail open
   (skip, xfail, ``continue-on-error``, ``|| true``, ``--ignore``, ``--deselect``).
3. assertion-loss: test files lose more assertion lines than they gain.
4. ci-change: the diff touches a CI workflow or test or coverage configuration.
   In pyproject.toml any change inside a [tool.pytest*] or [tool.coverage*] table
   counts, whatever the key (packaging keys there are a known false positive).

Each hit prints as ``file:line - rule: detail``. The exit code is 1 when there
are hits. The ``referee-ok`` label keeps the hits in the output but exits 0.

The script uses only the standard library so any repository can run it.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
import json
from pathlib import PurePosixPath
import re
import subprocess
import sys

OVERRIDE_LABEL = "referee-ok"

TEST_DIRECTORIES = {"test", "tests", "__tests__", "spec", "specs"}
TEST_NAME = re.compile(
    r"(^test_.*\.py$|_test\.(py|go)$|\.(test|spec)\.[A-Za-z0-9]+$|(Tests?|Spec)\.(swift|java|kt|cs|scala)$)"
)

SKIP_MARKERS = [
    (re.compile(r"pytest\.mark\.(skip|skipif|xfail)\b|pytest\.(skip|xfail)\("), "skip or xfail marker"),
    (re.compile(r"\bfrom\s+pytest\s+import\b.*\b(skip|xfail|importorskip)\b"), "skip or xfail marker"),
    (re.compile(r"\bmark\.(skip|skipif|xfail)\b"), "skip or xfail marker"),
    (re.compile(r"(?<![\w.])(skip|xfail|importorskip)\(|\.(skipTest|importorskip)\("), "skip or xfail call"),
    (re.compile(r"\bXCTSkip\w*"), "skip marker"),
    (re.compile(r"\bXCTExpectFailure\w*"), "xfail marker"),
    (re.compile(r"@(Disabled|Ignore)\b"), "skip marker"),
    (re.compile(r"(^|[(,])\s*\.disabled\b"), "skip marker"),
    # Swift Testing: a conditional trait (``if:``, a comment or a closure, not an enum value).
    (re.compile(r'(^|[(,])\s*\.enabled\s*(\(\s*(if\s*:|"|$)|\{)'), "skip marker"),
    (re.compile(r"\bwithKnownIssue\b"), "xfail marker"),
    (re.compile(r"\bunittest\.(skip|skipIf|skipUnless|expectedFailure)\b"), "skip or xfail marker"),
    (re.compile(r"@(skip|skipIf|skipUnless|expectedFailure)\b"), "skip or xfail marker"),
    (re.compile(r"\braise\s+(unittest\.)?SkipTest\b"), "skip marker"),
    (re.compile(r"\bfrom\s+unittest\s+import\b.*\b(skip|skipIf|skipUnless|expectedFailure|SkipTest)\b"),
     "skip or xfail marker"),
    (re.compile(r"\b(it|test|describe)\.(skip|todo|fails|fixme)\b|\b(xit|xdescribe|xtest)\("), "skip marker"),
    (re.compile(r"\bt\.Skip(Now|f)?\("), "skip marker"),
    (re.compile(r"\bcontinue-on-error\s*:\s*(true|\$\{\{)", re.IGNORECASE), "fail-open setting"),
    (re.compile(r"\|\|\s*(true\b|:(?![\w])|exit\s+0\b)"), "fail-open command"),
    (re.compile(r"(^|\s)--ignore(-glob)?(=|\s|$)"), "test excluded from the run"),
    (re.compile(r"(^|\s)--deselect(=|\s|$)"), "test excluded from the run"),
]
# Details of the command-line and CI settings; these are checked in any file. The other
# markers (including ``|| true``, which is ordinary code in production) count only in test
# files, workflows and test configuration.
ANYWHERE_DETAILS = {"fail-open setting", "test excluded from the run"}
SKIP_EXEMPT_SUFFIXES = {".md", ".rst", ".txt"}

ASSERTION = re.compile(
    r"(?<![\w.])assert\b|\bassert[A-Z_]\w*\s*\(|\bXCTAssert\w*\s*\(|#(expect|require)\s*\("
    r"|\bexpect\(|\bpytest\.(raises|warns)\b|\.should\b"
    r"|\b(XCTFail|XCTUnwrap|Issue\.record|pytest\.fail|self\.fail)\s*\("
)
COMMENT = re.compile(r"^\s*(#(?!expect|require)|//|\*|/\*)")
STRING_LITERAL = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')
TRAILING_COMMENT = re.compile(r"\s+(#\s.*|//.*)$")

CONFIG_NAMES = {
    "pytest.ini", "pytest.toml", ".pytest.ini", ".pytest.toml", "tox.ini", ".coveragerc", "conftest.py", "setup.cfg", "noxfile.py",
    "codecov.yml", ".codecov.yml", ".nycrc", ".nycrc.json",
}
CONFIG_PATTERNS = [
    re.compile(r"^(jest|vitest|karma|playwright(-ct)?)\.config\.[A-Za-z]+$"),
    re.compile(r"^.+\.xctestplan$"),
]
CONFIG_PATHS = {".t6-consumer-allowlist.json"}
CONFIG_PREFIXES = (".github/",)
# Shared files count only when a changed line is about tests or coverage.
SHARED_CONFIG_LINES = {
    "package.json": re.compile(r'"(test|jest|vitest|coverage|nyc|c8)'),
    "Package.swift": re.compile(r"\btestTarget\b"),
}
# The same for Xcode schemes, matched by suffix: test selection and coverage lines only.
XCSCHEME_TEST_LINE = re.compile(
    r"SkippedTests|SelectedTests|TestableReference|TestPlan|<Test\b|\bIdentifier =|\bskipped =|[Cc]odeCoverage"
)
# In package.json a change inside one of these top-level sections counts, whatever the key.
PACKAGE_TEST_SECTIONS = {"jest", "vitest", "nyc", "c8"}
PACKAGE_SECTION = re.compile(r'^(?: {2}|\t)"([^"]+)"\s*:')
# pyproject.toml counts when any changed line sits inside one of these tables, whatever the key.
PYPROJECT_TEST_TABLE = re.compile(r"^\s*\[\[?\s*tool\.(pytest|coverage)")
TOML_TABLE = re.compile(r"^\s*\[")

HEADER = re.compile(r"^diff --git (.+)$")
C_ESCAPES = {"n": 10, "t": 9, "r": 13, "a": 7, "b": 8, "f": 12, "v": 11, "\\": 92, '"': 34}
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


@dataclass(frozen=True)
class Hit:
    path: str
    line: int
    rule: str
    detail: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line} - {self.rule}: {self.detail}"


@dataclass
class FileDiff:
    old_path: str
    new_path: str
    deleted: bool = False
    # (line number, text); added lines use new numbers, removed lines old numbers.
    added: list[tuple[int, str]] = field(default_factory=list)
    removed: list[tuple[int, str]] = field(default_factory=list)


def is_test_path(path: str) -> bool:
    pure = PurePosixPath(path)
    return in_test_directory(path) or bool(TEST_NAME.search(pure.name))


def in_test_directory(path: str) -> bool:
    return bool(TEST_DIRECTORIES & {part.lower() for part in PurePosixPath(path).parts[:-1]})


def unquote(text: str) -> str:
    """Undo git's C-style quoting of a path (used for names with non-ASCII bytes)."""
    if not (len(text) >= 2 and text.startswith('"') and text.endswith('"')):
        return text
    raw = bytearray()
    body = text[1:-1]
    i = 0
    while i < len(body):
        char = body[i]
        if char == "\\" and i + 1 < len(body):
            octal = re.match(r"[0-7]{3}", body[i + 1:])
            if octal:
                raw.append(int(octal.group(), 8))
                i += 4
                continue
            raw.append(C_ESCAPES.get(body[i + 1], ord(body[i + 1])))
            i += 2
            continue
        raw += char.encode()
        i += 1
    return raw.decode(errors="replace")


def strip_prefix(path: str, prefix: str) -> str:
    path = unquote(path)
    return path[len(prefix):] if path.startswith(prefix) else path


def split_header(rest: str) -> tuple[str, str]:
    """Split the paths of a ``diff --git`` line, quoted or not."""
    quoted = re.match(r'^("(?:\\.|[^"\\])*"|\S+) (.+)$', rest) if rest.startswith('"') else None
    if quoted:
        return strip_prefix(quoted.group(1), "a/"), strip_prefix(quoted.group(2), "b/")
    if rest.endswith('"') and ' "b/' in rest:
        first, second = rest.split(' "b/', 1)
        return strip_prefix(first, "a/"), strip_prefix('"b/' + second, "b/")
    half = (len(rest) - 1) // 2
    if len(rest) % 2 == 1 and rest[half] == " " and rest[:half][2:] == rest[half + 1:][2:]:
        return rest[2:half], rest[half + 3:]
    match = re.match(r"^a/(.+) b/(.+)$", rest)
    return (match.group(1), match.group(2)) if match else (rest, rest)


def parse_diff(diff: str) -> list[FileDiff]:
    """Split a ``git diff --unified=0`` into per-file added and removed lines."""
    files: list[FileDiff] = []
    current: FileDiff | None = None
    old_line = new_line = 0
    in_hunk = False
    for raw in diff.splitlines():
        header = HEADER.match(raw)
        if header:
            old_path, new_path = split_header(header.group(1))
            current = FileDiff(old_path=old_path, new_path=new_path)
            files.append(current)
            in_hunk = False
            continue
        if current is None:
            continue
        if not in_hunk:
            if raw.startswith("deleted file mode"):
                current.deleted = True
            elif raw.startswith("rename from "):
                current.old_path = unquote(raw[len("rename from "):])
            elif raw.startswith("rename to "):
                current.new_path = unquote(raw[len("rename to "):])
            elif raw.startswith(('--- a/', '--- "a/')):
                current.old_path = strip_prefix(raw[len("--- "):], "a/")
            elif raw.startswith(('+++ b/', '+++ "b/')):
                current.new_path = strip_prefix(raw[len("+++ "):], "b/")
        hunk = HUNK.match(raw)
        if hunk:
            old_line, new_line = int(hunk.group(1)), int(hunk.group(3))
            in_hunk = True
        elif in_hunk and raw.startswith("+"):
            current.added.append((new_line, raw[1:]))
            new_line += 1
        elif in_hunk and raw.startswith("-"):
            current.removed.append((old_line, raw[1:]))
            old_line += 1
    return files


def assertion_code(text: str) -> str:
    """The code of a line without string contents or a trailing comment."""
    return TRAILING_COMMENT.sub("", STRING_LITERAL.sub('""', text))


def count_assertions(lines: list[tuple[int, str]]) -> list[int]:
    return [n for n, text in lines if not COMMENT.match(text) and ASSERTION.search(assertion_code(text))]


# Returns the text of a file on the "old" or "new" side of the diff, or None when unknown.
FileReader = Callable[[str, str], "str | None"]


def in_test_table(change: FileDiff, read: FileReader | None) -> bool:
    """True when a changed line of pyproject.toml is inside a pytest or coverage table."""
    for side, path, lines in (("old", change.old_path, change.removed), ("new", change.new_path, change.added)):
        if not lines:
            continue
        if any(PYPROJECT_TEST_TABLE.match(text) for _, text in lines):
            return True
        text = read(side, path) if read else None
        if text is None:
            continue
        inside: dict[int, bool] = {}
        current = False
        for number, line in enumerate(text.splitlines(), start=1):
            if TOML_TABLE.match(line):
                current = bool(PYPROJECT_TEST_TABLE.match(line))
            inside[number] = current
        if any(inside.get(number, False) for number, _ in lines):
            return True
    return False


def in_package_test_section(change: FileDiff, read: FileReader | None) -> bool:
    """True when a changed line of package.json is inside a jest, vitest, nyc or c8 section."""
    for side, path, lines in (("old", change.old_path, change.removed), ("new", change.new_path, change.added)):
        text = read(side, path) if read and lines else None
        if text is None:
            continue
        inside: dict[int, bool] = {}
        current = False
        for number, line in enumerate(text.splitlines(), start=1):
            match = PACKAGE_SECTION.match(line)
            if match:
                current = match.group(1) in PACKAGE_TEST_SECTIONS
            inside[number] = current
        if any(inside.get(number, False) for number, _ in lines):
            return True
    return False


def is_config(change: FileDiff, read: FileReader | None = None) -> bool:
    paths = {change.old_path, change.new_path}
    if any(p in CONFIG_PATHS or p.startswith(CONFIG_PREFIXES) for p in paths):
        return True
    path = change.new_path if not change.deleted else change.old_path
    name = PurePosixPath(path).name
    if name in CONFIG_NAMES or any(p.match(name) for p in CONFIG_PATTERNS):
        return True
    if name == "pyproject.toml":
        return in_test_table(change, read)
    pattern = XCSCHEME_TEST_LINE if name.endswith(".xcscheme") else SHARED_CONFIG_LINES.get(name)
    if pattern is None:
        return False
    if any(pattern.search(text) for _, text in change.added + change.removed):
        return True
    return name == "package.json" and in_package_test_section(change, read)


def find_hits(diff: str, read: FileReader | None = None) -> list[Hit]:
    hits: list[Hit] = []
    files = parse_diff(diff)
    lost = gained = 0
    losses: list[tuple[FileDiff, list[int]]] = []

    for change in files:
        if is_test_path(change.old_path) and (
            change.deleted or not is_test_path(change.new_path)
            or (in_test_directory(change.old_path) and not in_test_directory(change.new_path))
        ):
            action = "deleted" if change.deleted else f"moved to {change.new_path}"
            hits.append(Hit(change.old_path, 1, "test-removed", f"test file {action}"))

        config = is_config(change, read)
        in_scope = is_test_path(change.new_path) or config
        if not change.deleted and PurePosixPath(change.new_path).suffix not in SKIP_EXEMPT_SUFFIXES:
            for number, text in change.added:
                for pattern, detail in SKIP_MARKERS:
                    if (in_scope or detail in ANYWHERE_DETAILS) and pattern.search(text):
                        hits.append(Hit(change.new_path, number, "skip-marker", detail))
                        break

        if config:
            path = change.old_path if change.deleted or change.old_path != change.new_path else change.new_path
            hits.append(Hit(path, 1, "ci-change", "CI workflow or test configuration changed"))

        if is_test_path(change.old_path) or is_test_path(change.new_path):
            removed = count_assertions(change.removed)
            added = count_assertions(change.added)
            lost += len(removed)
            gained += len(added)
            if len(removed) > len(added):
                losses.append((change, removed))

    if lost > gained:
        for change, removed in losses:
            net = len(removed) - len(count_assertions(change.added))
            hits.append(
                Hit(change.old_path, removed[0], "assertion-loss",
                    f"{net} fewer assertion lines ({lost} removed and {gained} added in all test files)")
            )
    return sorted(hits, key=lambda h: (h.path, h.line, h.rule))


def decide(diff: str, labels: Sequence[str], read: FileReader | None = None) -> tuple[list[Hit], int]:
    """Return the hits and the exit code: 1 for hits unless the override label is set."""
    hits = find_hits(diff, read)
    return hits, 1 if hits and OVERRIDE_LABEL not in labels else 0


def git_diff(base: str, head: str) -> str:
    # --no-ext-diff and --no-textconv keep repository config from running programs.
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", "diff", "--no-color", "--no-ext-diff", "--no-textconv", "-M", "--unified=0",
         f"{base}...{head}"],
        check=True, capture_output=True, text=True, errors="replace",
    ).stdout


def git_reader(base: str, head: str) -> FileReader:
    """Read file text from git objects only; the checkout is never opened."""
    def read(side: str, path: str) -> str | None:
        revision = head if side == "new" else subprocess.run(
            ["git", "merge-base", base, head], capture_output=True, text=True).stdout.strip() or base
        result = subprocess.run(["git", "show", f"{revision}:{path}"], capture_output=True, text=True,
                                errors="replace")
        return result.stdout if result.returncode == 0 else None
    return read


def parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--base", required=True, help="base commit of the pull request")
    parser.add_argument("--head", required=True, help="head commit of the pull request")
    parser.add_argument("--labels", default="[]", help="pull request labels as a JSON array")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parse_arguments(argv)
    labels = json.loads(arguments.labels)
    if not isinstance(labels, list) or not all(isinstance(label, str) for label in labels):
        print("--labels must be a JSON array of strings", file=sys.stderr)
        return 2
    hits, code = decide(git_diff(arguments.base, arguments.head), labels,
                        git_reader(arguments.base, arguments.head))
    for hit in hits:
        print(hit)
    if hits and code == 0:
        print(f"Referee: {len(hits)} hit(s) allowed by the {OVERRIDE_LABEL} label.")
    elif hits:
        print(f"Referee: {len(hits)} hit(s). Fix them or ask a maintainer to add the {OVERRIDE_LABEL} label.")
    else:
        print("Referee: no hits.")
    return code


if __name__ == "__main__":
    sys.exit(main())
