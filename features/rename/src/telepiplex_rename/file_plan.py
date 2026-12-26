"""Pure per-file resolution planning and target preflight."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .file_facts import FileFact, ParsedFileEvidence


@dataclass(frozen=True)
class FileResolution:
    source_id: str
    source_path: str
    status: str
    work_identity: dict
    item_identity: dict
    target_path: str
    action: str
    reason_codes: tuple[str, ...]
    source_fingerprint: dict = field(default_factory=dict)
    reviewed_video: dict = field(default_factory=dict)

    @property
    def target_dir(self) -> str:
        return str(PurePosixPath(self.target_path).parent) if self.target_path else ""

    @property
    def target_name(self) -> str:
        return PurePosixPath(self.target_path).name if self.target_path else ""


def normalize_storage_path(value: str) -> str:
    value = str(value or "").strip()
    return str(PurePosixPath(value)) if value else ""


def _item_identity(evidence: ParsedFileEvidence) -> dict:
    return {
        "season_number": evidence.season_number,
        "episode_number": evidence.episode_number,
        "absolute_episode": evidence.absolute_episode,
        "content_role": evidence.content_role,
        "subtitle_language": evidence.subtitle_language,
        "subtitle_variant": evidence.subtitle_variant,
    }


def _resolved_action(source_path: str, target_path: str) -> str:
    source = PurePosixPath(normalize_storage_path(source_path))
    target = PurePosixPath(normalize_storage_path(target_path))
    if source == target:
        return "no_op"
    if source.parent == target.parent:
        return "rename_only"
    if source.name == target.name:
        return "move_only"
    return "rename_and_move"


def plan_file_resolutions(
    facts: list[FileFact],
    evidence_by_source: dict[str, ParsedFileEvidence],
    target_by_source: dict[str, str],
    work_identity_by_source: dict[str, dict],
    *,
    existing_targets: dict[str, dict] | None = None,
    reviewed_videos: dict[str, dict] | None = None,
) -> list[FileResolution]:
    """Return one immutable decision for every fact in the snapshot."""

    normalized_targets = {
        source_id: normalize_storage_path(target)
        for source_id, target in (target_by_source or {}).items()
        if normalize_storage_path(target)
    }
    target_counts = Counter(normalized_targets.values())
    existing = {
        normalize_storage_path(path): info
        for path, info in (existing_targets or {}).items()
        if normalize_storage_path(path) and isinstance(info, dict)
    }
    resolutions = []
    for fact in facts or []:
        evidence = evidence_by_source.get(fact.source_id)
        if evidence is None:
            evidence = ParsedFileEvidence(
                source_id=fact.source_id,
                title_candidates=(),
                title_key="",
                year_hint=None,
                season_number=None,
                episode_number=None,
                absolute_episode=None,
                content_role="unknown",
                subtitle_language="unknown",
                subtitle_variant="unknown",
                confidence="low",
                evidence=(),
                directory_hints=(),
            )
        work_identity = work_identity_by_source.get(fact.source_id)
        target_path = normalized_targets.get(fact.source_id, "")
        if fact.media_kind not in {"video", "subtitle"}:
            resolutions.append(FileResolution(
                source_id=fact.source_id,
                source_path=normalize_storage_path(fact.absolute_path),
                status="unsupported",
                work_identity={},
                item_identity=_item_identity(evidence),
                target_path="",
                action="keep_original",
                reason_codes=("non_media",),
            ))
            continue

        missing_reasons = []
        if not isinstance(work_identity, dict) or not work_identity:
            missing_reasons.append("work_identity_unresolved")
        if not target_path:
            missing_reasons.append("target_unresolved")
        if missing_reasons:
            resolutions.append(FileResolution(
                source_id=fact.source_id,
                source_path=normalize_storage_path(fact.absolute_path),
                status="ambiguous",
                work_identity=dict(work_identity or {}),
                item_identity=_item_identity(evidence),
                target_path="",
                action="keep_original",
                reason_codes=tuple(missing_reasons),
            ))
            continue

        if target_counts[target_path] > 1:
            resolutions.append(FileResolution(
                source_id=fact.source_id,
                source_path=normalize_storage_path(fact.absolute_path),
                status="ambiguous",
                work_identity=dict(work_identity),
                item_identity=_item_identity(evidence),
                target_path=target_path,
                action="keep_original",
                reason_codes=("planned_target_collision",),
            ))
            continue

        target_info = existing.get(target_path)
        reviewed = (reviewed_videos or {}).get(str(PurePosixPath(target_path).with_suffix("")))
        if reviewed and fact.media_kind == "video" and fact.source_id != reviewed["file_id"]:
            same_path = reviewed["path"] == target_path
            same_content = (fact.sha1 and fact.sha1.lower() == reviewed["sha1"] and fact.size == reviewed["size"])
            if not (same_path and same_content):
                # A different extension is allowed only if the new destination
                # is vacant. Never grant a second release the same permission.
                safe = ((same_path and target_info and target_info.get("file_id") == reviewed["file_id"])
                        or (not same_path and target_info is None))
                resolutions.append(FileResolution(
                    source_id=fact.source_id,
                    source_path=normalize_storage_path(fact.absolute_path),
                    status="resolved" if safe else "ambiguous",
                    work_identity=dict(work_identity),
                    item_identity=_item_identity(evidence),
                    target_path=target_path,
                    action="replace_video" if safe else "keep_original",
                    reason_codes=("reviewed_video",) if safe else ("target_conflict",),
                    source_fingerprint={"sha1": fact.sha1, "size": fact.size},
                    reviewed_video=dict(reviewed) if safe else {},
                ))
                continue
        if target_info:
            target_id = str(
                target_info.get("source_id")
                or target_info.get("file_id")
                or target_info.get("fid")
                or ""
            ).strip()
            if target_id and target_id == fact.source_id:
                resolutions.append(FileResolution(
                    source_id=fact.source_id,
                    source_path=normalize_storage_path(fact.absolute_path),
                    status="resolved",
                    work_identity=dict(work_identity),
                    item_identity=_item_identity(evidence),
                    target_path=target_path,
                    action="no_op",
                    reason_codes=("target_same_provider_identity",),
                ))
                continue
            reasons = ["target_conflict"]
            target_sha1 = str(
                target_info.get("sha1") or target_info.get("sha") or ""
            ).strip().lower()
            if fact.sha1 and target_sha1 and fact.sha1 == target_sha1:
                resolutions.append(FileResolution(
                    source_id=fact.source_id,
                    source_path=normalize_storage_path(fact.absolute_path),
                    status="resolved",
                    work_identity=dict(work_identity),
                    item_identity=_item_identity(evidence),
                    target_path=target_path,
                    action="recover_duplicate_copy",
                    reason_codes=("duplicate_hash_distinct_identity",),
                    source_fingerprint={
                        "sha1": fact.sha1,
                        "size": fact.size,
                    },
                ))
            else:
                resolutions.append(FileResolution(
                    source_id=fact.source_id,
                    source_path=normalize_storage_path(fact.absolute_path),
                    status="ambiguous",
                    work_identity=dict(work_identity),
                    item_identity=_item_identity(evidence),
                    target_path=target_path,
                    action="keep_original",
                    reason_codes=tuple(reasons),
                    source_fingerprint={
                        "sha1": fact.sha1,
                        "size": fact.size,
                    },
                ))
            continue

        action = _resolved_action(fact.absolute_path, target_path)
        reasons = ("source_equals_target",) if action == "no_op" else ()
        resolutions.append(FileResolution(
            source_id=fact.source_id,
            source_path=normalize_storage_path(fact.absolute_path),
            status="resolved",
            work_identity=dict(work_identity),
            item_identity=_item_identity(evidence),
            target_path=target_path,
            action=action,
            reason_codes=reasons,
            source_fingerprint={"sha1": fact.sha1, "size": fact.size},
        ))
    return resolutions
