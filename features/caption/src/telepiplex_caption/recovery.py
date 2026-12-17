"""Reconcile an owner-confirmed Caption inventory with live 115 identities."""
from pathlib import PurePosixPath

from telepiplex_plugin_sdk import FeatureError


def _matches(expected, actual, *, intent=False):
    if (not isinstance(actual, dict) or actual.get("is_dir")
            or str(actual.get("file_category", actual.get("fc"))) == "0"):
        return False
    file_id = str(actual.get("file_id") or actual.get("fid") or actual.get("id") or "")
    if not file_id or (not intent and file_id != str(expected.get("file_id") or "")):
        return False
    digest = str(expected.get("sha1") or "").lower()
    current = str(actual.get("sha1") or actual.get("sha") or actual.get("file_sha1") or "").lower()
    if digest and current != digest:
        return False
    size = actual.get("size") or actual.get("fs") or actual.get("size_byte")
    return (expected.get("size") is None or str(size) == str(expected["size"]))


async def reconcile(feature, operation, saved):
    items, completed, intents = saved
    pending, skipped = [], 0
    for start in range(0, len(items), 16):
        feature._check_cancel(operation)
        group = items[start:start+16]
        paths = [n["path"] for n in group]
        proofs = {}
        for item in group:
            path = item["path"]
            result = completed.get(path, {})
            receipts = [p for p in result.get("placements", []) if p.get("status") in {"placed", "exists"}]
            intent = intents.get(path)
            if not receipts and intent and intent.get("video_file_id") == item.get("file_id"):
                receipts = [intent]
            receipts = [p for p in receipts if p.get("path") and p.get("sha1")
                        and PurePosixPath(p["path"]).parent == PurePosixPath(path).parent]
            if receipts:
                proofs[path] = receipts
                paths.extend(p["path"] for p in receipts)
        fresh = {}
        for offset in range(0, len(paths), 32):
            feature._check_cancel(operation)
            requested = paths[offset:offset+32]
            reply = await feature.host.call_capability("storage.provider", "get_file_info_batch",
                {"args":[requested], "kwargs":{"fresh":True}}, deadline=120)
            page = reply.get("value")
            if not isinstance(page, dict) or any(p not in page for p in requested):
                raise FeatureError("inventory_incomplete", "missing file verification")
            fresh.update(page)
        for item in group:
            path = item["path"]
            if not _matches(item, fresh[path]):
                pending.append({**item, "recognition_error":"media_changed"})
            elif path in proofs and all(_matches(p, fresh[p["path"]], intent=p.get("intent") is True)
                                         for p in proofs[path]):
                skipped += 1
            elif any(fresh[p["path"]] is not None for p in proofs.get(path, [])):
                pending.append({**item, "recognition_error":"media_changed"})
            else:
                missing = {p["path"] for p in proofs.get(path, [])}
                if missing and item.get("sidecars"):
                    item["sidecars"] = [s for s in item["sidecars"] if s["path"] not in missing]
                pending.append(item)
    return pending, skipped
