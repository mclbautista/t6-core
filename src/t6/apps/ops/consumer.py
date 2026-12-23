"""Check an app against the consumer contract in ADR 0002.

The check is a best-effort text scan, not a proof. In particular the ``t6-module`` rule
(``python -m t6.<module>``) reads source and configuration text for the common spellings, and
cannot see a module name built at run time. A spelling it misses is a follow-up issue, not a blocker.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path
import re

__all__ = ["Finding", "check"]

SKIPPED_DIRECTORIES = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".tox"})

_HOSTS: dict[str, str] = {
    "Notion": r"api\.notion\.com",
    "OpenRouter": r"openrouter\.ai",
    "DeepSeek": r"api\.deepseek\.com",
    "Frame.io": r"(?:[\w-]+\.)+frame\.io|(?:[\w-]+\.)+adobelogin\.com",
}
_HOST = re.compile(
    r"(?<![\w.-])(?:" + "|".join(f"(?P<{name.replace('.', '_')}>{pattern})" for name, pattern in _HOSTS.items()) + r")(?![\w-])",
    re.IGNORECASE,
)
_ALLOWED_T6 = ("t6.client", "t6.verbs")
_ALLOWLIST = ".t6-consumer-allowlist.json"
_NEVER = "never"
_CREDENTIAL = re.compile(
    r"(?<![A-Za-z0-9_])(?:(?:T6_)?NOTION_(?:API_KEY|TOKEN)|(?:OPENAI|ANTHROPIC|OPENROUTER|DEEPSEEK|GEMINI|GOOGLE|MISTRAL|GROQ|COHERE|XAI|AZURE_OPENAI)_(?:API_KEY|TOKEN|SECRET|CREDENTIALS|APPLICATION_CREDENTIALS|CLIENT_SECRET)|GOOGLE_APPLICATION_CREDENTIALS|GOOGLE_CLOUD_(?:API_KEY|CREDENTIALS))(?![A-Za-z0-9_])",
    re.IGNORECASE,
)
_PYTHON_FLAGS = "bBdEiIOPqRsSuvx"
_MODULE_RUN = re.compile(r"(?<![\w-])-[" + _PYTHON_FLAGS + r"]*m(?:[\s\"',\\-]+|(?=t6\.))(t6\.[A-Za-z_][\w.]*)")
_CONFIG_SUFFIXES = frozenset({".env", ".yaml", ".yml", ".toml", ".json", ".ini", ".cfg"})
_SCRIPT_SUFFIXES = frozenset({".dockerfile", ".sh", ".bash", ".zsh"})
_SHEBANG = re.compile(rb"#![ \t]*(?:\S*/)?(?:env[ \t]+(?:-\S+[ \t]+)*)?(?:sh|bash|zsh)\b")


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    rule: str
    detail: str

    def as_json(self) -> dict[str, object]:
        return {"file": self.file, "line": self.line, "rule": self.rule, "detail": self.detail}


def check(root: Path) -> list[Finding]:
    """Scan ``root`` (a directory or one .py file); findings are ordered by file and line."""
    findings: list[Finding] = []
    for path in _python_files(root):
        name = str(path)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=name)
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError) as error:
            findings.append(Finding(name, getattr(error, "lineno", None) or 1, "unreadable", f"cannot parse: {error}"))
            continue
        findings.extend(_scan(tree, name))
    for path in _config_files(root):
        try:
            lines = [("" if line.lstrip().startswith("#") else line) for line in path.read_text(encoding="utf-8").splitlines()]
            if not _is_script(path):
                for number, line in enumerate(lines, 1):
                    for match in _CREDENTIAL.finditer(line):
                        findings.append(Finding(str(path), number, "credential", f"references {match.group()}"))
            findings.extend(_module_runs("\n".join(lines), str(path), 1))
        except (OSError, UnicodeDecodeError) as error:
            findings.append(Finding(str(path), 1, "unreadable", f"cannot read: {error}"))
    return sorted(findings, key=lambda f: (f.file, f.line, f.rule))


def _python_files(root: Path) -> list[Path]:
    if root.is_file():
        return [root] if root.suffix == ".py" else []
    return sorted(p for p in root.rglob("*.py") if not SKIPPED_DIRECTORIES.intersection(p.relative_to(root).parts))


def _is_script(path: Path) -> bool:
    """Shell scripts and Dockerfiles: only the ``t6-module`` rule applies to them."""
    return path.suffix.lower() in _SCRIPT_SUFFIXES or path.name.startswith("Dockerfile") or _has_shell_shebang(path)


def _has_shell_shebang(path: Path) -> bool:
    """True for a file with no extension whose first line is a ``sh``, ``bash`` or ``zsh`` shebang."""
    if path.suffix:
        return False
    try:
        with path.open("rb") as handle:
            return _SHEBANG.match(handle.readline(256)) is not None
    except OSError:
        return False


def _config_files(root: Path) -> list[Path]:
    if root.is_file():
        return [] if root.suffix == ".py" else [root]
    return sorted(p for p in root.rglob("*") if p.is_file() and p.name != _ALLOWLIST
                  and (p.suffix.lower() in _CONFIG_SUFFIXES or p.name.startswith(".env") or _is_script(p))
                  and not SKIPPED_DIRECTORIES.intersection(p.relative_to(root).parts))


def _in_tests(relative: Path) -> bool:
    """True for a file under the app's top-level ``tests/`` directory."""
    return len(relative.parts) > 1 and relative.parts[0] == "tests"


