import json
import sqlite3

import pytest

from scripts.compact_snapshot_history import maintain
from telepiplex_plugin_sdk.storage_snapshot import SnapshotError, SnapshotStore, build_snapshot


def pair(tmp_path):
    rows = [{"path": f"/TV/{n}.mkv", "name": f"{n}.mkv", "relative_path": f"{n}.mkv",
             "file_id": str(n), "size": 100, "is_dir": False, "sha1": ""} for n in range(1001)]
    ref, pages = build_snapshot(rows, job_id="job", root_path="/TV", root_id="root")
    databases = []
    for role in ("download", "rename"):
        path = tmp_path / (role + ".db")
        databases.append(path)
        result = {"operation_id": "op", "completion_event_id": "event", "file_tree_snapshot": ref,
                  "download_handoff_accepted": True} if role == "download" else {
            "organized": True, "cleanup_complete": True, "terminal_report_delivered": True,
            "terminal_stage_sealed": True, "terminal_operation_report": {"operation_id": "op", "state": "completed"}}
        with sqlite3.connect(path) as db:
            db.execute(f"CREATE TABLE {role}_jobs(job_id TEXT PRIMARY KEY, state TEXT, result_json TEXT, updated_at REAL)")
            db.execute(f"INSERT INTO {role}_jobs VALUES ('job','completed',?,1)", (json.dumps(result),))
        store = SnapshotStore(str(path) + ".snapshots.sqlite3")
        store.put(ref, pages)
        if role == "download":
            store.acknowledge(ref)
    return databases, ref, pages


def test_snapshot_history_preview_compact_replay_and_rollback(tmp_path):
    paths, ref, pages = pair(tmp_path)
    stores = [SnapshotStore(str(path) + ".snapshots.sqlite3") for path in paths]
    def storage_types():
        return [sqlite3.connect(s.path).execute("SELECT DISTINCT typeof(page_json) FROM snapshot_pages_v1").fetchall()
                for s in stores]
    preview = maintain(*paths)
    assert preview["eligible"] == 1 and preview["changed"] == 0
    assert storage_types() == [[("text",)]] * 2
    assert maintain(*paths, mode="compact")["saved_bytes"] > 0
    assert storage_types() == [[("blob",)]] * 2
    assert maintain(*paths, mode="compact")["changed"] == 0
    for store in stores:
        assert store.get(ref) == pages
        assert store.page(ref, pages[0]["next_cursor"]) == pages[1]
        store.put(ref, pages)
    assert maintain(*paths, mode="restore")["changed"] == 1
    assert storage_types() == [[("text",)]] * 2
    assert all(s.get(ref) == pages for s in stores)


@pytest.mark.parametrize("block", ["no_receipt", "recent", "pending", "conflict", "missing_page"])
def test_snapshot_history_protects_recovery_and_aborts_on_corruption(tmp_path, block):
    paths, ref, pages = pair(tmp_path)
    stores = [SnapshotStore(str(path) + ".snapshots.sqlite3") for path in paths]
    if block == "no_receipt":
        with sqlite3.connect(stores[0].path) as db:
            db.execute("UPDATE snapshots_v1 SET acknowledged=0")
    elif block == "missing_page":
        with sqlite3.connect(stores[1].path) as db:
            db.execute("DELETE FROM snapshot_pages_v1 WHERE page_index=1")
        with pytest.raises(SnapshotError):
            maintain(*paths, mode="compact")
        assert stores[0].get(ref) == pages
        return
    else:
        with sqlite3.connect(paths[1]) as db:
            db.execute({"recent": "UPDATE rename_jobs SET updated_at=1e12",
                        "pending": "UPDATE rename_jobs SET state='processed'",
                        "conflict": "UPDATE rename_jobs SET result_json=replace(result_json,'\"op\"','\"other\"')"}[block])
    assert maintain(*paths, mode="compact")["changed"] == 0
    assert all(s.get(ref) == pages for s in stores)
