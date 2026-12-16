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


def episode_coordinates(value: str) -> tuple[int | None, int | None]:
    """Read a single explicit coordinate from a video basename."""
    if has_multiple_episode_markers(value):
        return None, None
    match = re.search(r"(?i)(?<![a-z0-9])s(\d{1,3})[ ._-]*e(\d{1,4})(?!\d)", value)
    if not match:
        match = re.search(r"(?i)(?<!\d)(\d{1,2})x(\d{1,4})(?!\d)", value)
    return (int(match[1]), int(match[2])) if match else (None, None)
