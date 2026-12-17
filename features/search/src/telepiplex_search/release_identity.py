"""Stable identities for Prowlarr releases across incremental rank updates."""

from __future__ import annotations

import hashlib
from bisect import insort
from telepiplex_plugin_sdk.magnet import magnet_info_hash


def _magnet_identity(value: str) -> str:
    text = str(value or "").strip()
    if not text.lower().startswith("magnet:?"):
        return ""
    digest = magnet_info_hash(text)
    return "urn:btih:" + digest if digest else text.lower()


def stable_release_id(item: dict) -> str:
    release = item if isinstance(item, dict) else {}
    magnet = _magnet_identity(
        release.get("magnet_url") or release.get("magnetUrl") or release.get("magnet")
        or release.get("download_url") or release.get("downloadUrl")
        or ""
    )
    if magnet:
        identity = f"magnet:{magnet}"
    else:
        download_url = str(release.get("download_url") or "").strip()
        info_url = str(release.get("info_url") or "").strip()
        if download_url or info_url:
            identity = f"url:{download_url}|{info_url}"
        else:
            identity = "|".join((
                "fields",
                str(release.get("indexer") or "").strip().casefold(),
                str(release.get("title") or "").strip().casefold(),
                str(release.get("size") or 0),
                str(release.get("publish_date") or "").strip(),
            ))
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]


def deduplicate_releases(items) -> list[dict]:
    releases = []
    by_id = {}
    for raw_item in items or []:
        if not isinstance(raw_item, dict):
            continue
        release_id = stable_release_id(raw_item)
        existing = by_id.get(release_id)
        if existing is not None:
            values = list(existing.get("_explicit_seeders") or [])
            if not values:
                try:
                    values.append(int(existing.get("seeders")))
                except (TypeError, ValueError):
                    pass
            try:
                values.append(int(raw_item.get("seeders")))
            except (TypeError, ValueError):
                pass
            if values:
                existing["_explicit_seeders"] = values
                existing["seeders"] = max(values)
            continue
        item = dict(raw_item)
        by_id[release_id] = item
        releases.append(item)
    return releases

def _evidence(item, contract):
    from .release_gate import gate_releases
    gate = gate_releases([item], contract)
    row = gate.classifications[0]
    reason = row.rejection_reason
    conflict = reason in {"identity_mismatch", "year_mismatch", "unsupported_special_content"}
    if reason == "scope_mismatch":
        conflict = bool(row.observed_episodes or row.observed_seasons)
    order = (0 if conflict else 1 if gate.eligible else 2, str(item.get("title") or ""),
             str(item.get("indexer") or ""), str(item.get("magnet_url") or item.get("download_url") or ""))
    return order, row, gate.eligible[0] if gate.eligible else None


class _EvidenceGroup:
    """Each source row is gated once. Preserve the full search's stable evidence order."""

    def __init__(self):
        self.best = None
        self.seeders = []
        self.count = 0

    def add(self, item, contract):
        order, decision, eligible = _evidence(item, contract)
        if self.best is None or order < self.best[0]:
            self.best = order, item, decision, eligible
        try:
            insort(self.seeders, (order, self.count, int(item.get("seeders"))))
        except (TypeError, ValueError):
            pass
        self.count += 1

    def winner(self):
        order, item, decision, eligible = self.best
        merged = dict(item)
        if self.count > 1 and self.seeders:
            values = [value for _, _, value in self.seeders]
            merged.update(_explicit_seeders=values, seeders=max(values))
        accepted = {**merged, **{k:eligible[k] for k in ("release_scope", "scope_label", "gate_evidence")}} if eligible else None
        return merged, self.count > 1 and order[0] == 0, (decision, accepted)


def choose_evidence(items, contract):
    if len(items) == 1:
        return items[0], False
    group = _EvidenceGroup()
    for item in items:
        group.add(item, contract)
    return group.winner()[:2]


def confirmed_releases(items, contract):
    groups = {}
    for item in items or ():
        if isinstance(item, dict):
            groups.setdefault(stable_release_id(item), []).append(item)
    result, invalid = [], set()
    for identity, alternatives in groups.items():
        winner, conflict = choose_evidence(alternatives, contract)
        result.append(winner)
        if conflict:
            invalid.add(identity)
    return result, invalid

class IncrementalReleases:
    """An append-only search window. Never shared by two searches or contracts."""

    def __init__(self, contract):
        from .release_score import scoring_context
        self.contract = contract
        self.scoring = scoring_context()
        self.consumed = 0
        self.groups = {}
        self.chosen = {}
        self.entries = {}
        self.scores = {}
        self.conflicts = set()
        self.download_ids = {}
        self.shared_url = False

    def update(self, raw, limit):
        from collections import Counter
        from .release_gate import _download_key, gate_releases, ReleaseGateResult
        from .release_score import rank_releases, top_releases

        changed = {}
        for item in raw[self.consumed:]:
            if isinstance(item, dict):
                identity = stable_release_id(item)
                self.groups.setdefault(identity, _EvidenceGroup()).add(item, self.contract)
                changed[identity] = None
        self.consumed = len(raw)
        for identity in changed:
            winner, conflict, self.entries[identity] = self.groups[identity].winner()
            self.chosen[identity] = winner
            if conflict:
                self.conflicts.add(identity)
            key = _download_key(winner)
            if all(key) and self.download_ids.setdefault(key, identity) != identity:
                self.shared_url = True
            self.scores.pop(identity, None)
        # URLs may identify distinct release records sharing a download. Keep
        # the hard gate's global duplicate semantics for this uncommon case.
        if self.shared_url:
            gate = gate_releases(list(self.chosen.values()), self.contract)
            return gate, rank_releases(gate.eligible, limit, context=self.scoring)
        eligible = [self.entries[i][1] for i in changed if self.entries[i][1] is not None]
        for item in rank_releases(eligible, len(eligible), context=self.scoring):
            self.scores[stable_release_id(item)] = item
        classifications = tuple(row[0] for row in self.entries.values())
        gate = ReleaseGateResult(len(self.entries),
            tuple(row[1] for row in self.entries.values() if row[1] is not None),
            dict(Counter(c.rejection_reason for c in classifications if c.rejection_reason)),
            classifications)
        # Follow original insertion order even when an existing release was rescored.
        return gate, top_releases((self.scores[i] for i in self.entries if i in self.scores), limit)
