"""Offline, opt-in lossless compaction of paired Download and Rename snapshots.

Run with both Features stopped. Preview is read-only. Restore legacy TEXT
before downgrading either Feature to an SDK that lacks TPZ1 support.
"""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import time
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk/src"))
from telepiplex_plugin_sdk.storage_snapshot import (
    SnapshotError, decode_stored_page, encoded, validate_reference, verify_snapshot,
)


def _confirmed(download, rename, ref):
    report = rename.get("terminal_operation_report") or {}
    return (
        download.get("file_tree_snapshot") == ref
        and download.get("download_handoff_accepted") is True
        and bool(download.get("completion_event_id"))
        and bool(download.get("operation_id"))
        and download["operation_id"] == report.get("operation_id")
        and report.get("state") == "completed"
        and rename.get("organized") is True and rename.get("cleanup_complete") is True
        and not rename.get("partial_completed")
        and rename.get("terminal_report_delivered") is True
        and rename.get("terminal_stage_sealed") is True
    )


def _rewrite(db, schema, ref, mode):
    table = f"{schema}.snapshot_pages_v1"
    rows = db.execute(f"SELECT page_index, page_json FROM {table} "
                      "WHERE snapshot_id=? ORDER BY page_index", (ref["snapshot_id"],)).fetchall()
    pages = [decode_stored_page(value) for _, value in rows]
    verify_snapshot(ref, pages)
    delta = 0
    for (index, old), page in zip(rows, pages):
        if page["index"] != index:
            raise SnapshotError("stored snapshot index mismatch")
        if mode == "restore":
            if isinstance(old, str):
                continue
            new = encoded(page).decode()
            delta += len(old) - len(new.encode())
        else:
            if isinstance(old, bytes):
                continue
            raw = old.encode()
            new = b"TPZ1" + zlib.compress(raw)
            if len(new) >= len(raw):
                continue
            delta += len(raw) - len(new)
        if encoded(decode_stored_page(new)) != encoded(page):
            raise SnapshotError("snapshot round-trip verification failed")
        if mode != "preview":
            db.execute(f"UPDATE {table} SET page_json=? WHERE snapshot_id=? AND page_index=?",
                       (new, ref["snapshot_id"], index))
    return delta


def maintain(download, rename, *, mode="preview"):
    if mode not in {"preview", "compact", "restore"}:
        raise ValueError("invalid snapshot maintenance mode")
    access = "ro" if mode == "preview" else "rw"
    def uri(path, suffix="", mode="ro"):
        return Path(str(path) + suffix).resolve(strict=True).as_uri() + "?mode=" + mode

    stats = {"eligible": 0, "changed": 0, "saved_bytes": 0}
    sidecar = ".snapshots.sqlite3"
    with closing(sqlite3.connect(uri(download, sidecar, access), uri=True)) as db, db:
        db.execute("ATTACH DATABASE ? AS consumer", (uri(rename, sidecar, access),))
        db.execute("BEGIN")
        if mode == "restore":
            # Rollback never depends on the availability of old job receipts.
            restored = set()
            for schema in ("main", "consumer"):
                for (value,) in db.execute(f"SELECT reference_json FROM {schema}.snapshots_v1"):
                    ref = validate_reference(json.loads(value))
                    delta = _rewrite(db, schema, ref, mode)
                    if delta:
                        restored.add(ref["snapshot_id"])
                        stats["saved_bytes"] += delta
            stats["changed"] = stats["eligible"] = len(restored)
            return stats
        db.execute("ATTACH DATABASE ? AS d", (uri(download),))
        db.execute("ATTACH DATABASE ? AS r", (uri(rename),))
        cutoff = time.time() - 30 * 86400
        for job, value, other, first, last in db.execute("""
            SELECT s.job_id, s.reference_json, t.reference_json, a.result_json, b.result_json
            FROM main.snapshots_v1 s
            JOIN consumer.snapshots_v1 t USING(snapshot_id,job_id)
            JOIN d.download_jobs a USING(job_id)
            JOIN r.rename_jobs b USING(job_id)
            WHERE s.acknowledged=1 AND a.state='completed' AND b.state='completed'
              AND a.updated_at>0 AND a.updated_at<? AND b.updated_at>0 AND b.updated_at<?
        """, (cutoff, cutoff)):
            ref = validate_reference(json.loads(value), job_id=job)
            if json.loads(other) != ref or not _confirmed(json.loads(first), json.loads(last), ref):
                continue
            stats["eligible"] += 1
            delta = sum(_rewrite(db, schema, ref, mode) for schema in ("main", "consumer"))
            stats["saved_bytes"] += delta
            if delta and mode == "compact":
                stats["changed"] += 1
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("download_jobs")
    parser.add_argument("rename_jobs")
    parser.add_argument("--mode", choices=("preview", "compact", "restore"), default="preview")
    args = parser.parse_args()
    print(json.dumps(maintain(args.download_jobs, args.rename_jobs, mode=args.mode)))
