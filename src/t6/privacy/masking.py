"""Reversible masking: swap registry names for placeholders and get them back.

An app fills a :class:`Registry` with the people, projects and known IDs it
holds. :func:`pseudonymize` replaces each registered name in free text with a
numbered placeholder such as ``[person 1]`` and returns the :class:`Masked`
text with the :class:`Session` that issued the placeholders. Only the masked
text leaves the machine. The session stays local.

``Session.restore`` puts the names back into a validated output model. It
accepts placeholder variants that models produce (other case, extra or missing
spaces, missing brackets) and restores only placeholders it issued. If any
placeholder-shaped token is left over, it raises :class:`Unresolved` and
restores nothing: the call fails closed. ``Session.leaks`` reports registry
names that appear raw in an output model.

Privacy never reads Notion. The app decides which fields are free text and
which names to ``allow``.

What is hidden, and how IDs come back, is set per task by :class:`MaskOptions`.
The ``names`` preset (the default) hides the registered names, projects and
IDs. The ``strict`` preset also hides single name words, any ID or link found
in the text, and hides ordinary words only when capitalised.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import functools
import re
from collections.abc import Callable, Iterable, Sequence
from enum import Enum
from typing import Any, Literal, TypeVar, cast

from t6.privacy.words import (
    COMMON_WORDS,
    EXTRA_ORDINARY,
    FILIPINO_SENTENCE_STARTS,
    FILIPINO_WORDS,
    MONTH_WORDS,
    PLAIN_WORDS,
    PROJECT_PLAIN_WORDS,
    STUDIO_PLAIN_WORDS,
    STUDIO_SHORT_WORDS,
    TECHNICAL_WORDS,
    is_ordinary,
)

_PLAIN_NAME_WORDS = (PLAIN_WORDS | COMMON_WORDS) - EXTRA_ORDINARY
# Words of a Project name that say nothing about which Project it is.
_PLAIN_TITLE_WORDS = PLAIN_WORDS | COMMON_WORDS | MONTH_WORDS | TECHNICAL_WORDS | FILIPINO_WORDS

# What stands before a word that starts a sentence: nothing, or the end of the one before it, a bullet or an opening quote.
_SENTENCE_START = re.compile(r"(?:^|[.!?:;\n•\"“(])\s*\Z")

Kind = Literal["person", "project", "id"]
T = TypeVar("T")

# Any token shaped like a placeholder, issued or not: "[person 1]", "PERSON 1", "[ person1 ]".
_PLACEHOLDER = re.compile(r"(?<!\w)(?:\[\s*)?(person|project|id)\s*(\d+)\b(?:\s*\])?", re.I)

# ISO 8601 calendar dates and datetimes (e.g. 2025-09-29, 2025-09-29T03:45:00Z, 2025-09-29T03:45:00.123+08:00).
_ISO_DATE_OR_DATETIME = re.compile(
    r"(?<![\w-])\d{4}-\d{2}-\d{2}"
    r"(?:[Tt ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:[Zz]|[+-]\d{2}:?\d{2})?)?(?![\w-])"
)


def _is_valid_iso(candidate: str) -> bool:
    try:
        if len(candidate) == 10:
            dt.date.fromisoformat(candidate)
        else:
            dt.datetime.fromisoformat(candidate)
    except ValueError:
        return False
    return True


def _in_iso_timestamp(text: str, start: int, end: int) -> bool:
    """True when ``text[start:end]`` sits inside a valid ISO 8601 date or datetime token."""
    for match in _ISO_DATE_OR_DATETIME.finditer(text, max(0, start - 40)):
        if match.start() > start:
            return False
        if match.end() >= end and _is_valid_iso(match.group(0)):
            return True
    return False


# An ID or link found in the text, whether or not it was registered.
_DETECTED_IDS = (
    r"https?://\S*(?:notion\.(?:so|site|com)|t\.me)\S*"
    r"|\b(?:notion\.(?:so|site|com)|t\.me)/\S*"
    r"|\btg://\S*"
    r"|\b[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}\b"
    r"|(?<![\w@])@[A-Za-z0-9_]{3,}"
    r"|(?<!\d)(?<!\d[.,])\d{7,}(?!\d)(?![.,]\d)"
)


@dataclasses.dataclass(frozen=True)
class MaskOptions:
    """What one task hides, and how IDs come back. Set per task; ``NAMES`` and ``STRICT`` are the presets."""

    names: bool = True
    """Whole registered names: people, their aliases and handles."""
    name_words: bool = False
    """Single words of a person's name, when 3 letters or more and not a month name."""
    projects: bool = True
    """Project names and codes."""
    ids: bool = False
    """IDs and links found in the text: Notion and t.me links, tg:// links, UUIDs, @handles, runs of 7 or
    more digits. Registered IDs (``Registry.ids``) are always hidden."""
    id_restore: Literal["original", "[id]"] = "original"
    """What a restored ID becomes: the original text, or the fixed text ``[id]``."""
    ordinary_words: Literal["hidden", "capitalised", "readable"] = "hidden"
    """``capitalised``: a name word or Project code that is an ordinary word is hidden only as written,
    capitalised or in capitals, so "will" and "two" stay readable while "Will" and "TWO" are hidden. A
    Project name that is an ordinary word ("Home") is not hidden at all. ``readable``: an ordinary word
    is never a name, in any case; for fixed texts that the app writes and the provider reads."""
    skip_trivial: bool = False
    """Leave alone aliases and Project codes of one character, and Project names of under four letters
    or that are an ordinary word ("Home", "Live"), since they are far more often plain words."""
    ordinary_projects: bool = False
    """Hide also the Project names that ``ordinary_words`` and ``skip_trivial`` leave readable: as written,
    capitalised or in capitals, so "home" stays readable while "Home" is hidden. Words of 4 letters or more in any
    Project name are hidden the same way, unless they are ordinary or studio words."""
    subjects: tuple[str, ...] = ()
    """The Projects a text is about, by name. Each telling word of these names and their initials are hidden too, as
    written, capitalised or in capitals, because notes call a Project by a part of its name."""


