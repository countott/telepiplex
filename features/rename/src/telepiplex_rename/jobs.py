from __future__ import annotations

from copy import deepcopy
from itertools import chain, islice
import json
import sqlite3
import time
from pathlib import Path


def _stored_result(result):
    """Store shared details on the organization receipt, preserving both API views."""
    summary = result.get("file_results")
    payload = result.get("event_payload")
    if (isinstance(payload, dict) and payload.get("file_tree_transport") == "snapshot_ref_v1"
            and payload.get("file_tree_snapshot") and payload.get("file_tree")):
        # read_snapshot verifies the independent, durable copy before every run.
        payload = {**payload, "file_tree":[]}
        result = {**result, "event_payload":payload}
    receipt = payload.get("organization_result") if isinstance(payload, dict) else None
    if (isinstance(summary, dict) and isinstance(receipt, dict)
            and isinstance(summary.get("files"), list) and summary["files"]
            and "_files_from_receipt" not in summary
            and summary["files"] == receipt.get("files")):
        compact = dict(summary)
        del compact["files"]
        compact["_files_from_receipt"] = True
        return {**result, "file_results": compact}
    return result


def _decode_job(row):
    if row is None:
        return None
    result = json.loads(row["result_json"])
    summary = result.get("file_results")
    if isinstance(summary, dict) and summary.get("_files_from_receipt") is True:
        summary["files"] = deepcopy(result["event_payload"]["organization_result"]["files"])
        del summary["_files_from_receipt"]
    return {"job_id": row["job_id"], "state": row["state"], "result": result}


