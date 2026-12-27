#!/usr/bin/env python3
"""Stop secrets and client data from reaching a public T6 repository.

Run from the root of any git repository:

    python3 scripts/public_repo_safety.py

Three checks run over tracked files only:

1. Forbidden paths: env files, databases, real configs, data folders and
   token stores.
2. Names: no tracked line may contain a name from the denylist. The denylist
   comes from the T6_NAMES_DENYLIST environment variable (one name per line)
   or a file outside the repository via T6_NAMES_DENYLIST_FILE or --names-file.
   Words of a name may be joined by spaces, line breaks, "-" or "_". Matches
   print the file and line where they start, never the name.
3. Secrets: gitleaks scans commits (the given --range, the commits not yet
   pushed, or --full-history). Set T6_GITLEAKS to use a specific binary.

With --text-items FILE only the names check runs, on JSON lines of
{"loc": "...", "text": "..."}, and each matching loc is printed.

The script uses only the standard library so any repository can run it.
"""

from __future__ import annotations

import argparse
from bisect import bisect_right
from collections.abc import Iterable, Iterator, Sequence
from fnmatch import fnmatch
from itertools import accumulate
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys

GITLEAKS_VERSION = "8.21.2"

ALLOWED_NAMES = {".env.example", "config.example.yaml", "config.example.yml"}
FORBIDDEN_NAMES = [
    ".env",
    ".env.*",
    "*.db",
    "*.sqlite",
    "*.sqlite3",
    "config.yaml",
    "config.yml",
    "token.json",
    "tokens.json",
    "*_token.json",
    "*_tokens.json",
    "*-token.json",
    "*-tokens.json",
    "*.token",
]
FORBIDDEN_DIRECTORIES = {"data"}


def forbidden_paths(paths: Iterable[str]) -> list[str]:
    """Return the tracked paths that must never be committed."""
    found = []
    for path in paths:
        parts = PurePosixPath(path).parts
        name = parts[-1]
        if FORBIDDEN_DIRECTORIES.intersection(parts[:-1]):
            found.append(path)
        elif name not in ALLOWED_NAMES and any(fnmatch(name, p) for p in FORBIDDEN_NAMES):
            found.append(path)
    return found


def load_denylist(names_file: str | None) -> list[str]:
    if names_file:
        text = Path(names_file).read_text(encoding="utf-8")
    else:
        text = os.environ.get("T6_NAMES_DENYLIST", "")
    names = []
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            names.append(line)
    return names


JOINERS = r"[\s_-]+"
# A letter or digit. Unlike \w it leaves out "_", which joins words.
LETTERS = r"[^\W_]+"


def fold(word: str) -> str:
    """Key under which words that differ only in case are equal."""
    return word.replace("\u0130", "i").replace("\u0131", "i").casefold()


class NameMatcher:
    """Find where any denied name starts and ends in a text.

    Words of a name may be joined by spaces, line breaks, "-" or "_". Trying
    every name at every position is too slow for a long list, so names are
    indexed by their first run of letters and tried only where that run occurs.
    """

    def __init__(self, names: Iterable[str]) -> None:
        indexed: dict[tuple[str, int], list[str]] = {}
        unindexed = []
        for name in names:
            words = [word for word in re.split(JOINERS, name) if word]
            if not words:
                continue
            body = JOINERS.join(re.escape(word) for word in words)
            first = re.search(LETTERS, words[0])
            if first:
                indexed.setdefault((fold(first.group()), first.start()), []).append(body)
            else:
                unindexed.append(body)
        self.indexed: dict[str, list[tuple[int, re.Pattern[str]]]] = {}
        for (key, offset), bodies in indexed.items():
            self.indexed.setdefault(key, []).append((offset, self.compile(bodies)))
        self.unindexed = self.compile(unindexed) if unindexed else None

    @staticmethod
    def compile(bodies: Sequence[str]) -> re.Pattern[str]:
        return re.compile(rf"(?<![^\W_])(?:{'|'.join(bodies)})(?![^\W_])", re.IGNORECASE)

    def spans(self, text: str) -> Iterator[tuple[int, int]]:
        for word in re.finditer(LETTERS, text):
            for offset, pattern in self.indexed.get(fold(word.group()), ()):
                if word.start() >= offset and (match := pattern.match(text, word.start() - offset)):
                    yield match.span()
        if self.unindexed:
            position = 0
            while match := self.unindexed.search(text, position):
                yield match.span()
                position = match.start() + 1

    def found(self, text: str) -> bool:
        return next(self.spans(text), None) is not None

    def hide(self, text: str) -> str:
        """Replace every denied name, so that text is safe to print."""
        parts, end = [], 0
        for start, stop in sorted(self.spans(text)):
            if start >= end:
                parts += [text[end:start], "[name]"]
            end = max(end, stop)
        return "".join(parts) + text[end:]


def name_hits(root: Path, paths: Iterable[str], matcher: NameMatcher) -> list[str]:
    """Return "file:line" for every tracked line where a denied name starts."""
    hits: list[str] = []
    for path in paths:
        try:
            content = (root / path).read_bytes()
        except (FileNotFoundError, IsADirectoryError):
            continue
        if b"\x00" in content:
            continue
        text = content.decode("utf-8", errors="replace")
        lines = text.splitlines(keepends=True)
        line_starts = list(accumulate(map(len, lines), initial=0))
        numbers = {bisect_right(line_starts, start) for start, _ in matcher.spans(text)}
        if path.endswith(".json"):
            for number, line in enumerate(lines, start=1):
                for match in re.finditer(r'"(?:[^"\\]|\\.)*"', line):
                    try:
                        value = json.loads(match.group())
                    except json.JSONDecodeError:
                        continue
                    if matcher.found(value):
                        numbers.add(number)
        hits.extend(f"{path}:{number}" for number in sorted(numbers))
    return hits