NAMES = MaskOptions(ordinary_words="capitalised")
"""Hide registered names, projects and IDs. The default. A Project name that is an ordinary word stays
readable, and an ordinary-word Project code is hidden only as written, capitalised or in capitals."""

STRICT = MaskOptions(
    name_words=True, ids=True, id_restore="[id]", ordinary_words="capitalised", skip_trivial=True
)
"""The notion-reports redactor: also single name words and any ID or link in the text."""

FIXED_TEXT = MaskOptions(ordinary_words="readable", skip_trivial=True)
"""For texts the app writes and the provider reads (template, schema, question): a name counts only when it is
not an ordinary word and not a trivial term. Not a preset a caller can choose."""

PRESETS: dict[str, MaskOptions] = {"names": NAMES, "strict": STRICT}


def _options(options: MaskOptions | str) -> MaskOptions:
    if isinstance(options, MaskOptions):
        return options
    if options not in PRESETS:
        raise ValueError(f"unknown masking preset {options!r}; use one of {', '.join(PRESETS)}")
    return PRESETS[options]


@dataclasses.dataclass(frozen=True)
class Person:
    """A person, with every name an app wants hidden: aliases and chat handles."""

    name: str
    aliases: Sequence[str] = ()
    handles: Sequence[str] = ()


@dataclasses.dataclass(frozen=True)
class Project:
    """A project, hidden by its name and by its code."""

    name: str
    code: str | None = None


@dataclasses.dataclass(frozen=True)
class Registry:
    """The names to hide, filled by the app. Matching is by whole word and ignores case."""

    people: Sequence[Person] = ()
    projects: Sequence[Project] = ()
    ids: Sequence[str] = ()

    def terms(self) -> Iterable[tuple[Kind, str, bool]]:
        """Every registered name as ``(kind, name, is_handle)``."""
        for person in self.people:
            for name in (person.name, *person.aliases):
                yield "person", name, False
            for handle in person.handles:
                yield "person", handle.lstrip("@"), True
        for project in self.projects:
            yield "project", project.name, False
            if project.code:
                yield "project", project.code, False
        for known in self.ids:
            yield "id", known, False


@dataclasses.dataclass(frozen=True)
class Masked:
    """Text with registry names replaced by placeholders. Deliberately not a ``str``."""

    text: str


@dataclasses.dataclass(frozen=True)
class Leak:
    """A raw registry name found in an output model, at a field path such as ``changes[0].text``."""

    path: str
    name: str


