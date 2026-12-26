"""Replace one reviewed video, keeping the old bytes until the new file is verified."""
from __future__ import annotations

from pathlib import PurePosixPath
import re
import uuid

from telepiplex_plugin_sdk import FeatureError
from telepiplex_plugin_sdk.media_formats import VIDEO_EXTENSIONS

from .client import Open115Client


def validate_review(review, selected_path):
    if review == {}:
        return  # Unavailable preview. Rename must ask before any replacement.
    if isinstance(review, dict) and set(review) in ({"root"}, {"root", "signature"}):
        root = review["root"]
        if (isinstance(root, str) and PurePosixPath(root).is_absolute()
                and str(PurePosixPath(root).parent) == selected_path
                and PurePosixPath(root).name != ".." and "\\" not in root
                and ("signature" not in review or (isinstance(review["signature"], str)
                     and re.fullmatch("[0-9a-f]{64}", review["signature"])))):
            return
    raise FeatureError("invalid_request", "invalid library review")


def _path(value):
    if (not isinstance(value, str) or not value.startswith("/") or value.startswith("//")
            or "\\" in value or any(ord(c) < 32 for c in value)):
        raise FeatureError("invalid_request", "invalid video path")
    path = PurePosixPath(value)
    if str(path) != value or ".." in path.parts or path.suffix.lower() not in VIDEO_EXTENSIONS:
        raise FeatureError("invalid_request", "invalid video path")
    return path


def _evidence(row):
    if not isinstance(row, dict) or set(row) != {"path", "file_id", "size", "sha1"}:
        raise FeatureError("invalid_request", "missing video evidence")
    fingerprint = Open115Client._file_fingerprint(row)
    if not fingerprint or not fingerprint[2]:
        raise FeatureError("invalid_request", "invalid video fingerprint")
    return _path(row["path"]), fingerprint


def replace_reviewed_video(client, new, old, destination):
    source, incoming = _evidence(new)
    previous, existing = _evidence(old)
    target = _path(destination)
    if (source.parent == target.parent or incoming[0] == existing[0]
            or previous.with_suffix("") != target.with_suffix("") or source.suffix != target.suffix):
        raise FeatureError("invalid_request", "video replacement targets do not match")

    def read(path):
        return client.get_file_info(str(path), fresh=True)

    def matches(path, expected):
        value = read(path)
        return (Open115Client._file_fingerprint(value) == expected
                and str(value.get("file_category")) == "1" and value.get("file_name") == path.name)

    def rename(path, renamed, expected):
        if read(renamed) is not None or not matches(path, expected):
            return False
        client.rename(str(path), renamed.name, expected_file_id=expected[0])
        return matches(renamed, expected) and read(path) is None

    def move(path, moved, directory_id):
        if read(moved) is not None or not matches(path, incoming):
            return False
        client.move_files_by_id([incoming[0]], directory_id)
        return matches(moved, incoming) and read(path) is None

    def directory_id(path):
        value = read(path)
        if not value or str(value.get("file_category")) != "0":
            return None
        return Open115Client._move_provider_id(value)

    token = uuid.uuid4().hex
    temporary = source.with_name(f"telepiplex-new-{token}{source.suffix}")
    staged = target.with_name(temporary.name)
    backup = previous.with_name(f"telepiplex-old-{token}{previous.suffix}") if previous == target else previous
    failed = {"state": "unconfirmed"}
    source_dir = directory_id(source.parent)
    target_dir = directory_id(target.parent)
    if (not source_dir or not target_dir or source_dir == target_dir
            or not matches(previous, existing) or not matches(source, incoming)
            or (previous != target and read(target) is not None)):
        return {"state": "changed"}

    installed = False
    try:
        if not rename(source, temporary, incoming) or not move(temporary, staged, target_dir):
            return failed
        # Only vacate a conflicting name after the new video is in the library.
        if not matches(previous, existing) or not matches(staged, incoming):
            return failed
        if previous == target and not rename(previous, backup, existing):
            return failed
        if not rename(staged, target, incoming):
            return failed
        installed = True
        failed["check_path"] = str(backup)
        if not matches(backup, existing) or not matches(target, incoming):
            return failed
        client.delete_single_file(str(backup), expected_file_id=existing[0],
                                  expected_sha1=existing[1], expected_size=existing[2])
        if read(backup) is not None or not matches(target, incoming):
            return failed
        return {"state": "replaced", "file_id": incoming[0], "path": str(target)}
    except Exception:
        # Lost responses can mean a write already happened. Never repeat a
        # deletion or displace another file to make a rollback succeed.
        return failed
    finally:
        if not installed:
            try:
                if previous == target and read(previous) is None and matches(backup, existing):
                    rename(backup, previous, existing)
                if matches(staged, incoming) and directory_id(source.parent) == source_dir:
                    move(staged, temporary, source_dir)
                if matches(temporary, incoming):
                    rename(temporary, source, incoming)
                for path, expected in ((backup, existing), (staged, incoming), (temporary, incoming)):
                    if path != previous and matches(path, expected):
                        failed["check_path"] = str(path)
                        break
            except Exception:
                failed["check_path"] = str(target.parent)
