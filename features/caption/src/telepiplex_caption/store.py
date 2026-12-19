"""Small durable operation journal; never stores credentials or subtitle contents."""
from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import time

from .interaction import caption_reply_hint


class CaptionStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = str(path)
        self._prune_after = 0.0
        with sqlite3.connect(self.path) as db:
            db.execute("CREATE TABLE IF NOT EXISTS operations (id TEXT PRIMARY KEY, payload TEXT, updated REAL)")

            db.execute("CREATE INDEX IF NOT EXISTS caption_owner_token ON operations("
                       "substr(id,1,12), json_extract(payload,'$.chat_id'), json_extract(payload,'$.user_id'))")
            db.execute("CREATE INDEX IF NOT EXISTS caption_updated ON operations(updated DESC)")
            db.execute("""CREATE TABLE IF NOT EXISTS auto_diagnostics (
                job TEXT, video TEXT, data TEXT, updated REAL, PRIMARY KEY(job,video))""")
            db.execute("""CREATE TABLE IF NOT EXISTS file_rows (
                operation_id TEXT, kind TEXT, position INTEGER, issue INTEGER, payload TEXT,
                PRIMARY KEY(operation_id,kind,position))""")
            db.execute("""CREATE INDEX IF NOT EXISTS file_issues ON file_rows
                       (operation_id,kind,issue DESC,position)""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS forget_rows AFTER DELETE ON operations
                       BEGIN DELETE FROM file_rows WHERE operation_id=OLD.id; END""")

    def save_rows(self, operation_id, kind, start, rows):
        if not rows:
            return
        with sqlite3.connect(self.path) as db:
            if kind == "inventory" and start == 0:
                # Back → choose another directory reuses the panel's operation ID.
                db.execute("DELETE FROM file_rows WHERE operation_id=? AND kind='inventory'", (operation_id,))
            db.executemany("INSERT OR REPLACE INTO file_rows VALUES (?,?,?,?,?)", (
                (operation_id, kind, start + i, int(row.get("status") != "completed"),
                 json.dumps(row, ensure_ascii=False)) for i, row in enumerate(rows)))

    def diagnostics(self, job, rows):
        with sqlite3.connect(self.path) as db:
            db.executemany("INSERT OR REPLACE INTO auto_diagnostics VALUES (?,?,?,?)", (
                (job, path, json.dumps(report, ensure_ascii=False), time.time()) for path, report in rows))
            db.execute("DELETE FROM auto_diagnostics WHERE rowid IN (SELECT rowid FROM "
                       "auto_diagnostics ORDER BY updated DESC LIMIT -1 OFFSET 500)")

    @staticmethod
    def _owned(db, token, owner):
        rows = db.execute("""SELECT id,payload FROM operations WHERE substr(id,1,12)=?
                            AND json_extract(payload,'$.chat_id')=? AND json_extract(payload,'$.user_id')=?
                            LIMIT 2""", (token, *owner)).fetchall()
        return rows[0] if len(rows) == 1 else None

    def resume(self, token, owner):
        with sqlite3.connect(self.path) as db:
            record = self._owned(db, token, owner)
            if not record:
                return None
            op = json.loads(record[1])
            if not op.get("scan_confirmed") or op.get("kind") != "scan":
                return None
            def read(kind):
                return (json.loads(row[0]) for row in db.execute(
                    "SELECT payload FROM file_rows WHERE operation_id=? AND kind=? ORDER BY position",
                    (record[0], kind)))
            items = list(read("inventory"))
            if not items or len(items) != op.get("scan_count"):
                return None
            # Only completed rows carry receipts. Failed searches can have large diagnostics.
            receipts = db.execute("""SELECT payload FROM file_rows
                                   WHERE operation_id=? AND kind='result' AND issue=0""", (record[0],))
            results = {r["video_path"]: r for r in (json.loads(row[0]) for row in receipts)
                       if r.get("status") == "completed"}
            intents = {r["video_path"]: r for r in read("intent")}
            return items, results, intents

    def _page(self, token, owner, page, limit, kind, *, lookahead=False):
        with sqlite3.connect(self.path) as db:
            record = self._owned(db, token, owner)
            if not record:
                return None, []
            identity = record[0]
            result = db.execute("""SELECT payload FROM file_rows WHERE operation_id=? AND kind=?
                                 ORDER BY issue DESC,position LIMIT ? OFFSET ?""",
                                (identity, kind, limit + int(lookahead), (page - 1) * limit))
            return record[1], [json.loads(row[0]) for row in result]

    def page(self, token, owner, page, limit=10, *, kind="result", lookahead=False):
        return self._page(token, owner, page, limit, kind, lookahead=lookahead)[1]

    def result_page(self, token, owner, page):
        payload, rows = self._page(token, owner, page, 10, "result", lookahead=True)
        op = json.loads(payload) if payload else {}
        summary = op.get("result") or {}
        can_resume = bool(op.get("scan_confirmed") and op.get("kind") == "scan"
                          and summary.get("can_resume", summary.get("unmatched_count", True)))
        return {"rows": rows[:10], "has_more": len(rows) > 10, "can_resume": can_resume}

    def save(self, operation: dict):
        value = {k: v for k, v in operation.items() if k not in {"task", "cancel_event", "session", "inventory"}}
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO operations VALUES (?,?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated=excluded.updated", (
                value["operation_id"], json.dumps(value, ensure_ascii=False), time.time(),
            ))
            if time.monotonic() >= self._prune_after:
                db.execute("DELETE FROM operations WHERE id IN "
                           "(SELECT id FROM operations ORDER BY updated DESC LIMIT -1 OFFSET 500)")
                self._prune_after = time.monotonic() + 300

    def get(self, operation_id: str) -> dict | None:
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT payload FROM operations WHERE id=?", (str(operation_id),)).fetchone()
        if row is None:
            return None
        value = json.loads(row[0])
        if value.get("state") in {"running", "awaiting_input", "cancelling"}:
            resume = value.get("scan_confirmed")
            value.update(state="interrupted", control="", stage="interrupted",
                         details={"caption_reply": ["resume", operation_id[:12]]} if resume else {},
                         status_text=("字幕任务因模块重启中断，已写入的字幕保留。" +
                             ("\n" + caption_reply_hint("resume") if resume else "可重新发起。")))
        return value
