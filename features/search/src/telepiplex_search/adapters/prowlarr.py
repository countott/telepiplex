# -*- coding: utf-8 -*-

"""Prowlarr adapter owned by the search Feature."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime
import hashlib
from html import unescape
import re
from time import monotonic
from urllib.parse import quote, urljoin, urlparse

import requests

from telepiplex_plugin_sdk.magnet import magnet_info_hash
from telepiplex_plugin_sdk.release_links import submission_info_hash

from ..context import runtime_context
from ..release_identity import alternate_titles, expected_info_hash


DEFAULT_PROWLARR_SEARCH_TIMEOUT = 200
DEFAULT_PROWLARR_INDEXER_TIMEOUT = 75
PROWLARR_STATUS_TIMEOUT = 15
# The optional block list must not hold up a search on an older server.
INDEXER_STATUS_BUDGET = 1.5
MAX_TORRENT_DOWNLOAD_REDIRECTS = 3


class ProwlarrConfigError(Exception):
    """Raised when search or Prowlarr config is missing."""


class ProwlarrRequestError(Exception):
    """Raised when Prowlarr cannot be reached or returns invalid data."""

    def __init__(
        self,
        message: str,
        *,
        kind: str = "request_failed",
        http_status: int = 0,
        retryable: bool = False,
    ):
        self.kind = str(kind or "request_failed")
        self.http_status = int(http_status or 0)
        self.retryable = bool(retryable)
        super().__init__(str(message or "Prowlarr 请求失败"))

    def as_dict(self) -> dict:
        return {
            "kind": self.kind,
            "http_status": self.http_status,
            "message": str(self),
            "retryable": self.retryable,
        }


MAGNET_IN_TEXT_PATTERN = re.compile(
    r"magnet:\?(?:(?!magnet:\?)[^\s\"'<>])+",
    re.IGNORECASE,
)


def _get_prowlarr_config():
    search_config = runtime_context.config.get("search") or {}
    prowlarr_config = search_config.get("prowlarr") or {}
    base_url = str(prowlarr_config.get("base_url") or "").strip()
    api_key = str(prowlarr_config.get("api_key") or "").strip()
    if not base_url or not api_key:
        raise ProwlarrConfigError("search.prowlarr.base_url 或 api_key 未配置")

    return prowlarr_config, base_url.rstrip("/"), api_key


def _search_timeout(prowlarr_config: dict):
    try:
        timeout = float(prowlarr_config.get("timeout", DEFAULT_PROWLARR_SEARCH_TIMEOUT))
    except (TypeError, ValueError):
        timeout = DEFAULT_PROWLARR_SEARCH_TIMEOUT
    return max(timeout, 1)


def _status_timeout(prowlarr_config: dict):
    try:
        timeout = float(prowlarr_config.get("status_timeout", PROWLARR_STATUS_TIMEOUT))
    except (TypeError, ValueError):
        timeout = PROWLARR_STATUS_TIMEOUT
    return max(1, min(timeout, 300))


def _indexer_timeout(prowlarr_config: dict):
    try:
        timeout = float(
            prowlarr_config.get(
                "indexer_timeout",
                DEFAULT_PROWLARR_INDEXER_TIMEOUT,
            )
        )
    except (TypeError, ValueError):
        timeout = DEFAULT_PROWLARR_INDEXER_TIMEOUT
    return max(1, timeout)


def _indexer_ids(raw_ids) -> list[int]:
    values = raw_ids if isinstance(raw_ids, (list, tuple, set)) else str(raw_ids or "").split(",")
    ids = []
    for value in values:
        try:
            ids.append(int(str(value).strip()))
        except ValueError:
            continue
    return list(dict.fromkeys(ids))


def _warn(message: str):
    logger = runtime_context.logger
    warning = (
        getattr(logger, "warning", None)
        or getattr(logger, "warn", None)
        if logger is not None
        else None
    )
    if warning is not None:
        warning(message)


def _normalize_info_hash(info_hash: str) -> str:
    info_hash = str(info_hash or "").strip()
    if re.fullmatch(r"[a-fA-F0-9]{40}", info_hash) or re.fullmatch(r"[a-zA-Z2-7]{32}", info_hash):
        return info_hash.upper()
    return ""


def _build_magnet_url(info_hash: str, display_name: str = "") -> str:
    magnet = f"magnet:?xt=urn:btih:{_normalize_info_hash(info_hash)}"
    if display_name:
        magnet += f"&dn={quote(str(display_name), safe='')}"
    return magnet


def _magnet_from_item_fields(item: dict) -> str:
    magnet_url = str(item.get("magnetUrl") or item.get("magnet_url") or item.get("magnet") or "").strip()
    if submission_info_hash(magnet_url):
        return magnet_url

    info_hash = _normalize_info_hash(item.get("infoHash") or item.get("info_hash") or "")
    if info_hash:
        return _build_magnet_url(info_hash, item.get("title") or "")

    return ""


def _normalize_result(item):
    magnet_url = _magnet_from_item_fields(item)
    download_url = magnet_url or item.get("downloadUrl") or item.get("download_url") or ""
    result = {
        "title": item.get("title") or "",
        "download_url": download_url,
        "magnet_url": magnet_url,
        "size": item.get("size") or 0,
        "seeders": item.get("seeders"),
        "leechers": item.get("leechers"),
        "grabs": item.get("grabs"),
        "files": item.get("files"),
        "age_minutes": item.get("ageMinutes"),
        "sort_title": item.get("sortTitle") or item.get("sort_title") or item.get("title") or "",
        "categories": item.get("categories") or [],
        "indexer_id": item.get("indexerId"),
        "guid": item.get("guid") or "",
        "indexer": item.get("indexer") or item.get("indexerName") or "",
        "publish_date": item.get("publishDate") or item.get("publish_date") or "",
        "protocol": item.get("protocol") or "",
        "info_url": item.get("guidUrl") or item.get("infoUrl") or item.get("info_url") or "",
    }
    # An infoHash-derived link uses the short indexer title. Retain any
    # fuller name on the original downloadUrl without changing submission.
    extra = [name for name in alternate_titles(item, link=download_url) if name != result["sort_title"]]
    if extra:
        result["_spec_titles"] = extra
    # Submission still uses the original magnet. A separate Prowlarr link
    # may also provide the file inventory for that same release.
    proxy = item.get("downloadUrl") or item.get("download_url") or item.get("magnetUrl")
    if isinstance(proxy, str) and proxy.startswith(("http://", "https://")) and proxy != download_url:
        result["_torrent_url"] = proxy
    return result


def search_prowlarr(
    query: str,
    media_type: str | None = "movie",
    *,
    indexer_ids=None,
    timeout: float | None = None,
) -> list[dict]:
    prowlarr_config, base_url, api_key = _get_prowlarr_config()
    categories = prowlarr_config.get("categories") or {}
    normalized_media_type = str(media_type or "").strip().casefold()
    category_key = (
        "tv"
        if normalized_media_type in {"series", "tv"}
        else "movie"
        if normalized_media_type == "movie"
        else normalized_media_type
    )
    default_category = (
        2000 if normalized_media_type == "movie" else 5000
    )
    category = categories.get(category_key)
    if category is None:
        category = categories.get(normalized_media_type, default_category)

    if indexer_ids is None:
        indexer_ids = prowlarr_config.get("indexer_ids") or "-2"
    selected_indexers = [str(value) for value in _indexer_ids(indexer_ids)]
    if not selected_indexers:
        return []
    params = {
        "query": query,
        # requests encodes a list as repeated indexerIds parameters.
        "indexerIds": selected_indexers[0] if len(selected_indexers) == 1 else selected_indexers,
        "categories": category,
        "type": "search",
    }
    # An explicit None is an unrestricted raw search. Ordinary searches retain
    # their configured movie/series categories.
    if media_type is None:
        params.pop("categories")
    url = f"{base_url}/api/v1/search"
    headers = {"X-Api-Key": api_key}
    request_timeout = (
        _search_timeout(prowlarr_config)
        if timeout is None
        else max(1, float(timeout))
    )

    try:
        response = requests.get(
            url,
            headers=headers,
            params=params,
            timeout=request_timeout,
        )
        response.raise_for_status()
    except requests.exceptions.Timeout as e:
        raise ProwlarrRequestError(
            f"Prowlarr 查询超时（已等待 {int(request_timeout)} 秒）。"
            "部分索引器可能响应过慢，请检查 Prowlarr 索引器日志。",
            kind="timeout",
            retryable=True,
        ) from e
    except requests.HTTPError as e:
        status = int(getattr(getattr(e, "response", None), "status_code", 0) or 0)
        kind = (
            "authentication_failed"
            if status in {401, 403}
            else "rate_limited"
            if status == 429
            else "server_error"
            if status >= 500
            else "http_error"
        )
        raise ProwlarrRequestError(
            f"Prowlarr HTTP 请求失败（{status or '未知状态'}）：{e}",
            kind=kind,
            http_status=status,
            retryable=status == 429 or status >= 500,
        ) from e
    except requests.ConnectionError as e:
        raise ProwlarrRequestError(
            f"Prowlarr 连接失败：{e}",
            kind="connection_failed",
            retryable=True,
        ) from e
    except requests.RequestException as e:
        raise ProwlarrRequestError(
            f"Prowlarr 请求失败：{e}",
            kind="request_failed",
        ) from e

    try:
        data = response.json()
    except (TypeError, ValueError) as e:
        raise ProwlarrRequestError(
            f"Prowlarr 返回的 JSON 无法解析：{e}",
            kind="invalid_response",
        ) from e

    if not isinstance(data, list):
        raise ProwlarrRequestError(
            "Prowlarr 返回数据格式异常",
            kind="invalid_response",
        )

    return [_normalize_result(item) for item in data if isinstance(item, dict)]


def search_prowlarr_indexer(
    query: str,
    media_type: str,
    indexer_id: int,
) -> list[dict]:
    prowlarr_config, _, _ = _get_prowlarr_config()
    return search_prowlarr(
        query,
        media_type,
        indexer_ids=str(int(indexer_id)),
        timeout=_indexer_timeout(prowlarr_config),
    )


def _prowlarr_get_json(path: str, timeout: float | None = None):
    prowlarr_config, base_url, api_key = _get_prowlarr_config()
    response = requests.get(
        f"{base_url}{path}",
        headers={"X-Api-Key": api_key},
        timeout=timeout if timeout is not None else _status_timeout(prowlarr_config),
    )
    response.raise_for_status()
    return response.json()


def list_prowlarr_indexers() -> list[dict]:
    prowlarr_config, _, _ = _get_prowlarr_config()
    selected_ids = set(_indexer_ids(prowlarr_config.get("indexer_ids") or "-2"))
    data = _prowlarr_get_json(
        "/api/v1/indexer",
        timeout=_status_timeout(prowlarr_config),
    )
    if not isinstance(data, list):
        raise ProwlarrRequestError(
            "Prowlarr Indexer 列表格式异常",
            kind="invalid_response",
        )

    indexers = []
    invalid_rows = False
    for item in data:
        if not isinstance(item, dict):
            invalid_rows = True
            continue
        if not item.get("enable", True) or item.get("supportsSearch") is False:
            continue
        try:
            indexer_id = int(item.get("id"))
        except (TypeError, ValueError):
            invalid_rows = True
            continue
        name = str(item.get("name") or "").strip()
        if indexer_id <= 0 or not name:
            invalid_rows = True
            continue
        if indexer_id not in selected_ids:
            # Prowlarr's protocol selectors apply to both /s and /pr. Older
            # indexer responses omit protocol, so retain them for wildcards.
            protocol = str(item.get("protocol") or "").casefold()
            if not (
                (-2 in selected_ids and protocol in {"", "torrent"})
                or (-1 in selected_ids and protocol in {"", "usenet"})
            ):
                continue
        indexer = {"id": indexer_id, "name": name}
        if str(item.get("privacy") or "").casefold() == "public":
            indexer["public"] = True
        indexers.append(indexer)
    if invalid_rows and not indexers:
        raise ProwlarrRequestError("Prowlarr 站点列表格式异常", kind="invalid_response")
    return indexers


def blocked_prowlarr_indexer_ids() -> set[int]:
    """Read Prowlarr's temporary blocks without testing individual sites."""
    config, _, _ = _get_prowlarr_config()
    rows = _prowlarr_get_json(
        "/api/v1/indexerstatus", timeout=min(_status_timeout(config), INDEXER_STATUS_BUDGET),
    )
    if not isinstance(rows, list):
        raise ProwlarrRequestError("Prowlarr 站点状态格式异常", kind="invalid_response")
    now = datetime.now(UTC)
    blocked = set()
    for row in rows:
        if not isinstance(row, dict) or "indexerId" not in row or "disabledTill" not in row:
            raise ProwlarrRequestError("Prowlarr 站点状态格式异常", kind="invalid_response")
        if row["disabledTill"] is None:
            continue
        try:
            until = datetime.fromisoformat(row["disabledTill"])
            if until.tzinfo is None:
                until = until.replace(tzinfo=UTC)
            if until > now:
                blocked.add(int(row["indexerId"]))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ProwlarrRequestError("Prowlarr 站点状态格式异常", kind="invalid_response") from exc
    return blocked