class Unresolved(Exception):
    """An output model holds placeholder-shaped tokens that the session did not issue."""

    def __init__(self, tokens: Sequence[tuple[str, str]]) -> None:
        self.tokens = tuple(tokens)
        found = ", ".join(f"{token} at {path or '<root>'}" for path, token in self.tokens)
        super().__init__(f"unresolved placeholders: {found}")


def _key(text: str) -> str:
    return " ".join(text.lstrip("@").split()).casefold()


@dataclasses.dataclass(frozen=True)
class _Term:
    kind: Kind
    name: str
    loose: bool = True
    """Any case when true, else only as written, capitalised or in capitals."""
    is_handle: bool = False
    guess: bool = False
    """A word that is hidden to be sure, but is as often no name. A reply may use it (:meth:`Session.leaks`)."""


def _parts_of_title(title: str) -> list[str]:
    """What notes may call a Project by: each telling word of its name, and its initials with and without the plain words."""
    words = re.findall(r"[^\W_]+", title)
    telling = [w for w in words if w.casefold() not in _PLAIN_TITLE_WORDS]
    initials = {"".join(w[0] for w in some).upper() for some in (words, telling)}
    return [w for w in telling if len(w) >= 3 and w.isalpha()] + sorted(
        i for i in initials if len(i) >= 2 and not i.isdigit() and i.casefold() not in STUDIO_SHORT_WORDS)


def _terms(registry: Registry, options: MaskOptions) -> list[_Term]:
    """The names to hide under ``options``. The first kind to claim a name keeps it: person, project, ID."""
    cautious = options.ordinary_words == "capitalised"
    readable = options.ordinary_words == "readable"
    found: dict[str, _Term] = {}

    def add(term: _Term) -> None:
        key = _key(term.name)
        if not key:
            return
        known = found.get(key)
        if known is None:
            found[key] = term
        elif known.kind == term.kind and not (known.loose and term.loose):
            # One name from a full name and from a partial word: the stricter reading of "full" wins.
            found[key] = dataclasses.replace(known, loose=known.loose or term.loose, guess=known.guess and term.guess)

    words: list[_Term] = []
    for person in registry.people:
        if options.names:
            for name in (person.name, *person.aliases):
                stripped = name.strip()
                # In a fixed text an ordinary word is never a name, a person's included.
                if readable and is_ordinary(stripped):
                    continue
                if " " not in stripped and stripped.islower() and stripped.casefold() in _PLAIN_NAME_WORDS:
                    continue
                if len(stripped) >= (2 if options.skip_trivial and name != person.name else 1):
                    add(_Term("person", name, loose=not (cautious and stripped.casefold() in FILIPINO_WORDS)))
            for handle in person.handles:
                add(_Term("person", handle.lstrip("@"), is_handle=True))
        if options.name_words:
            for word in person.name.split():
                if (
                    len(word) >= 3
                    and word.casefold() not in MONTH_WORDS
                    and word.casefold() not in _PLAIN_NAME_WORDS
                    and _key(word) != _key(person.name)
                ):
                    if not (readable and is_ordinary(word)):
                        ordinary = is_ordinary(word) or word.casefold() in FILIPINO_WORDS
                        words.append(_Term("person", word, loose=not (cautious and ordinary)))
    # A partial word never weakens a full name, whatever order the people came in.
    full = {_key(t.name) for t in found.values()}
    for term in words:
        if _key(term.name) not in full:
            add(term)
    if options.projects:
        for project in registry.projects:
            name = project.name.strip()
            trivial = len(name) < 4 or name.casefold() in PROJECT_PLAIN_WORDS or is_ordinary(name)
            # A Project named with an ordinary word is skipped under `skip_trivial` (via `trivial`) and under any `ordinary_words` other than "hidden" (via `plain`).
            plain = name.casefold() in PROJECT_PLAIN_WORDS or is_ordinary(name)
            if name and not (options.skip_trivial and trivial) and not (options.ordinary_words != "hidden" and plain):
                add(_Term("project", project.name))
            elif name and options.ordinary_projects:
                add(_Term("project", project.name, loose=False, guess=True))
            code = (project.code or "").strip()
            if code and not (options.skip_trivial and len(code) < 2) and not (readable and is_ordinary(code)):
                ordinary = cautious and is_ordinary(code)
                add(_Term("project", code, loose=not ordinary, guess=ordinary and options.ordinary_projects))
        for subject in options.subjects:
            for part in _parts_of_title(subject):
                if _key(part) not in found:
                    add(_Term("project", part, loose=False, guess=True))
        if options.ordinary_projects:
            for project in registry.projects:
                for word in re.findall(r"[^\W\d_]{4,}", project.name):
                    if not is_ordinary(word) and word.casefold() not in _PLAIN_TITLE_WORDS | STUDIO_PLAIN_WORDS and _key(word) not in found:
                        add(_Term("project", word, loose=False, guess=True))
    for known in registry.ids:
        add(_Term("id", known))
    return list(found.values())


