"""Keep Telegram delivery failures separate from the result of an action."""
from __future__ import annotations

import asyncio
import logging

from telegram.error import BadRequest


_LOGGER = logging.getLogger(__name__)


async def answer_button(query, text=None):
    try:
        async with asyncio.timeout(3):
            if text:
                await query.answer(text=text[:200])
            else:
                await query.answer()
    except Exception as exc:
        _LOGGER.warning("Telegram 按钮应答未送达 error_type=%s", type(exc).__name__)


class ProgressMessage:
    """Edit a single progress message, with a fresh reply as the final fallback."""

    def __init__(self, send, *, edit=None):
        self.send = send
        self.edit = edit

    @classmethod
    def for_update(cls, update):
        query = getattr(update, "callback_query", None)
        message = update.effective_message
        edit = getattr(query, "edit_message_text", None)
        if query is not None and edit is None:
            edit = getattr(message, "edit_text", None)
        return cls(message.reply_text, edit=edit)

    async def start(self, text):
        try:
            async with asyncio.timeout(3):
                if self.edit is not None:
                    await self.edit(text)
                else:
                    sent = await self.send(text)
                    if isinstance(getattr(sent, "message_id", None), int):
                        self.edit = getattr(sent, "edit_text", None)
        except Exception as exc:
            _LOGGER.warning("Telegram 进度提示未送达 error_type=%s", type(exc).__name__)

    async def finish(self, text, **kwargs):
        if self.edit is not None:
            try:
                await self.edit(text, **kwargs)
                return True
            except Exception as exc:
                if isinstance(exc, BadRequest) and "message is not modified" in str(exc).casefold():
                    return True
                _LOGGER.warning("Telegram 结果编辑未确认 error_type=%s", type(exc).__name__)
        try:
            await self.send(text, **kwargs)
            return True
        except Exception as exc:
            _LOGGER.warning("Telegram 结果回复未确认 error_type=%s", type(exc).__name__)
            return False