class RenameJobStore:
    def __init__(self, path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS rename_jobs (
                job_id TEXT PRIMARY KEY, state TEXT NOT NULL,
                result_json TEXT NOT NULL DEFAULT '{}', updated_at REAL NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS rename_jobs_state_updated ON rename_jobs(state, updated_at)")
            db.execute("""CREATE INDEX IF NOT EXISTS rename_inventory_completed ON rename_jobs(
                json_extract(result_json,'$.inventory_root_id'), json_extract(result_json,'$.inventory_signature'), job_id)
                WHERE state='completed' AND json_extract(result_json,'$.inventory_root_id') IS NOT NULL""")
            for field in ("resume", "results_id"):
                db.execute(f"""CREATE INDEX IF NOT EXISTS rename_caption_{field} ON rename_jobs(
                    json_extract(result_json,'$.event_payload.caption_result.{field}'),
                    json_extract(result_json,'$.event_payload.chat_id'),
                    json_extract(result_json,'$.event_payload.user_id'))""")
            db.execute("UPDATE rename_jobs SET state='failed' WHERE state='processing'")

    def completed_inventory(self, root_id):
        """Read only the verified signatures for this library, once per scan."""
        with sqlite3.connect(self.path) as db:
            return dict(db.execute("""
                SELECT json_extract(result_json,'$.inventory_signature'), job_id FROM rename_jobs
                WHERE state='completed' AND json_extract(result_json,'$.inventory_root_id')=?
                AND json_extract(result_json,'$.inventory_signature') IS NOT NULL
            """, (root_id,)))

    def get(self, job_id):
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT * FROM rename_jobs WHERE job_id=?", (str(job_id),)).fetchone()
        return _decode_job(row)

    def claim(self, job_id):
        with sqlite3.connect(self.path) as db:
            cursor = db.execute("INSERT OR IGNORE INTO rename_jobs(job_id,state,updated_at) VALUES (?,'processing',?)", (str(job_id), time.time()))
            return cursor.rowcount == 1

    def claim_retryable(self, job_id, *, reopen_completed=False):
        """Claim a new inventory job or reopen a terminal retryable one."""
        now = time.time()
        with sqlite3.connect(self.path) as db:
            cursor = db.execute(
                "INSERT OR IGNORE INTO rename_jobs(job_id,state,updated_at) "
                "VALUES (?,'processing',?)",
                (str(job_id), now),
            )
            if cursor.rowcount == 1:
                return True
            retryable_states = ["failed", "cancelled"]
            if reopen_completed:
                retryable_states.extend(["completed", "partial_completed"])
            placeholders = ",".join("?" for _ in retryable_states)
            cursor = db.execute(
                "UPDATE rename_jobs SET state='processing', result_json='{}', "
                f"updated_at=? WHERE job_id=? AND state IN ({placeholders})",
                (now, str(job_id), *retryable_states),
            )
            return cursor.rowcount == 1

    def update(self, job_id, state, result):
        encoded = json.dumps(_stored_result(result or {}), ensure_ascii=False, sort_keys=True)
        with sqlite3.connect(self.path) as db:
            cursor = db.execute("UPDATE rename_jobs SET state=?, result_json=?, updated_at=? WHERE job_id=?",
                                (str(state), encoded, time.time(), str(job_id)))
        if not cursor.rowcount:
            return None
        return {"job_id": str(job_id), "state": str(state), "result": result or {}}

    def caption_resume(self, token, chat_id, user_id):
        with sqlite3.connect(self.path) as db:
            # A retry needs video evidence, not the organization log or provider reports.
            rows = db.execute("""SELECT json_extract(result_json,
                '$.event_payload.final_path', '$.event_payload.caption_result.pending',
                '$.event_payload.caption_result.retry', '$.event_payload.file_results.successful_files')
                FROM rename_jobs
                WHERE state IN ('completed','partial_completed') AND
                json_extract(result_json,'$.event_payload.caption_result.resume')=? AND
                json_extract(result_json,'$.event_payload.chat_id')=? AND
                json_extract(result_json,'$.event_payload.user_id')=? LIMIT 2""",
                (token, chat_id, user_id)).fetchall()
        if len(rows) != 1:
            return None
        root, pending, retry, completed = json.loads(rows[0][0])
        if not root or not completed or not (pending or retry):
            return None
        return {"root": root, "pending": (pending or []) + (retry or []), "completed": completed}

    def caption_results(self, token, chat_id, user_id, page):
        with sqlite3.connect(self.path) as db:
            records = db.execute("""SELECT state, json_extract(result_json,'$.event_payload.caption_result')
                FROM rename_jobs WHERE state IN ('completed','partial_completed','failed')
                AND json_extract(result_json,'$.event_payload.caption_result.results_id')=?
                AND json_extract(result_json,'$.event_payload.chat_id')=?
                AND json_extract(result_json,'$.event_payload.user_id')=? LIMIT 2""",
                (token, chat_id, user_id)).fetchall()
        if len(records) != 1:
            return {"rows": [], "has_more": False, "can_resume": False}
        state, payload = records[0]
        data = json.loads(payload)
        items = data.get("items", [])
        ordered = chain(
            (r for r in items if r["status"] != "completed"),
            ({"video_path": p["name"], "status": "pending", "reason": "尚未处理"} for p in data.get("pending", [])),
            (r for r in items if r["status"] == "completed"),
        )
        rows = list(islice(ordered, (page - 1) * 10, page * 10 + 1))
        return {"rows": rows[:10], "has_more": len(rows) > 10,
                "can_resume": state != "failed" and data.get("resume") == token}

    def find_awaiting_metadata(self, selector):
        """Resolve either a legacy job id or a durable short callback token."""
        selector = str(selector or "")
        if not selector:
            return None
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT * FROM rename_jobs WHERE state='awaiting_metadata' "
                "AND (job_id=? OR json_extract(result_json, '$.metadata_callback_token')=?) "
                "ORDER BY job_id=? DESC LIMIT 2", (selector, selector, selector)
            ).fetchall()
        if rows and (len(rows) == 1 or rows[0]["job_id"] == selector):
            return _decode_job(rows[0])
        return None

    def awaiting_metadata_for_owner(self, chat_id, user_id):
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT * FROM rename_jobs WHERE state='awaiting_metadata' "
                "AND CAST(json_extract(result_json,'$.event_payload.chat_id') AS INTEGER)=? "
                "AND CAST(json_extract(result_json,'$.event_payload.user_id') AS INTEGER)=? LIMIT 2",
                (chat_id, user_id),
            ).fetchall()
        return _decode_job(rows[0]) if len(rows) == 1 else None

    def resumable(self):
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT * FROM rename_jobs "
                "WHERE state IN ("
                "'awaiting_metadata', 'resolving_metadata', 'ready_metadata', "
                "'processed', 'published'"
                ") "
                "ORDER BY updated_at"
            ).fetchall()
        return [_decode_job(row) for row in rows]