def get_prowlarr_indexer_summary(results: list[dict] | None = None) -> dict:
    """Aggregate fallback has no per-site outcomes. Do not recheck /indexer or infer them from /health."""
    result_sources = Counter()
    for item in results or []:
        indexer = str((item or {}).get("indexer") or "未知").strip() or "未知"
        result_sources[indexer] += 1

    return {
        "enabled_indexers": [],
        "result_sources": dict(result_sources),
        "down_indexers": [],
        "error": "",
    }


def _read_bencoded_bytes(data: bytes, pos: int) -> tuple[memoryview, int]:
    colon = data.find(b":", pos)
    if colon == -1:
        raise ValueError("invalid bencode string")
    length_text = data[pos:colon]
    if not length_text.isdigit() or (len(length_text) > 1 and length_text.startswith(b"0")):
        raise ValueError("invalid bencode string length")
    start = colon + 1
    end = start + int(length_text)
    if end > len(data):
        raise ValueError("truncated bencode string")
    # The pieces field alone can span megabytes. Keep a view of the wire bytes.
    return memoryview(data)[start:end], end


def _skip_bencoded_value(data: bytes, pos: int, *, names=None) -> int:
    token = data[pos:pos + 1]
    if token == b"i":
        end = data.find(b"e", pos)
        if end == -1 or not re.fullmatch(rb"0|-?[1-9][0-9]*", data[pos + 1:end]):
            raise ValueError("invalid bencode integer")
        return end + 1
    if token in (b"l", b"d"):
        pos += 1
        while pos < len(data) and data[pos:pos + 1] != b"e":
            if token == b"d":
                key, pos = _read_bencoded_bytes(data, pos)
                # Only collect direct children of info, never nested file names.
                if names is not None and key in (b"name", b"name.utf-8") and data[pos:pos + 1].isdigit():
                    names[bytes(key)], pos = _read_bencoded_bytes(data, pos)
                    continue
            pos = _skip_bencoded_value(data, pos)
        if pos >= len(data):
            raise ValueError("unterminated bencode container")
        return pos + 1
    if token.isdigit():
        _, pos = _read_bencoded_bytes(data, pos)
        return pos
    raise ValueError("unknown bencode value")


