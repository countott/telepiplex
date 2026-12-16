"""Search timeouts exercise the durable user gate and the original Telegram card."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests import test_interaction_handler as fixtures


class SearchTimeoutTest(unittest.IsolatedAsyncioTestCase):
    async def test_idle_caption_menu_releases_owner_even_if_worker_is_unreachable(self):
        from app.handlers.interaction_handler import operation_gate, FEATURE_SESSION_KEY

        record, _ = self.coordinator.accept_segment_report("caption", self.fixture.report(
            state="awaiting_input", stage="inventory_root_selection", control="exit",
            segment={"role": "caption", "presentation_kind": "text"}))
        self.application.bot_data[FEATURE_SESSION_KEY] = {
            (10, 1): {"operation_id": record.operation_id, "plugin_id": "caption"}}
        self.client.request.side_effect = TimeoutError()
        with patch("time.time", return_value=record.updated_at + 1801):
            await operation_gate(self.fixture.message_update("/s next"), self.context)
        self.assertIsNone(self.coordinator.active(10, 1))
        self.assertNotIn((10, 1), self.application.bot_data[FEATURE_SESSION_KEY])
        self.assertEqual(self.client.request.await_args.args[1]["action"], "exit")
        self.assertNotIn("搜索", self.coordinator.get(record.operation_id).status_text)

    async def test_other_feature_expiry_only_applies_to_idle_exitable_prompts(self):
        from app.runtime.search_timeouts import expire_interaction

        for user, (plugin, stage, control, expired) in enumerate((
            ("download", "authorization_mode", "exit", True),
            ("rename", "inventory_confirmation", "exit", True),
            ("sync", "config_section", "exit", True),
            ("rename", "metadata_confirmation", "cancel", False),
            ("rename", "metadata_confirmation", "exit", False),
            ("sync", "selection", "cancel", False),
            ("caption", "config_apply", "exit", False),
        ), 1):
            record = self.coordinator.report(plugin, self.fixture.report(
                operation_id=f"dialog-{user}", user_id=user, state="awaiting_input",
                stage=stage, control=control))
            self.assertFalse(await expire_interaction(self.application, record, now=record.updated_at+1799))
            self.assertEqual(await expire_interaction(self.application, record, now=record.updated_at+1800), expired)

    async def asyncSetUp(self):
        self.fixture = fixtures.InteractionHandlerTest()
        await self.fixture.asyncSetUp()
        self.coordinator = self.fixture.coordinator
        self.client = SimpleNamespace(request=AsyncMock(return_value={}))
        route = SimpleNamespace(plugin_id="search", client=self.client, manifest=SimpleNamespace(callbacks=("search",)))
        self.router = SimpleNamespace(plugin_route=lambda _: route, callback_route=lambda _: route)
        self.context = self.fixture.context(router=self.router)
        self.application = self.context.application

    async def asyncTearDown(self):
        await self.fixture.asyncTearDown()

    def start(self, state, stage, *, user=1, role="search", control=None):
        report = self.fixture.report(
            operation_id=f"op-{user}", user_id=user, state=state, stage=stage,
            control=control if control is not None else ("exit" if state == "awaiting_input" else "cancel"),
            segment={"role": role, "presentation_kind": "text"},
            details={"keyboard": [[{"text": "退出", "callback_data": "search:cancel:p1"}]],
                     "allow_running_callbacks": True},
        )
        record, segment = self.coordinator.accept_segment_report("search", report)
        self.coordinator.bind_segment_message(
            segment.segment_id, owner_plugin_id="search", generation=segment.generation,
            chat_id=10, message_id=100 + user, message_kind="text",
        )
        return record

    async def test_deadlines_close_original_segment_and_late_reports_cannot_reopen_it(self):
        from app.runtime.search_timeouts import expire_search
        from app.runtime.interaction_coordinator import InteractionError

        for user, (state, stage, seconds, role) in enumerate((
            ("awaiting_input", "query_input", 1800, "identity"),
            ("awaiting_input", "series_scope", 1800, "identity"),
            ("awaiting_input", "release_confirmation", 1800, "search"),
            ("running", "planning", 900, "identity"),
            ("running", "prowlarr_search", 900, "search"),
            ("cancelling", "prowlarr_search", 60, "search"),
        ), 1):
            with self.subTest(state=state, stage=stage):
                record = self.start(state, stage, user=user, role=role)
                await expire_search(self.application, record, now=record.updated_at + seconds - 1)
                self.assertEqual(self.coordinator.active(10, user), record)
                await expire_search(self.application, record, now=record.updated_at + seconds)
                terminal = self.coordinator.get(record.operation_id)
                self.assertEqual(terminal.state, "interrupted")
                self.assertIn("超时", terminal.status_text)
                self.assertEqual(terminal.control, "")
                self.assertFalse(terminal.details.get("keyboard"))
                self.assertFalse(terminal.details.get("allow_running_callbacks"))
                self.assertIsNone(self.coordinator.active(10, user))
                segment = self.coordinator.get_segment(record.active_segment_id)
                self.assertEqual(segment.business_revision, terminal.revision)
                self.assertEqual(segment.role, role)
                self.assertEqual(segment.projection["state"], "interrupted")
                self.assertEqual(self.context.bot.edit_message_text.await_args.kwargs["message_id"], 100 + user)
                with self.assertRaisesRegex(InteractionError, "terminal"):
                    self.coordinator.accept_segment_report("search", self.fixture.report(
                        operation_id=record.operation_id, user_id=user, revision=terminal.revision + 1,
                        segment={"role": role, "presentation_kind": "text"},
                    ))
                self.coordinator.report("download", self.fixture.report(operation_id=f"next-{user}", user_id=user))
                await expire_search(self.application, record, now=record.updated_at + 3600)
                self.assertEqual(self.coordinator.active(10, user).plugin_id, "download")
        self.assertEqual(self.client.request.await_count, 6)

    async def test_new_command_recovers_expired_input_even_when_search_rpc_is_unreachable(self):
        from app.handlers.interaction_handler import operation_gate, FEATURE_SESSION_KEY

        record = self.start("awaiting_input", "query_input", role="identity")
        self.application.bot_data[FEATURE_SESSION_KEY] = {
            (10, 1): {"operation_id": "op-1", "plugin_id": "search", "expires_at": record.updated_at + 1800},
            (10, 2): {"operation_id": "another", "plugin_id": "search"},
        }
        self.client.request.side_effect = TimeoutError()
        with patch("time.time", return_value=record.updated_at + 1801):
            await operation_gate(self.fixture.message_update("/m next"), self.context)
        self.assertIsNone(self.coordinator.active(10, 1))
        self.assertNotIn((10, 1), self.application.bot_data[FEATURE_SESSION_KEY])
        self.assertIn((10, 2), self.application.bot_data[FEATURE_SESSION_KEY])
        self.assertIn("超时", self.context.bot.edit_message_text.await_args.kwargs["text"])

    async def test_fresh_click_gets_its_own_grace_period_then_abandoned_claim_is_freed(self):
        from app.runtime.search_timeouts import expire_search

        record = self.start("awaiting_input", "release_selection")
        with patch("time.time", return_value=record.updated_at + 1799):
            claimed = self.coordinator.claim_segment_callback(
                "search", "op-1", message_id=101, segment_generation=1,
                callback_generation=1, callback_token="search:cancel:p1",
            )
        await expire_search(self.application, record, now=claimed.updated_at + 59)
        self.assertIsNotNone(self.coordinator.active(10, 1))
        await expire_search(self.application, record, now=claimed.updated_at + 60)
        self.assertIsNone(self.coordinator.active(10, 1))
        self.assertEqual(self.coordinator.get_segment(claimed.segment_id).callback_state, "idle")

    async def test_progress_handoffs_downloads_and_rollback_are_protected(self):
        from app.runtime.search_timeouts import expire_search

        old = self.start("running", "planning", role="identity")
        now = old.updated_at + 901
        with patch("time.time", return_value=now - 1):
            active, _ = self.coordinator.accept_segment_report("search", self.fixture.report(
                revision=2, segment={"role": "identity", "presentation_kind": "text"}))
        await expire_search(self.application, old, now=now)
        await expire_search(self.application, active, now=now)
        self.assertEqual(self.coordinator.active(10, 1), active)
        for n, (owner, state, stage) in enumerate((
            ("search", "handed_off", "submitting_download"),
            ("download", "running", "downloading"),
            ("rename", "rolling_back", "rollback"),
            ("search", "running", "config_apply"),
        ), 2):
            record = self.coordinator.report(owner, self.fixture.report(
                operation_id=f"op-{n}", user_id=n, state=state, stage=stage,
                next_plugin_id="download" if state == "handed_off" else "",
            ))
            await expire_search(self.application, record, now=now + 86400)
            self.assertEqual(self.coordinator.active(10, n), record)
        self.client.request.assert_not_awaited()

    async def test_watchdog_expires_without_user_input_despite_hung_cleanup_and_render(self):
        from app.runtime.search_timeouts import watch_search_timeouts

        with patch("time.time", return_value=100):
            self.start("cancelling", "planning")
        blocked = asyncio.Event()
        async def hang(*args, **kwargs):
            blocked.set()
            await asyncio.Event().wait()
        self.client.request.side_effect = hang
        self.context.bot.edit_message_text.side_effect = hang
        with patch("app.runtime.search_timeouts.CLEANUP_TIMEOUT", 0.03):
            worker = asyncio.create_task(watch_search_timeouts(self.application, interval=0.01))
            try:
                await asyncio.wait_for(blocked.wait(), timeout=1)
                self.assertIsNone(self.coordinator.active(10, 1))
                with patch("time.time", return_value=200):
                    self.start("running", "planning", user=2)
                async with asyncio.timeout(1):
                    while self.coordinator.active(10, 2):
                        await asyncio.sleep(0.01)
                self.assertFalse(worker.done())
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