def check_text_items(items_file: str, matcher: NameMatcher, count: int) -> bool:
    """Report each "loc" whose "text" holds a denied name."""
    try:
        lines = Path(items_file).read_bytes().decode("utf-8").split("\n")
    except (OSError, UnicodeDecodeError):
        print(f"FAIL names: cannot read {matcher.hide(items_file)} as UTF-8 text")
        return False
    if lines[-1] == "":
        lines.pop()
    hits: dict[str, None] = {}
    for number, line in enumerate(lines, start=1):
        try:
            item = json.loads(line)
            loc, text = item["loc"], item["text"]
        except (ValueError, KeyError, TypeError):
            loc = text = None
        if not isinstance(loc, str) or not isinstance(text, str):
            print(f'FAIL names: line {number} is not a JSON object with "loc" and "text" strings')
            return False
        if matcher.found(text):
            hits[loc] = None
    for loc in hits:
        print(f"FAIL denied name at {matcher.hide(loc)}")
    if not hits:
        print(f"ok   names ({count} on the denylist)")
    return not hits


def default_range(root: Path) -> str | None:
    """Commits not yet on the upstream branch, or None for the whole history."""
    result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}"],
        cwd=root,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    return f"{result.stdout.strip()}..HEAD"


def scan_secrets(root: Path, log_range: str | None, matcher: NameMatcher) -> bool:
    gitleaks = os.environ.get("T6_GITLEAKS") or shutil.which("gitleaks")
    if not gitleaks or not Path(gitleaks).exists():
        print(
            f"FAIL secrets: gitleaks {GITLEAKS_VERSION} is not installed. Install it "
            "(https://github.com/gitleaks/gitleaks#installing) or pass --skip-secrets."
        )
        return False
    command = [gitleaks, "git", "--redact", "--no-banner", "--exit-code", "1"]
    if log_range:
        command.append(f"--log-opts={log_range}")
    command.append(str(root))
    scope = matcher.hide(log_range or "full history")
    # gitleaks quotes the range in git errors, so its output is masked too.
    result = subprocess.run(
        command, cwd=root, capture_output=True, encoding="utf-8", errors="replace"
    )
    print(matcher.hide(result.stdout), end="", flush=True)
    print(matcher.hide(result.stderr), end="", file=sys.stderr, flush=True)
    if result.returncode != 0:
        print(f"FAIL secrets: gitleaks found likely secrets in {scope}. Rotate them, then remove them.")
        return False
    print(f"ok   secrets: gitleaks found nothing in {scope}")
    return True


def tracked_files(root: Path) -> list[str]:
    output = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True
    ).stdout
    return [path for path in output.decode("utf-8").split("\0") if path]


def parse_arguments(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--range", help="git revision range for the secret scan, e.g. main..HEAD")
    scope.add_argument("--full-history", action="store_true", help="scan every commit for secrets")
    parser.add_argument("--skip-secrets", action="store_true", help="skip the gitleaks scan")
    parser.add_argument("--names-file", default=os.environ.get("T6_NAMES_DENYLIST_FILE"),
                        help="read the names denylist from a file outside the repository")
    parser.add_argument(
        "--text-items",
        metavar="FILE",
        help='check only names, in JSON lines of {"loc": "...", "text": "..."}',
    )
    parser.add_argument(
        "--require-names",
        action="store_true",
        help="fail when no denylist is configured (used in CI)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = parse_arguments(argv)
    root = Path(
        subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], check=True, capture_output=True, text=True
        ).stdout.strip()
    )
    names = load_denylist(arguments.names_file)
    matcher = NameMatcher(names)
    names_file_inside = bool(arguments.names_file) and (
        Path(arguments.names_file).resolve().is_relative_to(root.resolve())
    )

    if arguments.text_items is not None:
        if names_file_inside:
            print("FAIL names: the denylist file must be outside the repository")
            return 1
        if not names:
            print("FAIL names: no denylist. Set T6_NAMES_DENYLIST or pass --names-file.")
            return 1
        return 0 if check_text_items(arguments.text_items, matcher, len(names)) else 1

    paths = tracked_files(root)
    passed = True

    bad_paths = forbidden_paths(paths)
    for path in bad_paths:
        print(f"FAIL forbidden path: {matcher.hide(path)}")
    if bad_paths:
        passed = False
    else:
        print("ok   forbidden paths")

    if names_file_inside:
        print("FAIL names: the denylist file must be outside the repository")
        return 1
    if not names:
        if arguments.require_names:
            print("FAIL names: no denylist. Set the T6_NAMES_DENYLIST secret.")
            passed = False
        else:
            print("WARNING: names check skipped: set T6_NAMES_DENYLIST_FILE or pass --names-file")
    else:
        hits = name_hits(root, paths, matcher)
        for hit in hits:
            print(f"FAIL denied name at {matcher.hide(hit)}")
        if hits:
            passed = False
        else:
            print(f"ok   names ({len(names)} on the denylist)")

    if not arguments.skip_secrets:
        log_range = None if arguments.full_history else arguments.range or default_range(root)
        passed = scan_secrets(root, log_range, matcher) and passed

    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
