"""Offer an explicit choice only within one work or one episode."""
from collections import defaultdict
from pathlib import PurePosixPath
import re

from telepiplex_plugin_sdk.episode_markers import has_multiple_episode_markers
from telepiplex_plugin_sdk.media_files import scoped_episode, title_key, video_role, movie_conflict
from telepiplex_plugin_sdk.media_formats import TEXT_SUBTITLES
from telepiplex_plugin_sdk.sidecars import match_sidecar, video_index
from .cleanup import CleanupPlan, DownloadCleanupError


def tree_identity(nodes):
    return sorted((str(n.get("file_id") or ""), str(n.get("path") or ""), bool(n.get("is_dir")),
                   "" if n.get("is_dir") else str(n.get("size") or 0),
                   "" if n.get("is_dir") else str(n.get("sha1") or "")) for n in nodes)


# These suffixes delimit titles. They never rank versions or establish subtitle compatibility.
_SUFFIX = re.compile(
    r"(?i)(?:^|[ ._(-]+)(?:[ab](?=$|[ ._-]+(?:480|576|720|1080|2160)p)|cut[ ._-]*[ab]|version[ ._-]*[ab]|director[’']?s?[ ._-]*cut|"
    r"extended|theatrical|导演剪辑版?|院线版?|加长版?|[ab]版|(?:480|576|720|1080|2160)p|"
    r"bluray|web[ ._-]*dl|4k|remux)(?=$|[ ._)\-])"
)
_PART = re.compile(r"(?i)(?:^|[ ._-])(?:part|cd|disc|disk)[ ._-]*\d+|上下集|上集|下集")
_EPISODE = re.compile(r"(?i)s\d+e\d+|\d+x\d+|第\d+季")


def version_groups(tree, plan, identity, resource):
    eligible = set(plan.retained_video_paths)
    groups = defaultdict(list)
    for n in tree:
        if n["path"] not in eligible or video_role(n.get("relative_path") or n["path"]) != "main":
            continue
        coord = scoped_episode(n["path"])
        groups[coord].append(n)
    ambiguous = "无法确认多个视频属于同一作品，已保留文件，请手动核对。"
    result = []
    for coord, group in groups.items():
        if len(group) < 2:
            continue
        names = [PurePosixPath(n["path"]) for n in group]
        if coord == (None, None):
            # A batch of numbered files is for Rename's episode mapper.
            if all(re.fullmatch(r"(?:.*[ ._-])?(?:EP?)?\d{1,4}", p.stem, re.I) for p in names) and (
                    len({p.stem for p in names}) == len(group)
                    and all(not re.search(r"(?:19|20)\d\d$", p.stem) for p in names)):
                continue
            if (identity.get("media_type") == "series"
                    or any(has_multiple_episode_markers(p.name) or _EPISODE.search(p.stem) for p in names)):
                raise DownloadCleanupError(ambiguous, reason="ambiguous")
            keys = {title_key(_SUFFIX.split(p.stem, 1)[0]) for p in names}
            if keys == {""}:
                # A label with no title can only inherit an identified parent.
                if len({p.parent for p in names}) != 1 or movie_conflict(resource + ".mkv", identity):
                    raise DownloadCleanupError(ambiguous, reason="ambiguous")
                folder = title_key(resource)
                confirmed = {title_key(identity.get(k)) for k in ("title_en","title_zh","title_original",
                             "english_title","original_title","chinese_title")} - {""}
                if not (any(t in folder for t in confirmed) or re.search(r".+[ ._(](19|20)\d\d", resource)):
                    raise DownloadCleanupError(ambiguous, reason="ambiguous")
            if (len(keys) != 1 or len(groups) > 1 or any(movie_conflict(p.name, identity) for p in names)):
                raise DownloadCleanupError(ambiguous, reason="ambiguous")
            label = resource
        else:
            prefixes = {title_key(_EPISODE.split(p.stem, 1)[0]) for p in names}
            if len(prefixes) != 1 or (prefixes == {""} and len({p.parent for p in names}) > 1):
                raise DownloadCleanupError(ambiguous, reason="ambiguous")
            label = f"S{coord[0]:02}E{coord[1]:02}"
        if any(_PART.search(p.stem) for p in names):
            raise DownloadCleanupError(ambiguous, reason="ambiguous")
        if len({n.get("file_id") for n in group if n.get("file_id")}) != len(group):
            raise DownloadCleanupError(ambiguous, reason="ambiguous")
        result.append((label, sorted(group, key=lambda n: n["path"])))
    return result


def apply_choices(tree, plan, rejected):
    # Evaluate ambiguous tracks against ALL original competitors. A discarded
    # version must never turn an ambiguous subtitle into a unique association.
    eligible = set(plan.retained_video_paths)
    videos = [n for n in tree if n["path"] in eligible]
    coords = {scoped_episode(path) for path in rejected}
    index = video_index(videos)
    hold = set()
    for n in tree:
        path = PurePosixPath(n["path"])
        if n.get("is_dir") or path.suffix.casefold() not in TEXT_SUBTITLES:
            continue
        if scoped_episode(path, subtitle=True) not in coords:
            continue
        try:
            if match_sidecar(index, path, confirmed=True)[0]["path"] not in rejected:
                continue
        except ValueError:
            pass
        hold.add(n["path"])
    return CleanupPlan(tuple(p for p in plan.retained_video_paths if p not in rejected),
                       tuple(p for p in plan.rejected_paths if p not in hold) + tuple(sorted(rejected))), hold