def magnet_from_torrent_bytes(torrent_data: bytes, display_name: str = "") -> str:
    """Read the original info dictionary once, without decoding the file tree."""
    if torrent_data[:1] != b"d":
        raise ValueError("torrent metadata must be a bencoded dict")
    info_data = None
    names = {}
    pos = 1
    while pos < len(torrent_data) and torrent_data[pos:pos + 1] != b"e":
        key, pos = _read_bencoded_bytes(torrent_data, pos)
        if key != b"info":
            pos = _skip_bencoded_value(torrent_data, pos)
            continue
        if info_data is not None or torrent_data[pos:pos + 1] != b"d":
            raise ValueError("torrent must contain one info dict")
        start = pos
        pos = _skip_bencoded_value(torrent_data, start, names=names)
        info_data = memoryview(torrent_data)[start:pos]
    if info_data is None or torrent_data[pos:] != b"e":
        raise ValueError("missing info dict or invalid torrent boundary")

    raw_name = names.get(b"name.utf-8") or names.get(b"name")
    torrent_name = bytes(raw_name).decode("utf-8", errors="replace") if raw_name else ""
    info_hash = hashlib.sha1(info_data).hexdigest().upper()
    return _build_magnet_url(info_hash, torrent_name or display_name)


def _extract_magnet_from_text(text: str, *, expected: str = "") -> str:
    # Distinguish resources by BTIH, including links with reordered or encoded
    # parameters. Only submit an original link that Download can accept.
    first_digest = ""
    candidate = ""
    for match in MAGNET_IN_TEXT_PATTERN.finditer(unescape(text or "")):
        magnet = match.group(0).rstrip(").,;")
        digest = magnet_info_hash(magnet)
        if not digest or (expected and digest != expected):
            continue
        if first_digest and first_digest != digest:
            raise ProwlarrRequestError(
                "无法从多条磁力链接中确认所选片源。", kind="ambiguous_magnet",
            )
        first_digest = digest
        if not candidate and submission_info_hash(magnet):
            if expected:
                return magnet
            candidate = magnet
    return candidate


