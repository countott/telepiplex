from __future__ import annotations

import json
import hashlib
import sqlite3
import time
from pathlib import Path


class DownloadJobStore:
    def __init__(self, path):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS download_jobs (
                job_id TEXT PRIMARY KEY, state TEXT NOT NULL, payload_json TEXT NOT NULL,
                result_json TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS download_trees (
                job_id TEXT PRIMARY KEY, digest TEXT NOT NULL, body TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS version_choices (
                job_id TEXT PRIMARY KEY, decisions TEXT NOT NULL)""")
            db.execute("UPDATE download_jobs SET state='interrupted' WHERE state='running'")

    def save_choices(self, job_id, decisions):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO version_choices VALUES (?,?)",
                       (job_id, json.dumps(decisions, ensure_ascii=False)))

    def get(self, job_id):
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT j.*,t.body FROM download_jobs j LEFT JOIN download_trees t USING(job_id) WHERE j.job_id=?", (str(job_id),)).fetchone()
        return self._decode(row) if row else None

    @staticmethod
    def _decode(row):
        result = json.loads(row["result_json"])
        if "_download_tree_digest" in result:
            digest = result.pop("_download_tree_digest")
            if not row["body"] or hashlib.sha256(row["body"].encode()).hexdigest() != digest:
                raise ValueError("invalid download completion tree")
            result["file_tree"] = json.loads(row["body"])
        return {"job_id": row["job_id"], "state": row["state"],
                "payload": json.loads(row["payload_json"]),
                "result": result, "error": row["error"]}

    def create_or_get(self, job_id, payload):
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            db.execute("INSERT OR IGNORE INTO download_jobs(job_id,state,payload_json,updated_at) VALUES (?,'queued',?,?)",
                       (str(job_id), json.dumps(payload, ensure_ascii=False, sort_keys=True), time.time()))
            row = db.execute("SELECT j.*,t.body FROM download_jobs j LEFT JOIN download_trees t USING(job_id) WHERE j.job_id=?", (str(job_id),)).fetchone()
        return self._decode(row)

    def checkpoint(self, job_id, state, *, result):
        # Reuse the verified immutable tree from the preceding completion.
        self.update(job_id, state, result=result, reuse_tree=True)

    def update(self, job_id, state, *, result=None, error="", reuse_tree=False):
        with sqlite3.connect(self.path) as db:
            if state in {"downloaded", "completed"} and result and result.get("file_tree"):
                result = dict(result)
                tree = result.pop("file_tree")
                db.execute("BEGIN IMMEDIATE")
                prior = db.execute("SELECT digest FROM download_trees WHERE job_id=?", (str(job_id),)).fetchone()
                if reuse_tree and prior:
                    digest = prior[0]
                else:
                    body = json.dumps(tree, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    digest = hashlib.sha256(body.encode()).hexdigest()
                    if prior and digest != prior[0]:
                        raise ValueError("download completion tree changed")
                    if not prior:
                        db.execute("INSERT INTO download_trees VALUES (?,?,?)", (str(job_id), digest, body))
                result["_download_tree_digest"] = digest
            db.execute("UPDATE download_jobs SET state=?, result_json=?, error=?, updated_at=? WHERE job_id=?",
                       (str(state), json.dumps(result or {}, ensure_ascii=False, sort_keys=True), str(error)[:500], time.time(), str(job_id)))

    def record_delivery_error(self, job_id, code):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE download_jobs SET error=?, updated_at=? WHERE job_id=? AND state='downloaded'",
                       (str(code)[:100], time.time(), str(job_id)))

    def resumable(self):
        with sqlite3.connect(self.path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("SELECT j.*,t.body FROM download_jobs j LEFT JOIN download_trees t USING(job_id) WHERE j.state='downloaded' ORDER BY j.updated_at").fetchall()
        return [self._decode(row) for row in rows]
