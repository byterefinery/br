"""Pattern-driven expansion of user message text.

This module is the *mechanism*; it holds no domain knowledge about skills or
files. A `Expander` is built from a map of `Expansion` entries — each a
compiled regex plus an async handler — and expands text by finding every
registered pattern's matches in one pass and replacing each match with what
its handler returns. This lets the harness (or any caller) declare *what* to
call for a pattern (`/skill:NAME args`, `@PATH`, ...) without the expansion
engine knowing about any of them.

Design notes:

- **A map, not hardcoded logic.** Patterns and their handlers are data
  (`Expansion`); adding a new pattern is one entry, no engine changes.
- **Self-contained patterns.** A match defines exactly the text it replaces;
  everything a pattern needs (an invocation's arguments, say) is captured by
  its regex, so patterns never eat — or leave behind — surrounding text.
- **Multiple patterns per message.** All patterns are scanned over the whole
  text; matches are sorted by position and applied left-to-right. A match
  that starts inside an already-consumed region is skipped, so patterns
  never fight over the same characters.
- **No recursion.** Handler output is never re-scanned, so a `<skill>` block
  that happens to contain `@something` is not expanded again.
- **User messages only, never in place.** `expand_message` returns a *new*
  message with the patterns expanded when its role is `user`; every other role
  is returned unchanged. The input message is never mutated.
"""

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

__all__ = [
    "Expander",
    "Expansion",
    "ExpansionHandler",
]

ExpansionHandler = Callable[[re.Match[str]], Awaitable[str]]


@dataclass(frozen=True)
class Expansion:
    """One registered expansion: a pattern plus the handler that replaces it.

    `name` identifies the expansion (useful in diagnostics); `pattern` is a
    compiled regex; `expand` is called with each non-overlapping match and
    returns the replacement text. Returning the matched text unchanged leaves
    the occurrence as-is (e.g. an unknown skill name or a missing file).
    """

    name: str
    pattern: re.Pattern[str]
    expand: ExpansionHandler


class Expander:
    """Expands registered pattern occurrences in text and in user messages.

    Holds the map of `Expansion` entries given at construction (registration
    order breaks ties between patterns matching at the same position) and
    applies it via `expand_text` (raw text) or `expand_message` (an OpenAI
    message dict, expanded in place, user role only).
    """

    def __init__(self, expansions: list[Expansion]) -> None:
        """Create an expander from `expansions` (registration order breaks ties)."""
        self.expansions = expansions

    def _find_matches(self, text: str) -> list[tuple[re.Match[str], Expansion]]:
        """Collect the non-overlapping matches of every pattern, in order.

        Runs each pattern's `finditer` over `text`, sorts all matches by
        start position (registration order breaks ties), then keeps a match
        only when it starts at or after the end of the previously kept match
        — so a match beginning inside an already-consumed region is dropped.
        """
        candidates: list[tuple[int, int, re.Match[str], Expansion]] = []

        for index, expansion in enumerate(self.expansions):
            for match in expansion.pattern.finditer(text):
                candidates.append((match.start(), index, match, expansion))

        candidates.sort(key=lambda candidate: (candidate[0], candidate[1]))

        kept: list[tuple[re.Match[str], Expansion]] = []
        pos = 0

        for _start, _index, match, expansion in candidates:
            if match.start() < pos:
                continue

            kept.append((match, expansion))
            pos = match.end()

        return kept

    async def expand_text(self, text: str) -> str:
        """Expand every registered pattern occurrence in `text`.

        Returns `text` unchanged when no pattern matches; otherwise the text
        with each surviving (non-overlapping) match replaced by its handler's
        return value. Handler output is not re-scanned.
        """
        kept = self._find_matches(text)

        if not kept:
            return text

        parts: list[str] = []
        pos = 0

        for match, expansion in kept:
            parts.append(text[pos : match.start()])
            parts.append(await expansion.expand(match))
            pos = match.end()

        parts.append(text[pos:])
        return "".join(parts)

    async def expand_message(self, message: dict[str, Any]) -> dict[str, Any]:
        """Return a new message with the patterns expanded in its user content.

        Only messages with the role ``user`` are expanded; any other role is
        returned unchanged. The input message is never mutated: a user message
        comes back as a new dict whose content is expanded (plain string
        content, or the text parts of an OpenAI content-part list), while any
        other message is returned as-is.
        """
        if message.get("role") != "user":
            return message

        content = message.get("content")

        if isinstance(content, str):
            return {**message, "content": await self.expand_text(content)}

        if isinstance(content, list):
            parts: list[Any] = []

            for part in content:
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                    parts.append({**part, "text": await self.expand_text(part["text"])})
                else:
                    parts.append(part)

            return {**message, "content": parts}

        return message