def _response_text(response) -> str:
    text = getattr(response, "text", "")
    if text:
        return text

    content = getattr(response, "content", b"")
    if isinstance(content, bytes):
        return content.decode("utf-8", errors="ignore")
    return str(content or "")


def _fetch_magnet(link: str, item: dict, deadline: float) -> str:
    current_link = str(link or "").strip()
    for redirect_count in range(MAX_TORRENT_DOWNLOAD_REDIRECTS + 1):
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("torrent resolution timed out")
        response = requests.get(
            current_link,
            timeout=remaining,
            allow_redirects=False,
        )
        try:
            status_code = int(
                getattr(response, "status_code", 200) or 200
            )
        except (TypeError, ValueError):
            status_code = 200

        location = str(
            (getattr(response, "headers", {}) or {}).get("Location", "")
            or ""
        ).strip()
        if 300 <= status_code < 400:
            if submission_info_hash(location):
                return location
            if (
                not location
                or redirect_count >= MAX_TORRENT_DOWNLOAD_REDIRECTS
            ):
                raise ValueError("torrent download redirect is invalid")
            next_link = urljoin(current_link, location)
            parsed = urlparse(next_link)
            if (
                parsed.scheme.casefold() not in {"http", "https"}
                or not parsed.hostname
            ):
                raise ValueError(
                    "torrent download redirect target is unsupported"
                )
            current_link = next_link
            continue

        response.raise_for_status()
        content = getattr(response, "content", b"")
        # A .torrent can contain unrelated magnets in comments or file names.
        # Never interpret a bencoded response (even a damaged one) as a page.
        if isinstance(content, bytes) and content[:1] == b"d" and content[1:2].isdigit():
            return magnet_from_torrent_bytes(content, item.get("title") or "")
        magnet_url = _extract_magnet_from_text(_response_text(response), expected=expected_info_hash(item))
        if magnet_url:
            return magnet_url
        raise ValueError("torrent download contains no magnet or torrent")
    raise ValueError("torrent download redirect limit exceeded")


