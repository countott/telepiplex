"""BTIH identity only. The original provider URL is always used for submission."""
import base64
import re
from urllib.parse import parse_qsl, urlsplit


def normalize_info_hash(value):
    value = str(value or "").strip()
    if re.fullmatch(r"[A-Fa-f0-9]{40}", value):
        return value.lower()
    if re.fullmatch(r"[A-Za-z2-7]{32}", value):
        return base64.b32decode(value.upper()).hex()
    return ""


def magnet_info_hash(link):
    text = str(link or "").strip()
    if not text.lower().startswith("magnet:?"):
        return ""
    hashes = {normalize_info_hash(value[9:]) for key, value in parse_qsl(urlsplit(text).query)
              if key.casefold() == "xt" and value.casefold().startswith("urn:btih:")}
    return hashes.pop() if len(hashes) == 1 else ""