def apply_allowlist(root: Path, findings: list[Finding]) -> tuple[list[Finding], list[dict[str, str]]]:
    """Apply exact file/rule exceptions; report every entry, including expired ones."""
    base = root if root.is_dir() else root.parent
    path = base / _ALLOWLIST
    if not path.exists():
        return findings, []
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(entries, list):
            raise ValueError("expected a list of exceptions")
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {"name", "file", "rule", "expires"}:
                raise ValueError("each exception needs name, file, rule and expires")
            if not all(isinstance(value, str) and value.strip() for value in entry.values()):
                raise ValueError("exception fields must be non-empty strings")
            if entry["rule"] not in {"adapter-import", "credential", "direct-http", "t6-import", "t6-module"}:
                raise ValueError("unknown exception rule")
            if Path(entry["file"]).is_absolute() or ".." in Path(entry["file"]).parts:
                raise ValueError("exception file must be relative to the app")
            if entry["rule"] == "t6-import" and not _in_tests(Path(entry["file"])):
                raise ValueError("unknown exception rule: t6-import is only for a file under tests/")
            if entry["expires"] == _NEVER:
                if not _in_tests(Path(entry["file"])):
                    raise ValueError('expires "never" is only for a file under tests/')
            elif date.fromisoformat(entry["expires"]).isoformat() != entry["expires"]:
                raise ValueError("expiry must be YYYY-MM-DD")
    except (OSError, UnicodeDecodeError, ValueError, TypeError) as error:
        return findings + [Finding(str(path), 1, "allowlist", f"invalid allow-list: {error}")], []
    active = []
    for entry in entries:
        if entry["expires"] != _NEVER and date.fromisoformat(entry["expires"]) < date.today():
            findings.append(Finding(str(path), 1, "allowlist", f"expired exception {entry['name']} ({entry['expires']})"))
        else:
            active.append(entry)
    findings = [f for f in findings if not any(
        f.rule == entry["rule"] and Path(f.file).resolve() == (base / entry["file"]).resolve()
        # A link must not carry a test-only exception over to app code.
        and (_in_tests(Path(f.file).relative_to(base))
             or (entry["rule"] != "t6-import" and entry["expires"] != _NEVER))
        for entry in active
    )]
    return findings, entries


def _t6_refused(module: str) -> bool:
    """True for ``t6`` or a ``t6`` submodule other than ``t6.client`` and ``t6.verbs`` (and their submodules)."""
    if module != "t6" and not module.startswith("t6."):
        return False
    return not any(module == allowed or module.startswith(allowed + ".") for allowed in _ALLOWED_T6)


_ADAPTERS = ("t6.notion", "t6.llm", "t6.integrations.notion", "t6.integrations.llm")


def _is_adapter(module: str) -> bool:
    """True for the Notion and LLM adapters, at their current and their earlier module paths."""
    return any(module == adapter or module.startswith(adapter + ".") for adapter in _ADAPTERS)


def _module_runs(text: str, file: str, line: int) -> list[Finding]:
    """`python -m t6.<module>` in ``text``: apps start t6-core programs with a `t6 ...` command instead."""
    return [Finding(file, line + text.count("\n", 0, match.start()), "t6-module", f"runs python -m {match.group(1)}; use a t6 command")
            for match in _MODULE_RUN.finditer(text)]


def _docstring_nodes(tree: ast.AST) -> set[int]:
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                found.add(id(first.value))
    return found


def _scan(tree: ast.AST, file: str) -> list[Finding]:
    docstrings = _docstring_nodes(tree)
    findings: list[Finding] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_adapter(alias.name):
                    findings.append(Finding(file, node.lineno, "adapter-import", f"imports {alias.name}"))
                elif _t6_refused(alias.name):
                    findings.append(Finding(file, node.lineno, "t6-import", f"imports {alias.name}"))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 0:
                if module == "t6":
                    if any(alias.name in {"notion", "llm"} for alias in node.names):
                        findings.append(Finding(file, node.lineno, "adapter-import", "imports from t6"))
                    findings.extend(
                        Finding(file, node.lineno, "t6-import", "imports t6" if alias.name == "*" else f"imports t6.{alias.name}")
                        for alias in node.names
                        if alias.name not in {"notion", "llm"} and (alias.name == "*" or _t6_refused(f"t6.{alias.name}"))
                    )
                elif _is_adapter(module):
                    findings.append(Finding(file, node.lineno, "adapter-import", f"imports from {module}"))
                elif _t6_refused(module):
                    findings.append(Finding(file, node.lineno, "t6-import", f"imports {module}"))
        elif isinstance(node, (ast.List, ast.Tuple)):
            items = node.elts
            for flag, target in zip(items, items[1:]):
                if (isinstance(flag, ast.Constant) and isinstance(flag.value, str)
                        and re.fullmatch(f"-[{_PYTHON_FLAGS}]*m", flag.value)
                        and isinstance(target, ast.Constant) and isinstance(target.value, str)):
                    findings.extend(_module_runs(f"{flag.value} {target.value}", file, target.lineno))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            findings.extend(_module_runs(node.value, file, node.lineno))
            credential = _CREDENTIAL.search(node.value)
            if credential:
                findings.append(Finding(file, node.lineno, "credential", f"references {credential.group()}"))
            match = _HOST.search(node.value)
            if match:
                service = next(name for name in _HOSTS if match.group(name.replace(".", "_")))
                findings.append(Finding(file, node.lineno, "direct-http", f"names the {service} API host {match.group(0)}"))
    return findings