def _needs_decimal_guard(term: _Term, options: MaskOptions) -> bool:
    return options.ids and term.kind == "id" and term.name.lstrip("-").isdigit()


def _source(term: _Term, options: MaskOptions) -> str:
    """The pattern for one name: whole word, with the case rule and, for a number, no decimal reading."""
    if term.loose:
        body = r"\s+".join(re.escape(word) for word in _key(term.name).split())
        body = f"(?i:{body})"
    else:
        candidates = (
            (term.name.capitalize(), term.name.upper())
            if term.name.islower()
            else (term.name, term.name.capitalize(), term.name.upper())
        )
        forms = dict.fromkeys(re.escape(f) for f in candidates)
        body = "(?:" + "|".join(forms) + ")"
    guard_start = guard_end = ""
    if _needs_decimal_guard(term, options):
        guard_start, guard_end = r"(?<!\d[.,])", r"(?![.,]\d)"
    return rf"(?<!\w){guard_start}{'@?' if term.is_handle else ''}{body}(?!\w){guard_end}"


def _term_tokens(term: _Term) -> list[list[str]]:
    words = _key(term.name).split()
    tokens: list[str] = []
    for index, word in enumerate(words):
        if index:
            tokens.append(r"\s+")
        tokens.extend(re.escape(ch) for ch in word)
    return [["@", *tokens], tokens] if term.is_handle else [tokens]


def _trie_source(terms: Sequence[_Term]) -> str:
    root: dict[str, Any] = {}
    for term in terms:
        for seq in _term_tokens(term):
            node = root
            for token in seq:
                node = node.setdefault(token, {})
            node[""] = True

    def emit(node: dict[str, Any]) -> str:
        prefix: list[str] = []
        end = "" in node
        children = [(k, v) for k, v in node.items() if k != ""]
        while not end and len(children) == 1:
            token, nxt = children[0]
            prefix.append(token)
            end = "" in nxt
            children = [(k, v) for k, v in nxt.items() if k != ""]
        head = "".join(prefix)
        if not children:
            return head
        alts = [token + emit(child) for token, child in children]
        tail = alts[0] if len(alts) == 1 else "(?:" + "|".join(alts) + ")"
        if end:
            tail = f"(?:{tail})?" if len(alts) == 1 else f"{tail}?"
        return head + tail

    return rf"(?<!\w)(?i:{emit(root)})(?!\w)"


def _prefixes(key: str) -> list[str]:
    """Every beginning of ``key``, shortest first, ``key`` itself last."""
    return [key[:end] for end in range(1, len(key) + 1)]


