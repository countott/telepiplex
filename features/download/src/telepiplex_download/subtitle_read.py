"""Bounded, read-only transport for independent verified subtitle transfers."""
from __future__ import annotations

import asyncio
import base64
from pathlib import PurePosixPath
import re
import secrets

from telepiplex_plugin_sdk import FeatureError
from telepiplex_plugin_sdk.storage_paths import normalize_115_directory

from telepiplex_plugin_sdk.media_formats import TEXT_SUBTITLES
from .subtitle_upload import CHUNK_BYTES, MAX_BYTES


def _identity(payload):
    path, file_id = payload.get("path"), payload.get("file_id")
    size, digest = payload.get("size"), payload.get("sha1")
    try:
        canonical = normalize_115_directory(path, allow_relative=False, allow_root=False)
    except ValueError:
        raise FeatureError("invalid_request", "invalid subtitle path") from None
    if (path != canonical or len(path) > 4096
            or PurePosixPath(path).suffix.casefold() not in TEXT_SUBTITLES
            or not isinstance(file_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", file_id)
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", digest)
            or type(size) is not int or not 0 < size <= MAX_BYTES):
        raise FeatureError("invalid_request", "invalid subtitle snapshot")
    return path, file_id, digest.lower(), size


class SubtitleReader:
    """Each multi-frame reply shares one verified GET. Never persist the body."""

    def __init__(self, client):
        self.client = client
        self._lock = asyncio.Lock()
        self._transfers = {}

    def _clear(self, token):
        entry = self._transfers.pop(token, None)
        if entry:
            entry[2].cancel()

    async def read(self, payload):
        index = payload.get("chunk_index") if isinstance(payload, dict) else None
        if type(index) is not int or index < 0:
            raise FeatureError("invalid_request", "invalid subtitle chunk index")
        async with self._lock:
            if index == 0:
                identity = _identity(payload)
                if len(self._transfers) >= 4:
                    raise FeatureError("capacity_exceeded", "too many active subtitle reads")
                try:
                    body = await asyncio.to_thread(self.client.read_subtitle, *identity)
                except Exception:
                    # Network exceptions may contain a signed URL.
                    raise FeatureError("subtitle_read_failed", "cannot verify subtitle content") from None
                token = secrets.token_urlsafe(18)
            else:
                token = payload.get("transfer_id")
                entry = self._transfers.get(token) if isinstance(token, str) else None
                if not entry or entry[0] != index:
                    raise FeatureError("invalid_request", "expired or unexpected subtitle chunk")
                _, body, timer = entry
            offset = index * CHUNK_BYTES
            chunk = body[offset:offset + CHUNK_BYTES]
            if offset + len(chunk) == len(body):
                self._clear(token)
            else:
                if index == 0:
                    timer = asyncio.get_running_loop().call_later(60, self._clear, token)
                self._transfers[token] = index + 1, body, timer
            return {"chunk_index": index, "transfer_id": token,
                    "chunk_base64": base64.b64encode(chunk).decode("ascii")}
