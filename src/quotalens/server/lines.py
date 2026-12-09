"""The colors of the graph's lines, made here instead of picked by hand, so that there are enough for
many accounts. Each next color is the one furthest from those before it (in OKLab, where distance
is close to how different two colors look), so the first ones stay the same however many there are.
Dark mode has the same hues, lighter. The page gets them as classes added to style.css, as the
Content-Security-Policy refuses style attributes."""

from __future__ import annotations

import functools
import itertools
import math

COLORS = 48  # line-1 to line-48; an account after that is gray
LIGHT = (0.47, 0.58, 0.69)  # the lightness steps on a light panel
DARK = (0.62, 0.73, 0.84)  # and on a dark one
CHROMA = 0.22  # as strong as the screen can show at that hue and lightness, at most this
FIRST = (1, 250)  # a middle blue, as the hand picked colors began
HUES = range(0, 360, 5)


def _rgb(lightness: float, chroma: float, hue: float) -> tuple[float, float, float]:
    """Linear sRGB of an OKLCH color, outside 0 to 1 when the screen cannot show it."""
    a, b = chroma * math.cos(math.radians(hue)), chroma * math.sin(math.radians(hue))
    l = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3
    m = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3
    s = (lightness - 0.0894841775 * a - 1.2914855480 * b) ** 3
    return (4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
            -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
            -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s)


def _shown(rgb: tuple[float, float, float]) -> bool:
    return all(-1e-6 <= v <= 1 + 1e-6 for v in rgb)


@functools.cache
def _chroma(lightness: float, hue: float) -> float:
    """The most chroma up to CHROMA that the screen shows at this lightness and hue."""
    if _shown(_rgb(lightness, CHROMA, hue)):
        return CHROMA
    low, high = 0.0, CHROMA
    for _ in range(30):
        middle = (low + high) / 2
        low, high = (middle, high) if _shown(_rgb(lightness, middle, hue)) else (low, middle)
    return low


def _lab(step: int, hue: float) -> tuple[float, float, float]:
    lightness = LIGHT[step]
    chroma = _chroma(lightness, hue)
    return lightness, chroma * math.cos(math.radians(hue)), chroma * math.sin(math.radians(hue))


@functools.cache
def picks() -> list[tuple[int, int]]:
    """COLORS (lightness step, hue) pairs, each the furthest on a light panel from those before."""
    chosen = [FIRST]
    places = {FIRST: _lab(*FIRST)}
    candidates = {(step, hue): _lab(step, hue) for step, hue in itertools.product(range(len(LIGHT)), HUES)}
    while len(chosen) < COLORS:
        # max keeps the first of equals, and the candidates' order is fixed, so this is the same every time.
        best = max((c for c in candidates if c not in places), key=lambda c: min(math.dist(candidates[c], places[p]) for p in chosen))
        chosen.append(best)
        places[best] = candidates[best]
    return chosen


def _hex(lightness: float, hue: float) -> str:
    def encoded(v: float) -> int:
        v = min(1.0, max(0.0, v))
        return round(255 * (12.92 * v if v <= 0.0031308 else 1.055 * v ** (1 / 2.4) - 0.055))
    return "#" + "".join(f"{encoded(v):02x}" for v in _rgb(lightness, _chroma(lightness, hue), hue))


def colors(dark: bool = False) -> list[str]:
    steps = DARK if dark else LIGHT
    return [_hex(steps[step], hue) for step, hue in picks()]


@functools.cache
def css() -> str:
    """The line-N classes for light and dark, in the same three places as style.css's own colors."""
    def rules(scope: str, dark: bool) -> str:
        return "".join(f"{scope}.line-{n} {{ --color: {c}; }}\n" for n, c in enumerate(colors(dark), 1))

    return ("\n/* The lines' colors, made by lines.py. */\n" + rules("", False)
            + "@media (prefers-color-scheme: dark) {\n" + rules(':root:not([data-mode="light"]) ', True) + "}\n"
            + rules(':root[data-mode="dark"] ', True))