class _Matcher:
    """One leftmost, longest-first pattern over the names to hide, and over detected IDs when asked."""

    def __init__(self, terms: Iterable[_Term], options: MaskOptions, *, detect_ids: bool = False) -> None:
        ordered = sorted(terms, key=lambda t: len(_key(t.name)), reverse=True)
        self.kinds: dict[str, Kind] = {_key(t.name): t.kind for t in ordered}
        self.guesses = frozenset(_key(t.name) for t in ordered if t.guess)
        loose: list[_Term] = []
        special: list[_Term] = []
        for term in ordered:
            if term.loose and not _needs_decimal_guard(term, options):
                loose.append(term)
            else:
                special.append(term)
        # Keep any special term that extends a shorter loose term (and any loose term extending it)
        # ahead of the trie in longest-first order so leftmost-longest semantics never shift.
        loose_keys = {_key(t.name) for t in loose}
        colliding_special = [t for t in special if any(p in loose_keys for p in _prefixes(_key(t.name))[:-1])]
        before_trie: list[_Term] = []
        if colliding_special:
            colliding_keys = {_key(t.name) for t in colliding_special}
            before_trie.extend(colliding_special)
            special = [t for t in special if _key(t.name) not in colliding_keys]
            moved_loose = [t for t in loose if any(p in colliding_keys for p in _prefixes(_key(t.name)))]
            if moved_loose:
                moved_keys = {_key(t.name) for t in moved_loose}
                before_trie.extend(moved_loose)
                loose = [t for t in loose if _key(t.name) not in moved_keys]
            before_trie.sort(key=lambda t: len(_key(t.name)), reverse=True)
        sources: list[str] = []
        if detect_ids:
            sources.append(f"(?P<detected>(?i:{_DETECTED_IDS}))")
        sources.extend(_source(t, options) for t in before_trie)
        if loose:
            sources.append(_trie_source(loose))
        sources.extend(_source(t, options) for t in special)
        self.pattern = re.compile("|".join(sources)) if sources else None

    def kind_of(self, match: re.Match[str]) -> Kind:
        """What a match is. One the ID patterns made is an ID, whatever a registered name says."""
        if "detected" in match.re.groupindex and match.group("detected") is not None:
            return "id"
        return self.kinds.get(_key(match.group(0)), "id")

    def finditer(self, text: str) -> Iterable[re.Match[str]]:
        return self.pattern.finditer(text) if self.pattern else ()

    def sub(self, replace: Callable[[re.Match[str]], str], text: str) -> str:
        return self.pattern.sub(replace, text) if self.pattern else text


@functools.lru_cache(maxsize=32)
def _compile_matcher(terms: tuple[_Term, ...], options: MaskOptions, detect_ids: bool) -> _Matcher:
    return _Matcher(terms, options, detect_ids=detect_ids)


class Session:
    """The local placeholder map for one masked payload. Never send it to a provider."""

    def __init__(
        self, registry: Registry, allow: Iterable[str] = (), options: MaskOptions | str = NAMES
    ) -> None:
        self._options = _options(options)
        allowed = {_key(name) for name in allow}
        self._allowed = allowed
        # Allowed names stay in the pattern so that a shorter name inside one is not masked.
        terms = tuple(_terms(registry, self._options))
        self._matcher = _compile_matcher(terms, self._options, self._options.ids)
        # Leaks look for names and registered IDs only, not for anything shaped like an ID.
        self._finder = self._matcher if not self._options.ids else _compile_matcher(terms, self._options, False)
        self._originals: dict[str, str] = {}
        self._by_value: dict[tuple[Kind, str], str] = {}
        self._counts: dict[Kind, int] = {"person": 0, "project": 0, "id": 0}

    def _is_exempt(self, text: str, match: re.Match[str], matcher: _Matcher) -> bool:
        found = match.group(0)
        if _key(found) in self._allowed:
            return True
        return (
            found.isdigit()
            and matcher.kind_of(match) == "project"
            and _in_iso_timestamp(text, match.start(), match.end())
        )

    def _starts_filipino_sentence(self, text: str, match: re.Match[str]) -> bool:
        found = match.group(0)
        return (
            found == found.capitalize()
            and found.casefold() in FILIPINO_SENTENCE_STARTS
            and self._finder.kind_of(match) == "person"
            and _SENTENCE_START.search(text, max(0, match.start() - 8), match.start()) is not None
        )

    def _mask(self, text: str) -> str:
        def replace(match: re.Match[str]) -> str:
            found = match.group(0)
            if self._is_exempt(text, match, self._matcher):
                return found
            kind = self._matcher.kind_of(match)
            key = _key(found)
            value = (kind, key)
            if value not in self._by_value:
                self._counts[kind] += 1
                token = f"[{kind} {self._counts[kind]}]"
                self._by_value[value] = token
                self._originals[token] = found
            return self._by_value[value]

        return self._matcher.sub(replace, text)

    def mask(self, text: str) -> Masked:
        """Mask one more text with this session's placeholders, for inputs with several text fields.

        A name seen before keeps its placeholder, so ``restore`` works across every field.
        """
        return Masked(self._mask(text))

    def restore(self, output: T) -> T:
        """``output`` with every issued placeholder replaced by its original name.

        Walks strings inside dataclasses, pydantic models, dicts, lists and tuples.
        Raises :class:`Unresolved`, and restores nothing, if any placeholder-shaped
        token is left that this session did not issue.
        """
        unresolved: list[tuple[str, str]] = []
        restored = self._restore_strings(output, unresolved)
        if unresolved:
            raise Unresolved(unresolved)
        return cast(T, restored)

    def restore_fields(self, output: T) -> tuple[T, list[str]]:
        """Restore every string it can. Returns the output and the paths of strings that held a placeholder this session did not issue.

        Those strings stay as written. A path looks like ``changes[2].text``.
        """
        unresolved: list[tuple[str, str]] = []
        restored = self._restore_strings(output, unresolved)
        return cast(T, restored), list(dict.fromkeys(path for path, _ in unresolved))

    def _restore_strings(self, output: object, unresolved: list[tuple[str, str]]) -> object:
        def restore_text(text: str, path: str) -> str:
            def back(match: re.Match[str]) -> str:
                token = f"[{match.group(1).lower()} {match.group(2)}]"
                if token in self._originals:
                    if match.group(1).lower() == "id" and self._options.id_restore == "[id]":
                        return "[id]"
                    return self._originals[token]
                unresolved.append((path, match.group(0)))
                return match.group(0)

            return _PLACEHOLDER.sub(back, text)

        return _map_strings(output, "", restore_text)

    def leaks(self, output: object, *, reply: bool = False) -> list[Leak]:
        """Every raw registry name, other than allowed ones, in ``output``'s strings.

        ``reply`` is for text a model wrote: a Filipino grammar word that starts a sentence there ("Ang offline ay
        locked") is no name, and neither is an ordinary word that only ``ordinary_projects`` or ``subjects`` hid. The
        masked input never showed the model that name, so it cannot be repeating it.
        """
        found: list[Leak] = []

        def check(text: str, path: str) -> str:
            found.extend(
                Leak(path, match.group(0))
                for match in self._finder.finditer(text)
                if not self._is_exempt(text, match, self._finder)
                and not (reply and (_key(match.group(0)) in self._finder.guesses or self._starts_filipino_sentence(text, match)))
            )
            return text

        _map_strings(output, "", check)
        return found


