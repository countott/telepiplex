"""Optional file-name evidence for the currently displayed Search page."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import PurePosixPath
import time

from telepiplex_plugin_sdk.media_files import video_role
from telepiplex_plugin_sdk.media_formats import VIDEO_EXTENSIONS

from .release_formats import ReleaseSpecs, merge_release_specs, parse_release_specs
from .release_identity import stable_release_id


_AUDIO_FIELDS = ("channels", "channel_layout", "channel_codec", "audio_codecs")


def _audio_fields(selected, fallback):
    # A file labelled AAC still agrees with an AAC5.1 title. Never combine
    # the channel count of one track with the codec of another.
    if (selected.audio_codecs == fallback.audio_codecs and len(selected.audio_codecs) == 1
            and not selected.channels and fallback.channels):
        selected = fallback
    return {field: getattr(selected, field) for field in _AUDIO_FIELDS}


def apply_file_specifications(specs: ReleaseSpecs, facts: dict | None) -> ReleaseSpecs:
    if not facts:
        return specs
    if "redirect_titles" in facts:
        # Display names from magnet redirects have the same precedence as
        # other same-hash names in the indexer response.
        for title in facts["redirect_titles"]:
            specs = merge_release_specs(specs, parse_release_specs(title))
        return specs
    result = replace(specs, **facts)
    if result.channels is None and specs.channels and result.audio_codecs:
        result = replace(result, **_audio_fields(result, specs))
    return result


def file_specifications(root: str, paths) -> dict:
    """Keep facts common to the main videos. Never combine separate tracks."""
    videos = []
    for path in paths:
        name = PurePosixPath(str(path).replace("\\", "/"))
        if name.suffix.casefold() in VIDEO_EXTENSIONS and video_role(name) == "main":
            videos.append(parse_release_specs(name.name))
    if not videos:
        return {}
    folder = parse_release_specs(root)
    facts = {}
    if all(video.upscaled for video in videos):
        facts["upscaled"] = True
    for field in ("resolution", "source_kind", "dynamic_range", "frame_rate", "bit_depth"):
        values = {getattr(video, field) for video in videos}
        if len(values) == 1:
            value = values.pop() or getattr(folder, field)
            if value:
                facts[field] = value
        else:
            # Conflicting or partial evidence cannot describe the entire season.
            facts[field] = () if field == "dynamic_range" else ""
    audio = {video.audio_label for video in videos}
    # Different codec names can describe the same layout and tier, e.g. DD
    # and DD+ with 5.1 channels. Mixed layouts have no season-wide label.
    if len(audio) > 1:
        facts.update(_audio_fields(ReleaseSpecs(), folder))
    elif videos[0].audio_label or folder.audio_label:
        selected = videos[0] if videos[0].audio_label else folder
        if videos[0].audio_codecs and not selected.channels:
            # Only allow a folder or title to supply channels if all episodes
            # have the same single codec.
            codecs = tuple(dict.fromkeys(codec for video in videos for codec in video.audio_codecs))
            selected = replace(selected, audio_codecs=codecs)
        facts.update(_audio_fields(selected, folder))
    return facts


class ReleaseEnrichment:
    """One operation's visible requests and completed results, keyed by stable ID."""

    def __init__(self, reader, refresh, *, timeout, slots, interval=1.25):
        self.reader = reader
        self.refresh = refresh
        self.timeout = timeout
        self.slots = slots
        self.interval = interval
        self.pending = {}
        self.completed = {}
        self._last_view = 0.0
        self._dirty = False
        self._publisher = None

    def observe(self, rows):
        # This projection already contains every completion received so far.
        self._last_view = time.monotonic()
        self._dirty = False
        visible = {stable_release_id(item): item for _, item, _ in rows}
        for key in self.pending.keys() - visible.keys():
            self.pending.pop(key).cancel()
        for key, item in visible.items():
            if key in self.pending or key in self.completed:
                continue
            if target := self.reader.target(item):
                self.pending[key] = asyncio.create_task(self._read(key, target))

    async def _read(self, key, target):
        try:
            # Queued rows receive the same network budget as the first rows.
            async with self.slots:
                async with asyncio.timeout(self.timeout):
                    result = await self.reader.read(target, self.timeout)
        except Exception:
            # Failure to obtain optional metadata never discards a download.
            result = {}
        if self.pending.get(key) is not asyncio.current_task():
            return
        del self.pending[key]
        self.completed[key] = result
        self._dirty = True
        if self._publisher is None or self._publisher.done():
            self._publisher = asyncio.create_task(self._publish())

    async def _publish(self):
        while self._dirty:
            delay = self._last_view + self.interval - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
                continue
            self._dirty = False
            await self.refresh()

    def cancel(self):
        for task in self.pending.values():
            task.cancel()
        self.pending.clear()
        self._dirty = False
        if self._publisher is not None and not self._publisher.done() and self._publisher is not asyncio.current_task():
            self._publisher.cancel()
        self._publisher = None
