"""Link checks shared by Search, the Telegram Host and Download."""
from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit

from .magnet import magnet_info_hash


_SUBMISSION_MAGNET = re.compile(
    r"magnet:\?xt=urn:btih:(?:[A-Fa-f0-9]{40}|[A-Za-z2-7]{32})(?:&[^\r\n]*)?"
)
_PRIVATE_PARAMETER = re.compile(
    r"[?&#;][^=?&#;]*(?:pass[_-]?key|api[_-]?key|token|password|secret|auth[_-]?key|authorization|cookie)[^=?&#;]*=",
    re.I,
)


def submission_info_hash(link: str) -> str:
    """Require Download's wire format and a single unambiguous BTIH."""
    if not isinstance(link, str) or not _SUBMISSION_MAGNET.fullmatch(link):
        return ""
    return magnet_info_hash(link)


def release_details_url(value: object) -> str | None:
    """Only public detail links may enter operation details and Telegram buttons."""
    if not isinstance(value, str) or not value or len(value) > 2048 or re.search(r"[\s\\\x00-\x1f\x7f]", value):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None:
            return None
        if parsed.port == 0:
            return None
    except ValueError:
        return None
    # A detail page can embed a URL in a return parameter or a fragment.
    if _PRIVATE_PARAMETER.search(unquote(value)):
        return None
    return value
