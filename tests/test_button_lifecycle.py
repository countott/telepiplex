import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from tests import test_interaction_handler as fixture_module


class ButtonLifecycleTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fixture = fixture_module.InteractionHandlerTest()
        await self.fixture.asyncSetUp()
        self.coordinator = self.fixture.coordinator
        self.route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
            client=SimpleNamespace(request=AsyncMock(return_value={})),
        )
        self.router = SimpleNamespace(
            plugin_route=lambda _plugin: self.route,
            callback_route=lambda _namespace: self.route,
        )
        self.context = self.fixture.context(router=self.router)

    async def asyncTearDown(self):
        from app.handlers.interaction_handler import drain_callback_feedback

        await drain_callback_feedback(self.context.application, timeout=0.1)
        await self.fixture.asyncTearDown()

    def native(self, *, kind="text", revision=1, **overrides):
        report = self.fixture.report(
            state="awaiting_input", stage="candidate_selection",
            status_text="请选择作品", control="cancel", revision=revision,
            segment={"role": "identity", "presentation_kind": kind},
            details={"keyboard": [[{
                "text": "作品", "callback_data": "search:select:p1:0",
            }]]},
        )
        report.update(overrides)
        record, segment = self.coordinator.accept_segment_report("search", report)
        if segment.message_id is None:
            segment = self.coordinator.bind_segment_message(
                segment.segment_id, owner_plugin_id="search",
                generation=segment.generation, chat_id=10,
                message_id=92, message_kind=kind,
            )
        return record, segment

    async def test_edition_feedback_follows_the_active_segment(self):
        from app.handlers.interaction_handler import _segment_callback_busy_text

        identity, results = SimpleNamespace(role="identity"), SimpleNamespace(role="search")
        self.assertEqual(_segment_callback_busy_text(identity, "search:edition:p:1:2"), "正在确认版本…")
        self.assertEqual(_segment_callback_busy_text(results, "search:edition:p:change"), "正在打开版本列表…")
        self.assertEqual(_segment_callback_busy_text(results, "search:edition:p:2:1"), "正在切换版本…")
        self.assertEqual(_segment_callback_busy_text(identity, "search:edition:p:2:p1"), "正在翻页…")
        self.assertEqual(_segment_callback_busy_text(results, "search:edition:p:all"), "正在显示全部片源…")
        self.assertEqual(_segment_callback_busy_text(results, "search:edition:p:2:back"), "正在返回结果…")

    async def test_release_navigation_keeps_callbacks_within_telegram_limit(self):
        from app.handlers.interaction_handler import (
            _decode_segment_callback, _encode_segment_callback, _segment_callback_busy_text,
        )

        segment = SimpleNamespace(role="search", generation=0xffff, callback_generation=0xfffff)
        plan_id = "0123456789"
        for token, expected in (
            (f"search:release_page:{plan_id}:2160p", "正在切换片源…"),
            (f"search:raw_page:{plan_id}:2", "正在翻页…"),
            (f"search:raw_sort:{plan_id}:category", "正在排序…"),
            (f"search:raw_path:{plan_id}:0", "正在打开下载确认页…"),
            (f"search:raw_back:{plan_id}", "正在返回搜索结果…"),
        ):
            with self.subTest(token=token):
                self.assertEqual(_segment_callback_busy_text(segment, token), expected)
                encoded = _encode_segment_callback(token, segment)
                self.assertLessEqual(len(encoded.encode()), 64)
                self.assertEqual(_decode_segment_callback(encoded)[0], token)

    def search_click(self, feature, segment):
        from app.handlers.interaction_handler import drain_callback_feedback, operation_gate, operation_markup
        from app.handlers.plugin_handler import dynamic_callback_gateway

        async def dispatch(method, request, **kwargs):
            self.assertEqual(method, "callback.dispatch")
            return await feature.callback(request)

        self.route.client.request.side_effect = dispatch

        async def click(text):
            record = self.coordinator.get(segment.operation_id)
            current = self.coordinator.get_active_segment(segment.operation_id)
            self.assertEqual((current.segment_id, current.message_id), (segment.segment_id, 92))
            markup = operation_markup(record, self.router, segment=current)
            data = next(b.callback_data for row in markup.inline_keyboard for b in row if b.text == text)
            update = self.fixture.callback_update(data, message_id=92)
            update.update_id += self.route.client.request.await_count
            await operation_gate(update, self.context)
            with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
                await dynamic_callback_gateway(update, self.context)
            await drain_callback_feedback(self.context.application, timeout=1)
            return data

        return click

    async def test_series_poster_and_candidate_grid_share_one_message_and_reject_old_buttons(self):
        import sys
        from pathlib import Path
        from app.handlers.interaction_handler import operation_gate, render_operation
        from app.runtime import poster_grid
        from tests.test_poster_grid import ImageResponse, jpeg_payload
        from telegram.ext import ApplicationHandlerStop

        root = Path(__file__).resolve().parents[1]
        with patch.object(sys, "path", [str(root / "features/search/src"), *sys.path]):
            from telepiplex_search.audit_transport import AuditRuntime
            from telepiplex_search.service import SearchFeature

        async def report(operation):
            record, _ = self.coordinator.accept_segment_report("search", operation)
            await render_operation(self.context.application, self.router, record)
            return {"accepted": True}

        feature = SearchFeature(config={}, host=SimpleNamespace(report_operation=report))
        feature.bind_runtime(AuditRuntime())
        initial = feature._new_operation(
            {"chat_id": 10, "user_id": 1}, state="awaiting_input", stage="candidate_selection",
            status_text="选择作品", control="exit", kind="search",
        )
        op_id = initial["operation_id"]
        feature.operations[op_id]["plan_id"] = "p1"
        totals = {season: 23 if season == 3 else 1 for season in range(1, 9)}
        candidates = [{
            "poster_url": f"https://img.example/back-{n}.jpg",
            "media_metadata": {
                "identity": {"chinese_title": name, "year": "2020", "content_kind": "series"},
                "placement": {"library_type": "series"},
                "items": [{"season_number": season, "episode_number": episode, "aired": "2020-01-01"}
                          for season, count in totals.items() for episode in range(1, count + 1)],
                "evidence": {"series_inventory": {"season_totals": totals}},
            },
        } for n, name in enumerate(("第一部", "第二部"))]
        stored = feature.plans["p1"] = {
            "owner": (10, 1), "operation_id": op_id, "candidates": [candidates[0]] * 5 + candidates,
            "plan": {"plan_id": "p1", "links_frozen": True},
        }
        original = feature._candidate_page("p1", stored, "1")["operation"]
        self.assertEqual([item["number"] for item in original["details"]["poster_items"]], [6, 7])
        record, segment = self.native(kind="photo", **original)
        click = self.search_click(feature, segment)
        bot = self.context.bot
        with patch.object(poster_grid, "urlopen", return_value=ImageResponse(
            jpeg_payload(), "https://img.example/poster.jpg",
        )) as fetch:
            await render_operation(self.context.application, self.router, record)
            grid = bot.edit_message_media.await_args.kwargs["media"].media.input_file_content
            first, second = [row[0]["text"] for row in original["details"]["keyboard"][:2]]
            old = await click(first)
            await feature.runtime.drain()
            self.assertEqual(self.coordinator.get(op_id).stage, "series_scope")
            self.assertNotEqual(bot.edit_message_media.await_args.kwargs["media"].media.input_file_content, grid)
            self.assertEqual(bot.edit_message_media.await_count, 2)
            season = await click("第三季")
            self.assertIn("第 3 季 · 共 23 集", self.coordinator.get(op_id).status_text)
            await click("下一页")
            await click("下一页")
            await click("返回选季")
            await click("第三季")
            self.assertEqual(bot.edit_message_media.await_count, 2)
            await click("重选作品")
            restored = self.coordinator.get(op_id)
            self.assertEqual(restored.details, original["details"])
            self.assertEqual(restored.status_text, original["status_text"])
            self.assertEqual(bot.edit_message_media.await_args.kwargs["media"].media.input_file_content, grid)
            self.assertEqual(bot.edit_message_media.await_count, 3)
            self.assertEqual(fetch.call_count, 2)
            for token in (old, season):
                with self.assertRaises(ApplicationHandlerStop):
                    await operation_gate(self.fixture.callback_update(token, message_id=92), self.context)
            await click(second)
            await feature.runtime.drain()
            self.assertEqual(self.coordinator.get(op_id).details["photo_url"], candidates[1]["poster_url"])
        self.assertTrue(all(c.kwargs["message_id"] == 92 for c in bot.edit_message_media.await_args_list))
        bot.send_message.assert_not_awaited()
        bot.send_photo.assert_not_awaited()
        bot.delete_message.assert_not_awaited()

    async def test_no_sites_finishes_on_the_existing_identity_photo_without_buttons(self):
        import sys
        from pathlib import Path
        from app.handlers.interaction_handler import render_operation

        root = Path(__file__).resolve().parents[1]
        with patch.object(sys, "path", [str(root / "features/search/src"), *sys.path]):
            from telepiplex_search.service import SearchFeature

        async def report(operation):
            record, _ = self.coordinator.accept_segment_report("search", operation)
            await render_operation(self.context.application, self.router, record)
            return {"accepted": True}

        feature = SearchFeature(config={}, host=SimpleNamespace(report_operation=report))
        initial = feature._new_operation(
            {"chat_id": 10, "user_id": 1}, state="running", stage="identity_confirmation",
            status_text="正在核对作品信息…", control="cancel", kind="search",
        )
        self.native(kind="photo", **initial)
        stored = feature.plans["p1"] = {"operation_id": initial["operation_id"]}
        caption = "绝望主妇 2004\n剧集｜第4季整季\nProwlarr 可用站点 0/25"
        await feature._stop_without_indexers("p1", stored, {
            "text": caption, "photo_url": "https://image.example/series.jpg",
        })
        bot = self.context.bot
        edit = bot.edit_message_media.await_args.kwargs
        self.assertEqual(edit["message_id"], 92)
        self.assertEqual(edit["media"].caption, caption + "\n已停止搜索。")
        self.assertEqual(edit["reply_markup"], {"inline_keyboard": []})
        bot.send_message.assert_not_awaited()
        bot.send_photo.assert_not_awaited()

    async def test_host_routes_resolution_tabs_and_preview_on_the_same_search_message(self):
        import sys
        from pathlib import Path
        from app.handlers.interaction_handler import operation_gate, operation_markup
        from telegram.ext import ApplicationHandlerStop

        root = Path(__file__).resolve().parents[1]
        with patch.object(sys, "path", [str(root / "features/search/src"), *sys.path]):
            from telepiplex_search.service import SearchFeature

        feature = SearchFeature(config={}, host=None)
        owner = {"chat_id": 10, "user_id": 1}
        initial = feature._new_operation(
            owner, state="awaiting_input", stage="release_selection",
            status_text="片源", control="exit", kind="search",
        )
        op_id = initial["operation_id"]
        feature.operations[op_id]["plan_id"] = "p1"
        stored = feature.plans["p1"] = {"owner": (10, 1), "operation_id": op_id, "selected_path": "/电影"}
        ranked = [
            {"title": f"Film.2026.{spec}", "size": n * 1024**3,
             "magnet_url": f"magnet:?xt=urn:btih:{n:040x}"}
            for n, spec in enumerate(("2160p.SDR", "1080p.DV.A", "1080p.DV.B"), 1)
        ]
        feature._display_ranked_releases(stored, ranked)
        report = feature._show_release_page("p1", stored)["operation"]
        _, segment = self.native(**report)

        click = self.search_click(feature, segment)
        old = await click("1080p")
        with self.assertRaises(ApplicationHandlerStop):
            await operation_gate(self.fixture.callback_update(old, message_id=92), self.context)
        await click("②")
        self.assertIn(ranked[2]["title"], self.coordinator.get(op_id).status_text)
        await click("返回结果")
        record = self.coordinator.get(op_id)
        markup = operation_markup(record, self.router, segment=self.coordinator.get_active_segment(op_id))
        self.assertEqual([button.text for row in markup.inline_keyboard for button in row],
                         ["2160p", "✓ 1080p", "①", "②", "退出"])
        await click("退出")
        self.assertIsNone(self.coordinator.active(10, 1))
        self.assertFalse(feature.plans)

    async def test_search_exit_feedback_does_not_claim_to_process_a_release(self):
        import sys
        from pathlib import Path
        from app.handlers.interaction_handler import drain_callback_feedback, operation_gate, operation_markup
        from app.handlers.plugin_handler import dynamic_callback_gateway
        from telegram.ext import ApplicationHandlerStop

        root = Path(__file__).resolve().parents[1]
        with patch.object(sys, "path", [str(root / "features" / name / "src")
                                        for name in ("search", "download")] + sys.path):
            from telepiplex_search.service import SearchFeature
            from telepiplex_download.service import DownloadFeature

        feature = SearchFeature(config={}, host=None)
        owner = {"chat_id": 10, "user_id": 1}
        initial = feature._new_operation(
            owner, state="awaiting_input", stage="release_confirmation",
            status_text="请核对原始片源", control="exit", kind="search",
        )
        op_id = initial["operation_id"]
        feature.operations[op_id]["plan_id"] = "p1"
        feature.plans["p1"] = {"owner": (10, 1), "operation_id": op_id}
        async def dispatch(method, request, **kwargs):
            self.assertEqual(method, "callback.dispatch")
            return await feature.callback(request)
        self.route.client.request.side_effect = dispatch
        record, segment = self.native(
            operation_id=op_id, stage="release_confirmation", control="exit",
            segment=initial["segment"],
            details={"keyboard": [[{"text": "退出", "callback_data": "search:cancel:p1"}]]},
        )
        callback = operation_markup(record, self.router, segment=segment).inline_keyboard[0][0].callback_data
        update = self.fixture.callback_update(callback, message_id=92)
        await operation_gate(update, self.context)
        claimed = self.coordinator.get_segment(segment.segment_id)
        self.assertIn("退出", claimed.callback_busy_text)
        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await dynamic_callback_gateway(update, self.context)
        await drain_callback_feedback(self.context.application, timeout=1)
        self.assertIsNone(self.coordinator.active(10, 1))
        self.assertEqual(self.coordinator.get_segment(segment.segment_id).callback_state, "idle")
        last = self.context.bot.edit_message_text.await_args.kwargs
        self.assertEqual(last["message_id"], 92)
        self.assertIn("已退出", last["text"])
        self.assertFalse((last["reply_markup"] or {}).get("inline_keyboard"))
        with self.assertRaises(ApplicationHandlerStop):
            await operation_gate(self.fixture.callback_update(callback, message_id=92), self.context)
        link = "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=梦响年代[第01-08集].Tantara.S01"
        await operation_gate(self.fixture.message_update("/m " + link), self.context)
        download = DownloadFeature(config={"save_directories": [{"name": "剧集", "path": "/Series"}]},
                                   host=None, client=None)
        result = await download.command(dict(owner, command="m", args=[link]))
        next_record, _ = self.coordinator.accept_segment_report("download", result["operation"])
        self.assertEqual(next_record.stage, "destination_selection")

    async def test_exit_with_lost_response_or_expired_plan_never_restores_old_keyboard(self):
        from app.handlers.interaction_handler import operation_gate, operation_markup, drain_callback_feedback
        from app.handlers.plugin_handler import dynamic_callback_gateway

        for index, failure in enumerate(("lost", "expired", "conflict", "offline")):
            with self.subTest(failure=failure):
                op_id = f"search-{failure}"
                msg_id = 300 + index
                report = self.fixture.report(
                    operation_id=op_id, state="awaiting_input", stage="release_confirmation", control="exit",
                    segment={"role": "search", "presentation_kind": "text"},
                    details={"keyboard": [[{"text": "退出", "callback_data": "search:cancel:p1"}]]},
                )
                record, segment = self.coordinator.accept_segment_report("search", report)
                segment = self.coordinator.bind_segment_message(
                    segment.segment_id, owner_plugin_id="search", generation=segment.generation,
                    chat_id=10, message_id=msg_id, message_kind="text",
                )
                data = operation_markup(record, self.router, segment=segment).inline_keyboard[0][0].callback_data
                update = self.fixture.callback_update(data, message_id=msg_id)

                async def dispatch(method, request, **kwargs):
                    if method == "operation.control":
                        return {}
                    if failure == "lost":
                        raise TimeoutError()
                    if failure == "conflict":
                        return {"actions": [], "operation": dict(report, state="cancelled", revision=2,
                            segment={"role": "identity", "presentation_kind": "photo"})}
                    return {"session": {"state": "close"}, "actions": [
                        {"kind": "send_message", "text": "搜索任务已过期"}]}

                self.route.client.request.side_effect = dispatch
                with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
                    await operation_gate(update, self.context)
                    with patch.object(self.router, "callback_route", return_value=None if failure == "offline" else self.route):
                        await dynamic_callback_gateway(update, self.context)
                await drain_callback_feedback(self.context.application, timeout=1)
                self.assertIsNone(self.coordinator.active(10, 1))
                self.assertEqual(self.coordinator.get_segment(segment.segment_id).callback_state, "idle")
                last = self.context.bot.edit_message_text.await_args.kwargs
                self.assertEqual(last["message_id"], msg_id)
                self.assertFalse((last["reply_markup"] or {}).get("inline_keyboard"))
                await operation_gate(self.fixture.message_update("/m next"), self.context)

    async def test_expired_telegram_ack_does_not_abort_search_cancel_or_lose_native_segment(self):
        from app.handlers.interaction_handler import operation_control_callback, operation_markup

        record, segment = self.native(state="running", stage="planning", details={})
        data = operation_markup(record, self.router, segment=segment).inline_keyboard[-1][0].callback_data
        update = self.fixture.callback_update(data, message_id=92)
        update.callback_query.answer.side_effect = TimeoutError()
        self.route.client.request.return_value = {"operation": self.fixture.report(
            state="cancelled", stage="planning", status_text="搜索已取消。", control="", revision=2,
            segment={"role": "identity", "presentation_kind": "text"},
        ), "actions": []}
        await operation_control_callback(update, self.context)
        self.assertIsNone(self.coordinator.active(10, 1))
        self.assertEqual(self.coordinator.get_segment(segment.segment_id).business_revision, 2)
        self.assertIn("已取消", self.context.bot.edit_message_text.await_args.kwargs["text"])

    async def test_control_timeout_recovers_even_if_cleanup_rpc_never_returns(self):
        from app.handlers.interaction_handler import operation_control_callback, operation_markup

        record, segment = self.native(state="running", stage="planning", details={})
        data = operation_markup(record, self.router, segment=segment).inline_keyboard[-1][0].callback_data
        async def dispatch(method, request, **kwargs):
            if request.get("timeout_reason"):
                await asyncio.Event().wait()
            raise TimeoutError()
        self.route.client.request.side_effect = dispatch
        with patch("app.runtime.search_timeouts.CLEANUP_TIMEOUT", 0.03):
            await asyncio.wait_for(operation_control_callback(
                self.fixture.callback_update(data, message_id=92), self.context), timeout=1)
        self.assertIsNone(self.coordinator.active(10, 1))
        self.assertEqual(self.coordinator.get("op-1").state, "interrupted")

    async def test_empty_search_control_response_does_not_keep_the_gate_active(self):
        from app.handlers.interaction_handler import operation_control_callback, operation_markup

        record, segment = self.native(state="running", stage="planning", details={})
        data = operation_markup(record, self.router, segment=segment).inline_keyboard[-1][0].callback_data
        await operation_control_callback(self.fixture.callback_update(data, message_id=92), self.context)
        self.assertIsNone(self.coordinator.active(10, 1))

    async def test_hung_busy_edit_cannot_hold_the_cancel_result_behind_a_render_lock(self):
        from app.handlers.interaction_handler import operation_control_callback, operation_markup, drain_callback_feedback

        record, segment = self.native(state="running", stage="planning", details={})
        data = operation_markup(record, self.router, segment=segment).inline_keyboard[-1][0].callback_data
        started, release = asyncio.Event(), asyncio.Event()

        async def edit(**kwargs):
            if "正在处理请求" in kwargs.get("text", ""):
                started.set()
                await release.wait()

        async def dispatch(*args, **kwargs):
            await asyncio.wait_for(started.wait(), 1)
            return {"actions": [], "operation": self.fixture.report(
                state="cancelled", status_text="已取消。", control="", revision=2,
                segment={"role": "identity", "presentation_kind": "text"},
            )}

        self.context.bot.edit_message_text.side_effect = edit
        self.route.client.request.side_effect = dispatch
        with patch("app.handlers.interaction_handler.SEGMENT_EDIT_TIMEOUT", 0.04, create=True):
            task = asyncio.create_task(operation_control_callback(
                self.fixture.callback_update(data, message_id=92), self.context))
            try:
                await asyncio.wait_for(started.wait(), 1)
                await asyncio.wait_for(asyncio.shield(task), 0.5)
            finally:
                release.set()
                await task
                await drain_callback_feedback(self.context.application, timeout=1)
        self.assertIsNone(self.coordinator.active(10, 1))
        self.assertEqual(self.context.bot.edit_message_text.await_args.kwargs["text"], "已取消。")

    async def test_finish_clears_busy_claim_even_if_callback_handler_never_returns(self):
        record, segment = self.native()
        self.coordinator.claim_segment_callback(
            "search", record.operation_id, message_id=92, segment_generation=segment.generation,
            callback_generation=1, callback_token="search:select:p1:0",
        )
        _, closed = self.coordinator.accept_segment_report("search", self.fixture.report(
            state="cancelled", control="", revision=2,
            segment={"role": "identity", "presentation_kind": "text"},
        ))
        self.assertEqual(closed.callback_state, "idle")
        self.assertEqual(closed.callback_token, "")
        self.assertEqual(self.coordinator.get_segment(segment.segment_id), closed)

    async def test_historical_message_host_control_cannot_dispatch(self):
        from app.handlers.interaction_handler import operation_control_callback, operation_markup

        record, segment = self.native()
        markup = operation_markup(record, self.router, segment=segment)
        callback = markup.inline_keyboard[-1][0].callback_data
        update = self.fixture.callback_update(callback, message_id=11)
        with patch("app.handlers.plugin_handler.handle_feature_result", new=AsyncMock()):
            await operation_control_callback(update, self.context)
        self.route.client.request.assert_not_awaited()

    async def test_current_host_control_consumes_exact_keyboard_generation(self):
        from app.handlers.interaction_handler import operation_control_callback, operation_markup

        record, segment = self.native()
        callback = operation_markup(record, self.router, segment=segment).inline_keyboard[-1][0].callback_data
        self.assertNotEqual(callback, "host-operation:cancel:op-1")
        update = self.fixture.callback_update(callback, message_id=92)
        self.route.client.request.return_value = {"operation": self.fixture.report(
            state="cancelling", revision=2, status_text="正在取消。",
            segment={"role": "identity", "presentation_kind": "text"},
        ), "actions": []}
        await operation_control_callback(update, self.context)
        await operation_control_callback(update, self.context)
        self.route.client.request.assert_awaited_once()

    async def test_busy_writer_serializes_with_latest_projection(self):
        from app.handlers.interaction_handler import render_operation, schedule_callback_feedback

        for kind in ("text", "photo"):
            with self.subTest(kind=kind):
                # Each subcase uses a separate coordinator fixture.
                if kind == "photo":
                    await self.fixture.asyncTearDown()
                    await self.fixture.asyncSetUp()
                    self.coordinator = self.fixture.coordinator
                    self.context = self.fixture.context(router=self.router)
                record, segment = self.native(kind=kind)
                self.coordinator.record_segment_rendered(
                    segment.segment_id, owner_plugin_id="search",
                    generation=segment.generation, business_revision=1,
                    projection_hash=segment.projection_hash,
                )
                claimed = self.coordinator.claim_segment_callback(
                    "search", "op-1", message_id=92,
                    segment_generation=segment.generation, callback_generation=1,
                    callback_token="search:select:p1:0",
                    busy_text="正在确认媒体身份…",
                )
                started, release = asyncio.Event(), asyncio.Event()
                visible = []

                async def edit(**kwargs):
                    text = kwargs.get("text", kwargs.get("caption"))
                    if text == "正在确认媒体身份…":
                        started.set()
                        await release.wait()
                    visible.append(text)

                self.context.bot.edit_message_text.side_effect = edit
                self.context.bot.edit_message_caption.side_effect = edit
                task = schedule_callback_feedback(
                    self.fixture.callback_update("unused", message_id=92),
                    self.context.application, record, claimed,
                )
                await asyncio.wait_for(started.wait(), timeout=1)
                self.coordinator.release_segment_callback(
                    "search", "op-1", message_id=92,
                    segment_generation=claimed.generation,
                    callback_generation=claimed.callback_generation,
                    callback_token="search:select:p1:0",
                )
                pending = asyncio.create_task(render_operation(
                    self.context.application, self.router,
                    self.coordinator.get("op-1"),
                ))
                await asyncio.sleep(0)
                serialized = not pending.done()
                release.set()
                await asyncio.wait_for(asyncio.gather(task, pending), timeout=1)
                self.assertTrue(serialized, "busy and business projections used concurrent writers")
                self.assertEqual(visible[-1], "请选择作品")

    async def test_obsolete_busy_feedback_does_not_edit_released_keyboard(self):
        from app.handlers.interaction_handler import schedule_callback_feedback

        record, segment = self.native()
        claimed = self.coordinator.claim_segment_callback(
            "search", "op-1", message_id=92, segment_generation=segment.generation,
            callback_generation=1, callback_token="search:select:p1:0",
        )
        self.coordinator.release_segment_callback(
            "search", "op-1", message_id=92, segment_generation=segment.generation,
            callback_generation=claimed.callback_generation, callback_token="search:select:p1:0",
        )
        task = schedule_callback_feedback(
            self.fixture.callback_update("unused", message_id=92),
            self.context.application, record, claimed,
        )
        await task
        texts = [call.kwargs["text"] for call in self.context.bot.edit_message_text.await_args_list]
        self.assertNotIn("正在确认媒体身份…", texts)

    def test_processing_projection_never_reuses_awaiting_choice_buttons(self):
        from app.handlers.interaction_handler import operation_markup

        record, segment = self.native(state="running", stage="identity_confirmation")
        markup = operation_markup(record, self.router, segment=segment)
        callbacks = [button.callback_data for row in markup.inline_keyboard for button in row]
        self.assertFalse(any("search:select:" in callback for callback in callbacks))

    async def test_callback_result_is_accepted_before_claim_release(self):
        from app.handlers.interaction_handler import operation_gate, operation_markup
        from app.handlers.plugin_handler import dynamic_callback_gateway

        record, segment = self.native()
        data = operation_markup(record, self.router, segment=segment).inline_keyboard[0][0].callback_data
        update = self.fixture.callback_update(data, message_id=92)
        accepted_while_busy = []

        async def accept(*_args):
            accepted_while_busy.append(self.coordinator.get_active_segment("op-1").callback_state)

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True), patch(
            "app.handlers.plugin_handler.handle_feature_result", side_effect=accept,
        ):
            await operation_gate(update, self.context)
            await dynamic_callback_gateway(update, self.context)
        self.assertEqual(accepted_while_busy, ["busy"])

    async def test_old_generation_repairs_current_card_without_removing_new_choices(self):
        from app.handlers.interaction_handler import operation_gate, operation_markup
        from telegram.ext import ApplicationHandlerStop

        record, segment = self.native()
        self.coordinator.record_segment_rendered(
            segment.segment_id, owner_plugin_id="search", generation=segment.generation,
            business_revision=1, projection_hash=segment.projection_hash,
        )
        update = self.fixture.callback_update("~1.ff~search:select:p1:0", message_id=92)
        with self.assertRaises(ApplicationHandlerStop):
            await operation_gate(update, self.context)
        self.context.bot.edit_message_text.assert_awaited_once()
        markup = self.context.bot.edit_message_text.await_args.kwargs["reply_markup"]
        self.assertEqual(
            markup.to_dict(), operation_markup(record, self.router, segment=segment).to_dict(),
        )
        self.context.bot.edit_message_reply_markup.assert_not_awaited()

    async def test_terminal_old_feature_callback_is_answered_and_cleans_its_own_message(self):
        from app.handlers.interaction_handler import operation_gate
        from telegram.ext import ApplicationHandlerStop

        record, segment = self.native()
        self.native(revision=2, state="completed", stage="completed", control="", details={})
        update = self.fixture.callback_update("~1.1~search:select:p1:0", message_id=92)
        with self.assertRaises(ApplicationHandlerStop):
            await operation_gate(update, self.context)
        update.callback_query.answer.assert_awaited_once()
        self.context.bot.edit_message_reply_markup.assert_awaited_once()
        self.assertEqual(self.context.bot.edit_message_reply_markup.await_args.kwargs["message_id"], 92)
        self.route.client.request.assert_not_awaited()

    async def test_replaced_message_double_failure_stays_pending_until_retry(self):
        from app.handlers.interaction_handler import _discard_replaced_segment_message
        from app.runtime.message_cleanup import deliver_message_cleanup

        record, segment = self.native()
        claimed = self.coordinator.claim_segment_replacement_delivery(
            segment.segment_id, owner_plugin_id="search", generation=segment.generation,
            chat_id=10, expected_message_id=92, expected_message_kind="text",
        )
        self.assertIsNotNone(claimed)
        self.coordinator.replace_segment_message(
            segment.segment_id, owner_plugin_id="search", generation=segment.generation,
            chat_id=10, expected_message_id=92, expected_message_kind="text",
            message_id=93, message_kind="photo",
        )
        self.context.bot.delete_message.side_effect = RuntimeError("delete failed")
        self.context.bot.edit_message_reply_markup.side_effect = RuntimeError("clear failed")
        with patch("app.handlers.interaction_handler._log") as log:
            await _discard_replaced_segment_message(
                self.context.application, 10, 92, operation_id="op-1",
            )
        pending = self.coordinator.get_message_cleanup("op-1", 92)
        self.assertEqual(pending.state, "pending")
        self.assertGreater(pending.attempt_count, 0)
        self.assertFalse(any("已清理其按钮" in str(call) for call in log.call_args_list))
        self.context.bot.delete_message.side_effect = None
        self.context.bot.delete_message.return_value = True
        self.assertTrue(await deliver_message_cleanup(self.context.application, pending))
        self.assertEqual(self.coordinator.get_message_cleanup("op-1", 92).state, "completed")

    async def test_cancelled_host_control_releases_claim_after_render_lock(self):
        from app.handlers.interaction_handler import operation_control_callback, operation_markup, operation_render_lock

        record, segment = self.native()
        data = operation_markup(record, self.router, segment=segment).inline_keyboard[-1][0].callback_data
        dispatched = asyncio.Event()

        async def dispatch(*_args, **_kwargs):
            dispatched.set()
            return {}

        self.route.client.request.side_effect = dispatch
        lock = operation_render_lock(self.context.application, "op-1")
        await lock.acquire()
        with patch("app.handlers.plugin_handler.handle_feature_result", new=AsyncMock()):
            task = asyncio.create_task(operation_control_callback(
                self.fixture.callback_update(data, message_id=92), self.context,
            ))
            await asyncio.wait_for(dispatched.wait(), timeout=1)
            task.cancel()
            await asyncio.sleep(0)
            lock.release()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=1)
        self.assertEqual(self.coordinator.get_active_segment("op-1").callback_state, "idle")

    def test_long_operation_id_retains_versioned_host_control(self):
        from app.handlers.interaction_handler import operation_markup, _CONTROL_RE

        record, segment = self.native(operation_id="a" * 40, control="rollback", details={})
        markup = operation_markup(record, self.router, segment=segment)
        self.assertIsNotNone(markup)
        data = markup.inline_keyboard[-1][0].callback_data
        self.assertLessEqual(len(data.encode()), 64)
        self.assertIsNotNone(_CONTROL_RE.fullmatch(data))

    async def test_initial_send_bind_failure_cleans_known_orphan(self):
        from app.handlers.interaction_handler import render_operation

        record, segment = self.coordinator.accept_segment_report("search", self.fixture.report(
            state="awaiting_input", stage="candidate_selection",
            segment={"role": "identity", "presentation_kind": "text"},
            details={"keyboard": [[{"text": "作品", "callback_data": "search:select:p1:0"}]]},
        ))
        self.context.bot.send_message.return_value = SimpleNamespace(message_id=92)
        self.context.bot.delete_message.return_value = True
        with patch.object(self.coordinator, "bind_segment_message", return_value=None):
            await render_operation(self.context.application, self.router, record)
        self.context.bot.delete_message.assert_awaited_once_with(chat_id=10, message_id=92)
        self.assertEqual(self.coordinator.get_message_cleanup("op-1", 92).state, "completed")

    async def test_terminal_projection_acknowledges_its_cleanup_without_second_api_call(self):
        from app.handlers.interaction_handler import render_operation
        from app.runtime.message_cleanup import MessageCleanupWorker

        self.native()
        record, _segment = self.native(revision=2, state="completed", stage="completed", control="", details={})
        await render_operation(self.context.application, self.router, record)
        pending = self.coordinator.get_message_cleanup("op-1", 92)
        self.assertEqual(pending.state, "completed")
        worker = MessageCleanupWorker(self.context.application, self.coordinator)
        self.assertEqual(await worker.run_once(now=pending.next_retry_at + 100), 0)
        self.context.bot.edit_message_reply_markup.assert_not_awaited()

    async def test_restart_snapshot_releases_only_orphaned_claim_and_renders_current_choices(self):
        from pathlib import Path
        from app.runtime.interaction_coordinator import InteractionCoordinator
        from app.handlers.interaction_handler import recover_active_operations

        record, segment = self.native()
        self.coordinator.claim_segment_callback(
            "search", "op-1", message_id=92, segment_generation=segment.generation,
            callback_generation=segment.callback_generation, callback_token="search:select:p1:0",
        )
        self.coordinator.close()
        self.coordinator = self.fixture.coordinator = InteractionCoordinator(Path(self.fixture.temp.name) / "host.db")
        self.context = self.fixture.context(router=self.router)
        self.route.client.request.return_value = {"operations": [self.fixture.report(
            state="awaiting_input", stage="candidate_selection", status_text="请选择恢复后的作品",
            revision=2, segment={"role": "identity", "presentation_kind": "text"},
            details=dict(record.details),
        )]}
        await recover_active_operations(self.context.application, self.router, self.coordinator)
        self.assertEqual(self.coordinator.get_active_segment("op-1").callback_state, "idle")
        edit = self.context.bot.edit_message_text.await_args.kwargs
        self.assertEqual(edit["text"], "请选择恢复后的作品")
        self.assertTrue(edit["reply_markup"].inline_keyboard)

    async def test_migrated_nonowner_cursor_cannot_overwrite_current_message(self):
        from app.handlers.interaction_handler import render_operation

        record, _segment = self.native()
        with patch.object(self.coordinator, "owns_message", return_value=False):
            await render_operation(self.context.application, self.router, record)
        self.context.bot.edit_message_text.assert_not_awaited()
        self.context.bot.edit_message_caption.assert_not_awaited()
        self.context.bot.edit_message_reply_markup.assert_not_awaited()
