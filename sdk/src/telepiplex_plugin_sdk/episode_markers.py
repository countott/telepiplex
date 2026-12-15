"""Shared guard for consumers that can only process one episode per video."""

import re


_COORDINATE = re.compile(r"(?i)(?:S\d{1,3}[ ._-]*E|(?<!\d)\d{1,2}x)\d{1,4}")
_CONTINUATION = re.compile(
    r"(?i)[ ._]*(?:(?:[-~–—]|to)\s*E?|E)\d{1,4}(?![a-z0-9])"
)


def has_multiple_episode_markers(filename: str) -> bool:
    """Recognize repeated coordinates, episode chains and ranges in a basename."""
    first = _COORDINATE.search(filename)
    if first is None:
        return False
    return bool(
        _COORDINATE.search(filename, first.end())
        or _CONTINUATION.match(filename, first.end())
    )