def resolve_prowlarr_download_url(item: dict, timeout=None) -> str:
    magnet_url = _magnet_from_item_fields(item)
    if magnet_url:
        return magnet_url

    link = str(item.get("download_url") or item.get("downloadUrl") or "").strip()
    if submission_info_hash(link):
        return link

    if not link or link.lower().startswith("magnet:"):
        return ""

    protocol = str(item.get("protocol") or "").lower()
    if protocol != "torrent":
        return link

    if timeout is None:
        timeout = _search_timeout(((runtime_context.config.get("search") or {}).get("prowlarr") or {}))

    deadline = monotonic() + float(timeout)
    info_url = item.get("info_url") or item.get("guidUrl") or item.get("guid_url") or item.get("infoUrl")
    sources = [link]
    if info_url and info_url != link:
        sources.append(info_url)
    failures = []
    for source in sources:
        try:
            return _fetch_magnet(source, item, deadline)
        except ProwlarrRequestError:
            # A second page cannot disambiguate a result with no trusted BTIH.
            raise
        except (TimeoutError, requests.Timeout):
            failures.append("timeout")
        except Exception as exc:
            # Request exceptions may contain the complete private tracker URL.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            failures.append(f"HTTP {status}" if isinstance(status, int) else type(exc).__name__)
        if monotonic() >= deadline:
            raise ProwlarrRequestError("Prowlarr 下载链接解析超时。", kind="timeout", retryable=True)
        if source == link and len(sources) > 1:
            _warn(f"Prowlarr 直链解析失败，尝试站点详情页（{failures[0]}）。")
    raise ProwlarrRequestError(f"Prowlarr 下载链接解析失败（{'、'.join(failures)}）。")
