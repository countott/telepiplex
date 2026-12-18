"""Reconcile an owner-confirmed Caption inventory with live 115 identities."""
from pathlib import PurePosixPath
import time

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
    size = next((actual[k] for k in ("size", "fs", "size_byte", "file_size") if actual.get(k) is not None), None)
    return (expected.get("size") is None or str(size) == str(expected["size"]))


def _receipts(item, result, intent):
    if result.get("video_file_id") and result["video_file_id"] != item.get("file_id"):
        return
    receipts = [p for p in result.get("placements", []) if p.get("status") in {"placed", "exists"}]
    if not receipts and intent and intent.get("video_file_id") == item.get("file_id"):
        receipts = [intent]
    if not receipts:
        return
    directory = PurePosixPath(item["path"]).parent
    for receipt in receipts:
        if not receipt.get("path") or not receipt.get("sha1"):
            continue
        # Writes are always next to the video. An existing track in Subs must
        # also be bound to this video in the original, confirmed inventory.
        if PurePosixPath(receipt["path"]).parent == directory or (
                receipt.get("status") == "exists" and any(
                    sub["path"] == receipt["path"] and _matches(sub, receipt)
                    for sub in item.get("sidecars", []))):
            yield receipt


def _verification_batches(items, completed, intents):
    group, paths = [], []
    for item in items:
        path = item["path"]
        result, intent = completed.get(path), intents.get(path)
        proofs = list(_receipts(item, result or {}, intent)) if result or intent else ()
        if paths and len(paths) + 1 + len(proofs) > 32:
            yield group, paths
            group, paths = [], []
        group.append((item, proofs))
        paths.append(path)
        paths.extend(p["path"] for p in proofs)
    if group:
        yield group, paths


async def reconcile(feature, operation, saved):
    pending, changed, skipped = [], [], 0
    total = len(saved[0])
    next_update = time.monotonic() + 2
    for group, paths in _verification_batches(*saved):
        fresh = {}
        for offset in range(0, len(paths), 32):
            feature._check_cancel(operation)
            requested = paths[offset:offset+32]
            reply = await feature.host.call_capability("storage.provider", "get_file_info_batch",
                {"args": [requested], "kwargs": {"fresh": True}}, deadline=120)
            page = reply.get("value")
            if not isinstance(page, dict) or any(p not in page for p in requested):
                raise FeatureError("inventory_incomplete", "missing file verification")
            fresh.update(page)
        feature._check_cancel(operation)
        for item, proofs in group:
            if not _matches(item, fresh[item["path"]]):
                changed.append(item["path"])
                continue
            if proofs:
                if all(_matches(p, fresh[p["path"]], intent=p.get("intent") is True) for p in proofs):
                    skipped += 1
                    continue
                if any(fresh[p["path"]] is not None for p in proofs):
                    changed.append(item["path"])
                    continue
                missing = {p["path"] for p in proofs}
                item = {**item, "sidecars": [s for s in item.get("sidecars", []) if s["path"] not in missing]}
            pending.append(item)
        if time.monotonic() >= next_update:
            checked = skipped + len(pending) + len(changed)
            await feature._report(operation, state="running", stage="inventory", control="cancel",
                status_text=f"正在核对原任务的视频和字幕，已核对 {checked}/{total}，已完成 {skipped}。",
                details={"processed": checked, "total": total})
            next_update = time.monotonic() + 2
    return pending, skipped, changed
