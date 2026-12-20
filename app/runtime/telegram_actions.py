"""Receipts for Telegram actions that start outside an existing operation."""
from __future__ import annotations

import sqlite3
import time
import uuid
from dataclasses import dataclass
from threading import RLock


@dataclass(frozen=True)
class ActionReceipt:
    text: str
    operation_id: str = ""
    version: str = ""


class TelegramActions:
    """One choice per source message, even if Telegram never edits the keyboard."""

    def __init__(self, connection, lock):
        self._db = connection
        self._lock = lock
        self._instance = uuid.uuid4().hex
        self._db.execute("""
            CREATE TABLE IF NOT EXISTS telegram_action_receipts (
                chat_id INTEGER NOT NULL, user_id INTEGER NOT NULL, action_key TEXT NOT NULL,
                feedback TEXT NOT NULL, operation_id TEXT NOT NULL DEFAULT '',
                version TEXT NOT NULL DEFAULT '', pending_host TEXT NOT NULL DEFAULT '',
                expires REAL, PRIMARY KEY (chat_id, user_id, action_key)
            )
        """)

    def get(self, key):
        with self._lock:
            row = self._db.execute(
                "SELECT feedback, operation_id, version, pending_host, expires "
                "FROM telegram_action_receipts WHERE chat_id=? AND user_id=? AND action_key=?", key,
            ).fetchone()
            if not row:
                return None
            text, operation_id, version, pending_host, expires = row
            if expires is not None and expires <= time.time() and pending_host != self._instance:
                return None
            if pending_host and pending_host != self._instance:
                text = "上次操作结果待核对，请先查看当前状态。"
            return ActionReceipt(text, operation_id, version)

    def claim(self, key, progress, *, abandoned_after=None):
        """Return the existing receipt on replay. Claim before any network I/O."""
        with self._lock:
            now = time.time()
            expires = now + abandoned_after if abandoned_after else None
            changed = self._db.execute(
                "INSERT INTO telegram_action_receipts(chat_id,user_id,action_key,feedback,pending_host,expires) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(chat_id,user_id,action_key) DO UPDATE SET "
                "feedback=excluded.feedback, pending_host=excluded.pending_host, "
                "operation_id='', version='', expires=excluded.expires "
                "WHERE expires<=? AND pending_host!=excluded.pending_host",
                (*key, progress, self._instance, expires, now),
            ).rowcount
            if changed:
                return None
            return self.get(key) or ActionReceipt("请先核对上次操作结果。")

    def finish(self, key, text, *, operation_id="", version="", ttl=None):
        with self._lock:
            self._db.execute(
                "UPDATE telegram_action_receipts SET feedback=?,operation_id=?,version=?,"
                "pending_host='',expires=? WHERE chat_id=? AND user_id=? AND action_key=? AND pending_host=?",
                (text, operation_id, version, time.time() + ttl if ttl is not None else None, *key, self._instance),
            )

    def forget(self, key):
        with self._lock:
            self._db.execute(
                "DELETE FROM telegram_action_receipts WHERE chat_id=? AND user_id=? AND action_key=? "
                "AND pending_host IN ('',?)", (*key, self._instance),
            )


def actions_for(application):
    data = application.bot_data
    coordinator = data.get("telepiplex_interaction_coordinator")
    actions = getattr(coordinator, "telegram_actions", None)
    if isinstance(actions, TelegramActions):
        return actions
    # Standalone handlers without the Host coordinator still share a local guard.
    if "telepiplex_telegram_actions" not in data:
        data["telepiplex_telegram_actions"] = TelegramActions(
            sqlite3.connect(":memory:", isolation_level=None), RLock(),
        )
    return data["telepiplex_telegram_actions"]


def message_key(update, kind):
    message = getattr(getattr(update, "callback_query", None), "message", None)
    message_id = getattr(message, "message_id", None)
    if not isinstance(message_id, int):
        message_id = getattr(getattr(update, "effective_message", None), "message_id", None)
    if not isinstance(message_id, int):
        message_id = getattr(update, "update_id", None)
    return update.effective_chat.id, update.effective_user.id, f"{kind}:{message_id}"
