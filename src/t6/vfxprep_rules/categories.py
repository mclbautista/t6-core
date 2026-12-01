"""Category rules: the task text decides a category and the Resolve marker colour.

Rules are checked in priority order (heaviest VFX work first). The first match is the primary
category and decides the colour; every matching category is kept in `matches`.
No text gives no category and Yellow. Text that matches no rule is Other, Cream.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

# (category, Resolve marker colour, pattern), in priority order.
RULES: tuple[tuple[str, str, re.Pattern[str]], ...] = tuple(
    (category, colour, re.compile(pattern))
    for category, colour, pattern in (
        ("CG", "Purple", r"\bcg\b|dove|bullet|banquet"),
        ("Body & creature", "Red", r"blood|vein|nails?|fangs?|eyes|tongue|zombie"),
        ("Pyro & light FX", "Fuchsia", r"muzzle|mizzle|fireworks?|sparks?|sparkle|smoke|\bfire\b"),
        ("Replacement", "Blue", r"replacement|chroma"),
        ("Comp", "Cyan", r"\bcomp\b|shadow"),
        ("Look", "Lavender", r"filter"),
        ("Stabilize", "Mint", r"stabili[sz]e"),
        ("Cleanup", "Green", r"clean ?up|remov|wire"),
    )
)
NO_TEXT_COLOUR = "Yellow"
OTHER_CATEGORY = "Other"
OTHER_COLOUR = "Cream"


@dataclass(frozen=True)
class Categorization:
    category: str | None
    colour: str
    matches: tuple[str, ...]


def categorize(text: str | None, rules: Sequence[Sequence[str]] | None = None) -> Categorization:
    """The primary category, its marker colour and every matching category in priority order.

    `rules` are the show profile's `category_rules` (`[category, colour, regular expression]`, in priority order); None takes the studio
    `RULES`, which are the profile's defaults. This is the one place a task text becomes a category."""
    if not text or not text.strip():
        return Categorization(None, NO_TEXT_COLOUR, ())
    lowered = text.lower()
    hits = [(category, colour) for category, colour, rx in (RULES if rules is None else rules) if re.search(rx, lowered)]
    if not hits:
        return Categorization(OTHER_CATEGORY, OTHER_COLOUR, ())
    return Categorization(hits[0][0], hits[0][1], tuple(category for category, _ in hits))
