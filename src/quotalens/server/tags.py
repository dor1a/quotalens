"""The tags' colors. A tag has the same one on every account and after a restart, as it comes from
the tag's text, and two tags share one only when there are more tags than colors."""

from __future__ import annotations

import zlib
from collections.abc import Iterable

COLORS = 10  # tag-1 to tag-10 in style.css


def colors(tags: Iterable[str]) -> dict[str, str]:
    """The class names for each of the tags on the page."""
    taken: dict[str, int] = {}
    for number, text in sorted((zlib.crc32(t.encode()), t) for t in set(tags)):
        free = set(range(COLORS)) - set(taken.values()) or set(range(COLORS))
        taken[text] = next(n % COLORS for n in range(number, number + COLORS) if n % COLORS in free)
    return {text: f"tag tag-{n + 1}" for text, n in taken.items()}
