"""Private, provider-attributed edition observations for a single work."""

from __future__ import annotations

from copy import deepcopy


def merge_edition_options(*groups) -> list[dict]:
    """Deduplicate identical observations without joining independent tags."""
    result = []
    for group in groups:
        for row in group or ():
            if isinstance(row, dict) and row.get("tags") and row not in result:
                result.append(deepcopy(row))
    return result