def pseudonymize(
    text: str, registry: Registry, allow: Iterable[str] = (), options: MaskOptions | str = NAMES
) -> tuple[Masked, Session]:
    """Replace registry names in ``text`` with placeholders; names in ``allow`` stay as written.

    ``options`` says what to hide and how IDs come back: a :class:`MaskOptions`, or the preset name
    ``"names"`` (the default) or ``"strict"``.
    Two casings of one name share one placeholder. Restore gives back the first casing seen.
    """
    session = Session(registry, allow, options)
    return Masked(session._mask(text)), session


def _join(path: str, name: str) -> str:
    return f"{path}.{name}" if path else name


def _map_strings(value: object, path: str, fn: Callable[[str, str], str]) -> object:
    """A copy of ``value`` with ``fn(text, path)`` applied to every string field."""
    if isinstance(value, str) and not isinstance(value, Enum):
        return fn(value, path)
    if isinstance(value, dict):
        return {k: _map_strings(v, _join(path, str(k)), fn) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        items = [_map_strings(v, f"{path}[{i}]", fn) for i, v in enumerate(value)]
        if isinstance(value, list):
            return items
        if hasattr(value, "_fields"):  # namedtuple
            return cast(Any, type(value))(*items)
        return tuple(items)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        changes = {
            f.name: _map_strings(getattr(value, f.name), _join(path, f.name), fn)
            for f in dataclasses.fields(value)
            if f.init
        }
        return dataclasses.replace(value, **changes)
    model_fields = getattr(type(value), "model_fields", None)
    if isinstance(model_fields, dict) and hasattr(value, "model_copy"):  # pydantic v2 model
        update = {name: _map_strings(getattr(value, name), _join(path, name), fn) for name in model_fields}
        return value.model_copy(update=update)
    return value


def mask_reply(session: Session, value: Any, key: str = "") -> Any:
    """A reply with every string masked. Identifier fields (`id`, `*_id`, `*_ids`, `telegram_key`) are kept as they are.

    Raises ValueError when a registry name occurs inside an identifier: such a reply cannot be masked.
    """
    if key == "id" or key.endswith(("_id", "_ids")) or key == "telegram_key":
        if session.leaks(value):
            raise ValueError("Client name occurs in an identifier")
        return value
    if isinstance(value, str):
        return session.mask(value).text
    if isinstance(value, list):
        return [mask_reply(session, item) for item in value]
    if isinstance(value, dict):
        return {name: mask_reply(session, item, name) for name, item in value.items()}
    return value
