"""Alerts as messages and how they are sent: to a Discord webhook as embeds and to a Microsoft Teams
Workflows webhook as an Adaptive Card. Whoever has a webhook's address can post to it, so no
address ever appears in what this module returns."""

from __future__ import annotations

import bisect
import http.client
import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, replace

from .. import __version__
from .i18n import tr

TIMEOUT = 15  # seconds on any one wait for the other side
BAD, WARN, GOOD, PLAIN = "bad", "warn", "good", "plain"
DISCORD_COLORS = {BAD: 0xCF3B3F, WARN: 0xE0951F, GOOD: 0x2F9E5A, PLAIN: 0x7C8289}
TEAMS_COLORS = {BAD: "Attention", WARN: "Warning", GOOD: "Good", PLAIN: "Default"}
# Discord takes 4096 characters in one embed's description and 6000 in all embeds of a message.
DISCORD_DESCRIPTION = 4096
DISCORD_TOTAL = 6000
TEAMS_SIZE = 27_000  # bytes; Teams takes 28 KB
MAX_LINK = 2000  # a longer address of the page is left out, so that the lines have room
# What Discord reads as formatting, a mention, a link or an emoji's name. A colon before a digit or
# a space, as in a time, is none of them.
MARKDOWN = re.compile(r"([\\*_~`|<>\[\]#@]|:(?=[^\s\d]))")
LIST = re.compile(r"^(\s*)(\d*)([-+.)])(?=\s)")  # a list marker at the start of a line


@dataclass(frozen=True)
class Line:
    name: str  # the account, shown in bold; empty when the line is about none
    text: str  # after the name, on the same line
    details: tuple[str, ...] = ()  # each on a line of its own under it


@dataclass(frozen=True)
class Group:
    """The lines under one title. All of it is plain text."""

    title: str
    tone: str
    lines: tuple[Line, ...]


def _units(text: str) -> int:
    """The length as both services count it, in UTF-16 code units."""
    return len(text.encode("utf-16-le")) // 2


def _short(url: str) -> str:
    return url if _units(url) <= MAX_LINK else ""


def _joined(lines: tuple[Line, ...], text: Callable[[Line], str]) -> str:
    """The lines one under the other, with an empty line after an account that takes several."""
    return "".join(("\n\n" if lines[i - 1].details else "\n") * bool(i) + text(line) for i, line in enumerate(lines))


def _fitting(groups: list[Group], lang: str, build: Callable[[list[Group]], dict], fits: Callable[[dict], bool]) -> dict:
    """The message with as many lines of each group as it can take, and how many are left out."""
    def first(counts: list[int]) -> dict:
        return build([g if len(g.lines) <= n else replace(g, lines=(
            *g.lines[:n], Line("", tr(lang, "and {count} more", count=len(g.lines) - n)))) for g, n in zip(groups, counts)])

    def most(low: int, high: int, counts: Callable[[int], list[int]]) -> int:
        """The largest number from low, which is taken to fit, to high whose message fits."""
        return low + bisect.bisect_left(range(low + 1, high + 1), True, key=lambda n: not fits(first(counts(n))))

    every = [len(g.lines) for g in groups]
    if fits(message := first(every)):
        return message
    same = most(0, max(every), lambda n: [n] * len(groups))
    counts = [min(same, n) for n in every]
    for i, n in enumerate(every):  # one group's long lines leave room for another's short ones
        counts[i] = most(counts[i], n, lambda n: [*counts[:i], n, *counts[i + 1:]])
    return first(counts)


def discord(groups: list[Group], url: str, lang: str) -> dict:
    """One embed for each group, the last with a link to the page when its address is known. The
    link is in the text: Discord refuses a whole message for an address it does not like in the
    embed's own field for one."""
    url = _short(url.replace(")", "%29"))

    def text(line: Line) -> str:
        name = f"**{MARKDOWN.sub(r'\\\1', line.name)}** " if line.name else ""
        details = (LIST.sub(r"\1\2\\\3", MARKDOWN.sub(r"\\\1", d)) for d in line.details)  # each starts a line
        return name + "\n".join((MARKDOWN.sub(r"\\\1", line.text), *details))

    def build(groups: list[Group]) -> dict:
        embeds = [{"title": g.title, "description": _joined(g.lines, text), "color": DISCORD_COLORS[g.tone]} for g in groups]
        if url:
            embeds[-1]["description"] += f"\n[{tr(lang, 'Open the page')}]({url})"
        return {"username": "quotalens", "allowed_mentions": {"parse": []}, "embeds": embeds}

    def fits(message: dict) -> bool:
        sizes = [_units(e["description"]) for e in message["embeds"]]
        return max(sizes) <= DISCORD_DESCRIPTION and sum(sizes) + sum(_units(e["title"]) for e in message["embeds"]) <= DISCORD_TOTAL

    return _fitting(groups, lang, build, fits)


def teams(groups: list[Group], url: str, lang: str) -> dict:
    """A card with the groups one under the other and a button to the page. The lines are text runs,
    which Teams shows as they are; a text block would read Markdown in an account's name."""
    url = _short(url)

    def blocks(lines: tuple[Line, ...]) -> list[dict]:
        out = []
        for i, line in enumerate(lines):
            runs = [{"type": "TextRun", "text": line.name + " ", "weight": "Bolder"}] if line.name else []
            spacing = "Medium" if i and lines[i - 1].details else "Small"  # a gap between one account's lines and the next
            out.append({"type": "RichTextBlock", "spacing": spacing, "inlines": [*runs, {"type": "TextRun", "text": line.text}]})
            out += [{"type": "RichTextBlock", "spacing": "None", "inlines": [{"type": "TextRun", "text": d}]} for d in line.details]
        return out

    def build(groups: list[Group]) -> dict:
        body: list[dict] = [{"type": "TextBlock", "text": "quotalens", "size": "Small", "isSubtle": True}]
        for g in groups:
            body.append({"type": "TextBlock", "text": g.title, "size": "Medium", "weight": "Bolder", "color": TEAMS_COLORS[g.tone], "wrap": True})
            body += blocks(g.lines)
        card = {"$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "type": "AdaptiveCard", "version": "1.4",
                "body": body, "msteams": {"width": "Full"}}
        if url:
            card["actions"] = [{"type": "Action.OpenUrl", "title": tr(lang, "Open the page"), "url": url}]
        return {"type": "message", "attachments": [
            {"contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": card}]}

    def fits(message: dict) -> bool:
        text = json.dumps(message, ensure_ascii=False)
        return max(len(text.encode()), 2 * _units(text)) <= TEAMS_SIZE

    return _fitting(groups, lang, build, fits)


MESSAGES = {"discord": discord, "teams": teams}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect is an error here: the message would go to an address nobody has set."""

    def redirect_request(self, *args, **kwargs) -> None:
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def post(webhook: str, message: dict) -> str:
    """Sends a message. Returns why that failed, empty when it was taken: a status or the kind of
    error only, since an error's own text can repeat the address."""
    try:
        # Discord refuses the standard library's own User-Agent.
        request = urllib.request.Request(webhook, data=json.dumps(message, ensure_ascii=False).encode(), method="POST",
                                         headers={"Content-Type": "application/json", "User-Agent": f"quotalens/{__version__}"})
        with _opener.open(request, timeout=TIMEOUT):
            return ""
    except urllib.error.HTTPError as e:
        e.close()
        return f"HTTP {e.code}"
    except urllib.error.URLError as e:
        return type(e.reason).__name__ if isinstance(e.reason, Exception) else "URLError"
    except (OSError, ValueError, http.client.HTTPException) as e:
        return type(e).__name__
