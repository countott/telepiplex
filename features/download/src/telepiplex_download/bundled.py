"""Check download sidecars, deferring uncertain associations until identity resolution."""
from pathlib import PurePosixPath

from telepiplex_plugin_sdk.media_formats import TEXT_SUBTITLES
from telepiplex_plugin_sdk.sidecar_inspection import (
    MAX_BYTES, SubtitleInspectionError as InspectionError, annotate_tree, inspect_candidates,
)

from .cleanup import DownloadCleanupError


class SubtitleInspectionError(DownloadCleanupError):
    pass


async def inspect_for_cleanup(host, tree, plan, payload, check_cancelled, *, deferred=None):
    rejected = set(plan.rejected_paths)
    candidates = {node["path"] for node in tree if node["path"] in rejected
                  and PurePosixPath(node["path"]).suffix.lower() in TEXT_SUBTITLES
                  and type(node.get("size")) is int and 0 < node["size"] <= MAX_BYTES}
    if not candidates:
        return {}
    try:
        return await inspect_candidates(host, tree, plan.retained_video_paths, candidates, payload,
                                        check_cancelled, deferred if deferred is not None else set())
    except InspectionError as exc:
        raise SubtitleInspectionError(str(exc)) from exc
