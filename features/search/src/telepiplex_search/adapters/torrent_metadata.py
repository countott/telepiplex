"""Read file names without submitting a download or trusting arbitrary release URLs."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from ipaddress import ip_network
import re
import tempfile
import threading
import time
from urllib.parse import urlsplit

import requests

from telepiplex_plugin_sdk.magnet import magnet_info_hash

from ..release_enrichment import file_specifications
from ..release_identity import alternate_titles, expected_info_hash


_MAX_BYTES = 8 * 1024 * 1024
_MAX_FILES = 4096
# Keep slow metadata sockets out of the executor used by indexers and downloads.
SPEC_CONCURRENCY = 4
_POOL = ThreadPoolExecutor(max_workers=SPEC_CONCURRENCY, thread_name_prefix="search-specs")


@dataclass(frozen=True, repr=False)
class MetadataTarget:
    proxy: str
    digest: str
    public: bool


def _proxy_url(base_url, url, indexer_id):
    """Only contact Prowlarr's own GET /{indexerId}/download endpoint."""
    if not url or not base_url or "\\" in url:
        return ""
    try:
        base = urlsplit(base_url)
        link = urlsplit(url)
        if (base.scheme not in {"http", "https"} or not base.hostname or link.username is not None
                or (link.scheme, link.hostname, link.port) != (base.scheme, base.hostname, base.port)):
            return ""
        path = base.path.rstrip("/") + "/"
        match = re.fullmatch(re.escape(path) + r"([1-9][0-9]*)/download", link.path)
        if not match or (indexer_id and str(indexer_id) != match[1]):
            return ""
    except ValueError:
        return ""
    return url


def _magnet_response(link):
    digest = magnet_info_hash(link)
    names = alternate_titles({"magnet_url": link}) if digest else ()
    return digest, None, names


def _read_proxy(url, deadline, cancelled):
    with requests.get(url, allow_redirects=False, stream=True,
                      timeout=max(0.1, deadline - time.monotonic())) as response:
        if 300 <= response.status_code < 400:
            # Never forward credentials or follow indexer-controlled redirects.
            return _magnet_response(response.headers.get("Location"))
        response.raise_for_status()
        if int(response.headers.get("Content-Length") or 0) > _MAX_BYTES:
            raise ValueError("metadata too large")
        payload = bytearray()
        for chunk in response.iter_content(64 * 1024):
            if cancelled.is_set() or time.monotonic() >= deadline:
                raise TimeoutError
            if len(payload) + len(chunk) > _MAX_BYTES:
                raise ValueError("metadata too large")
            payload.extend(chunk)
        if payload.startswith(b"magnet:?") and len(payload) <= 16 * 1024:
            return _magnet_response(payload.decode("utf-8").strip())
        if not payload.startswith(b"d"):
            return "", None, ()
    import libtorrent as lt
    info = lt.torrent_info(bytes(payload))
    if not info.info_hashes().has_v1():
        return "", None, ()
    return str(info.info_hashes().v1), info, ()


def _public_session():
    import libtorrent as lt

    session = lt.session({
        "enable_upnp": False, "enable_natpmp": False, "enable_lsd": False,
        "enable_incoming_tcp": False, "enable_incoming_utp": False,
        "listen_interfaces": "0.0.0.0:0", "enable_dht": True, "dht_read_only": True,
        "anonymous_mode": True, "ssrf_mitigation": True, "connections_limit": 32,
        "max_metadata_size": _MAX_BYTES,
    })
    blocked = lt.ip_filter()
    for cidr in ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
                 "172.16.0.0/12", "192.168.0.0/16", "224.0.0.0/3", "::/0"):
        network = ip_network(cidr)
        blocked.add_rule(str(network.network_address), str(network.broadcast_address), 1)
    session.set_ip_filter(blocked)
    return session


def _metadata_params(digest, directory):
    import libtorrent as lt

    # Never import trackers, web seeds, peer addresses or paths from a magnet.
    params = lt.parse_magnet_uri("magnet:?xt=urn:btih:" + digest)
    params.save_path = directory
    flags = lt.torrent_flags
    params.flags &= ~(flags.auto_managed | flags.paused)
    params.flags |= (flags.upload_mode | flags.default_dont_download | flags.disable_lsd
                     | flags.disable_pex | flags.override_trackers | flags.override_web_seeds)
    return params


class TorrentMetadataReader:
    def __init__(self, config):
        self.base_url = str(config.get("base_url") or "").strip()
        self.public_metadata = config.get("public_magnet_metadata", False) is True
        self._lock = threading.Lock()
        self._session = None
        self._active = 0

    def target(self, item):
        if str(item.get("protocol") or "").lower() != "torrent":
            return None
        public = self.public_metadata and item.get("_public_indexer") is True
        digest = expected_info_hash(item)
        proxy = _proxy_url(self.base_url, item.get("_torrent_url") or item.get("download_url") or "",
                           item.get("indexer_id"))
        if proxy or (public and digest):
            return MetadataTarget(proxy, digest, public)
        return None

    async def read(self, target, timeout):
        cancelled = threading.Event()
        try:
            return await asyncio.get_running_loop().run_in_executor(
                _POOL, self._read, target, time.monotonic() + timeout, cancelled,
            )
        finally:
            cancelled.set()

    def _read(self, target, deadline, cancelled):
        digest = target.digest
        info = None
        names = ()
        if cancelled.is_set() or time.monotonic() >= deadline:
            return {}
        if target.proxy:
            actual, info, names = _read_proxy(target.proxy, deadline, cancelled)
            if digest and actual and digest != actual:
                return {}
            digest = digest or actual
        if info is None and target.public and digest and not cancelled.is_set() and time.monotonic() < deadline:
            info = self._read_magnet(digest, deadline, cancelled)
        if info is None or cancelled.is_set() or not 0 < info.num_files() <= _MAX_FILES:
            return {"redirect_titles": names} if names else {}
        files = info.files()
        return file_specifications(info.name(), (files.file_path(i) for i in range(info.num_files())))

    @contextmanager
    def _borrow_session(self):
        # Overlapping public lookups in one search share a single DHT bootstrap.
        with self._lock:
            if self._session is None:
                self._session = _public_session()
            self._active += 1
            session = self._session
        try:
            yield session
        finally:
            with self._lock:
                self._active -= 1
                if not self._active:
                    self._session = None

    def _read_magnet(self, digest, deadline, cancelled):
        with self._borrow_session() as session, tempfile.TemporaryDirectory() as directory:
            handle = session.add_torrent(_metadata_params(digest, directory))
            try:
                while time.monotonic() < deadline and not cancelled.wait(0.2):
                    if handle.status().has_metadata:
                        info = handle.torrent_file()
                        if info is not None and str(info.info_hashes().v1) == digest and not info.priv():
                            return info
                        break
            finally:
                session.remove_torrent(handle)
        return None
