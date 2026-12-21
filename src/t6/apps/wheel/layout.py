"""The wheel layout file (spec #889 W10): the helper parses it so the overlay needs no YAML parser.

The personal file `~/.config/t6-wheel/wheel.yaml` wins over `/Library/Application Support/T6/wheel/wheel.yaml`. Both are read on every
`layout.get`. A bad file answers `layout_invalid` with a message that names the file and the line; no file answers `layout_missing`.

```yaml
hotkey: option+shift+w
wheel:                      # at most 8 slices per ring
  - label: Difference
    action: composite.set   # an action; its other keys are its arguments
    mode: difference
  - label: More
    wheel: [...]            # a sub-wheel instead of an action
```
"""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

from .commands import COMPOSITE_MODES

MAX_SLICES = 8
PERSONAL_FILE = Path.home() / ".config" / "t6-wheel" / "wheel.yaml"
DEFAULT_FILE = Path("/Library/Application Support/T6/wheel/wheel.yaml")
# action name -> {argument: allowed values}; every argument is required
ACTIONS: dict[str, dict[str, Sequence[str]]] = {
    "composite.set": {"mode": tuple(COMPOSITE_MODES)},
    "undo.last": {},
}


class LayoutError(Exception):
    def __init__(self, path: Path, node: yaml.Node | yaml.Mark | None, problem: str) -> None:
        mark = node.start_mark if isinstance(node, yaml.Node) else node
        super().__init__(f"{path}:{mark.line + 1}: {problem}" if mark is not None else f"{path}: {problem}")


def layout_file(candidates: Sequence[Path]) -> Path | None:
    return next((p for p in candidates if p.is_file()), None)


def _mapping(node: yaml.Node, path: Path, what: str) -> dict[str, yaml.Node]:
    if not isinstance(node, yaml.MappingNode):
        raise LayoutError(path, node, f"{what} must be a mapping")
    fields: dict[str, yaml.Node] = {}
    for key, value in node.value:
        if not isinstance(key, yaml.ScalarNode):
            raise LayoutError(path, key, f"{what} has a key that is not text")
        if key.value in fields:
            raise LayoutError(path, key, f"{what} repeats '{key.value}'")
        fields[key.value] = value
    return fields


def _text(node: yaml.Node, path: Path, what: str) -> str:
    if not isinstance(node, yaml.ScalarNode) or not node.value.strip():
        raise LayoutError(path, node, f"{what} must be non-empty text")
    return str(node.value)


def _ring(node: yaml.Node, path: Path) -> list[dict[str, Any]]:
    if not isinstance(node, yaml.SequenceNode) or not node.value:
        raise LayoutError(path, node, "a wheel must be a non-empty list of slices")
    if len(node.value) > MAX_SLICES:
        raise LayoutError(path, node, f"a ring has {len(node.value)} slices; the most is {MAX_SLICES}")
    return [_slice(item, path) for item in node.value]


def _slice(node: yaml.Node, path: Path) -> dict[str, Any]:
    fields = _mapping(node, path, "a slice")
    if "label" not in fields:
        raise LayoutError(path, node, "a slice needs a 'label'")
    label = _text(fields["label"], path, "'label'")
    if ("action" in fields) == ("wheel" in fields):
        raise LayoutError(path, node, f"slice '{label}' needs either an 'action' or a 'wheel'")
    if "wheel" in fields:
        extra = set(fields) - {"label", "wheel"}
        if extra:
            raise LayoutError(path, fields[sorted(extra)[0]], f"slice '{label}' has a wheel, so it cannot have '{sorted(extra)[0]}'")
        return {"label": label, "wheel": _ring(fields["wheel"], path)}
    action = _text(fields["action"], path, "'action'")
    if action not in ACTIONS:
        raise LayoutError(path, fields["action"], f"unknown action '{action}'; known: {', '.join(ACTIONS)}")
    arguments: dict[str, str] = {}
    for name, allowed in ACTIONS[action].items():
        if name not in fields:
            raise LayoutError(path, node, f"action '{action}' needs '{name}'")
        arguments[name] = _text(fields[name], path, f"'{name}'")
        if arguments[name] not in allowed:
            raise LayoutError(path, fields[name], f"'{name}' of '{action}' must be one of: {', '.join(allowed)}")
    extra = set(fields) - {"label", "action", *ACTIONS[action]}
    if extra:
        raise LayoutError(path, fields[sorted(extra)[0]], f"action '{action}' has no argument '{sorted(extra)[0]}'")
    return {"label": label, "action": action, **arguments}


def parse_layout(path: Path) -> dict[str, Any]:
    """The parsed layout of one file; raises LayoutError naming the file and line."""
    try:
        root = yaml.compose(path.read_text(encoding="utf-8"))
    except yaml.MarkedYAMLError as error:
        raise LayoutError(path, error.problem_mark, str(error.problem)) from error
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise LayoutError(path, None, f"cannot read: {error}") from error
    if root is None:
        raise LayoutError(path, None, "the file is empty")
    fields = _mapping(root, path, "the layout")
    for name in ("hotkey", "wheel"):
        if name not in fields:
            raise LayoutError(path, root, f"the layout needs '{name}'")
    extra = set(fields) - {"hotkey", "wheel"}
    if extra:
        raise LayoutError(path, fields[sorted(extra)[0]], f"unknown key '{sorted(extra)[0]}'")
    return {"hotkey": _text(fields["hotkey"], path, "'hotkey'"), "wheel": _ring(fields["wheel"], path)}


def layout_answer(candidates: Sequence[Path]) -> dict[str, Any]:
    """The `layout.get` answer: the personal file if it exists, else the default, read afresh."""
    path = layout_file(candidates)
    if path is None:
        return {"ok": False, "action": "layout.get", "error": "layout_missing",
                "message": "no layout file: " + " or ".join(str(p) for p in candidates)}
    try:
        return {"ok": True, "action": "layout.get", "error": None, "file": str(path), "layout": parse_layout(path)}
    except LayoutError as error:
        return {"ok": False, "action": "layout.get", "error": "layout_invalid", "file": str(path), "message": str(error)}
