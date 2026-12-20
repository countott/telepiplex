import asyncio
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


class FakeManager:
    def __init__(self):
        self.calls = []
        self.router = Mock()
        self.candidates = []
        self.updates = []
        self.configurations = []
        self.configs = {
            "search": {
                "ai": {"api_key": "kept-secret", "model": "old-model"},
                "search": {"prowlarr": {"base_url": "http://old"}},
            }
        }

    async def _operation(self, name, value):
        self.calls.append((name, value))
        return SimpleNamespace(
            state={"disable": "disabled", "remove": "removed"}.get(name, "active"),
            plugin_id=str(value).split("@", 1)[0],
            version="1.0.0",
            message=f"{name} complete",
            details={},
        )

    async def install(self, value):
        return await self._operation("install", value)

    async def update(self, value):
        return await self._operation("update", value)

    async def enable(self, value):
        return await self._operation("enable", value)

    async def disable(self, value):
        return await self._operation("disable", value)

    async def rollback(self, value):
        return await self._operation("rollback", value)

    async def remove(self, value):
        return await self._operation("remove", value)

    def status(self, value):
        self.calls.append(("status", value))
        return {"plugin_id": value, "state": "active", "version": "1.0.0"}

    def doctor(self):
        self.calls.append(("doctor", None))
        return [{"plugin_id": "echo", "state": "active", "version": "1.0.0"}]

    async def available_plugins(self):
        return list(self.candidates)

    async def available_updates(self):
        return list(self.updates)

    def config(self, plugin_id):
        return {"plugin_id": plugin_id, "config": deepcopy(self.configs[plugin_id])}

    async def configure(self, plugin_id, value, should_cancel=None):
        self.configurations.append((plugin_id, deepcopy(value)))
        self.configs[plugin_id] = deepcopy(value)
        return SimpleNamespace(
            state="active", plugin_id=plugin_id, version="1.0.1",
            message="Feature configuration saved and reloaded",
            details={"restarted": True},
        )

    def config_state(self, plugin_id):
        return {
            "plugin_id": plugin_id,
            "state": "configurable",
            "configurable": True,
            "command": "configure_echo",
        }


class PluginHandlerTest(unittest.IsolatedAsyncioTestCase):
    async def test_remove_names_dependent_modules_and_keeps_raw_error_out_of_chat(self):
        from app.handlers.plugin_handler import plugin_command
        from app.runtime.plugin_manager import PluginOperationError

        update, context, manager = self._request(["remove", "download"])
        manager.remove = AsyncMock(side_effect=PluginOperationError(
            "required_by_plugin", "internal error", {"dependents": ["search", "rename"]},
        ))
        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_command(update, context)
        message = update.effective_message.reply_text.await_args.args[0]
        self.assertIn("媒体搜索、媒体整理", message)
        self.assertIn("停用", message)
        self.assertNotIn("required_by_plugin", message)
        self.assertNotIn("internal error", message)

    def _request(self, args, user_id=1):
        update = Mock()
        update.update_id = 99
        update.effective_user.id = user_id
        update.effective_chat.id = 10
        update.effective_message.text = "/plugin " + " ".join(args)
        update.effective_message.reply_text = AsyncMock()
        update.callback_query = None
        manager = FakeManager()
        context = Mock()
        context.args = args
        context.user_data = {}
        context.application.bot_data = {"telepiplex_plugin_manager": manager}
        return update, context, manager

    def _native_callback_request(self, *, encoded=True):
        from app.handlers.interaction_handler import COORDINATOR_KEY, ROUTER_KEY, operation_markup
        from app.runtime.interaction_coordinator import InteractionCoordinator

        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        coordinator = InteractionCoordinator(Path(tmpdir.name) / "host.db")
        self.addCleanup(coordinator.close)
        record, segment = coordinator.accept_segment_report("search", {
            "operation_id": "op-native-feedback", "chat_id": 10, "user_id": 1,
            "state": "awaiting_input", "stage": "release_selection", "revision": 2,
            "status_text": "请选择当前片源", "control": "exit",
            "details": {"keyboard": [[{"text": "当前片源", "callback_data": "search:release:p1:current"}]]},
            "segment": {"role": "search", "presentation_kind": "text"},
        })
        segment = coordinator.bind_segment_message(
            segment.segment_id, owner_plugin_id="search", generation=segment.generation,
            chat_id=10, message_id=55,
        )
        update, context, manager = self._request([], user_id=1)
        route = SimpleNamespace(plugin_id="search", manifest=SimpleNamespace(callbacks=("search",)))
        router = Mock()
        router.plugin_route.return_value = route
        context.application.bot_data.update({COORDINATOR_KEY: coordinator, ROUTER_KEY: router})
        markup = operation_markup(record, router, segment=segment)
        surface = {"text": record.status_text, "reply_markup": markup}
        message = SimpleNamespace(message_id=55, photo=[], reply_text=AsyncMock())

        async def edit_text(text=None, **kwargs):
            surface.update(text=text, reply_markup=kwargs.get("reply_markup"))
            return message

        async def edit_markup(*, reply_markup):
            surface["reply_markup"] = reply_markup
            return message

        update.effective_message = message
        update.callback_query = SimpleNamespace(
            data=(markup.inline_keyboard[0][0].callback_data if encoded else "search:release:p1:current"),
            message=message, answer=AsyncMock(),
            edit_message_text=AsyncMock(side_effect=edit_text),
            edit_message_reply_markup=AsyncMock(side_effect=edit_markup),
        )
        async def edit_media(*, media, **kwargs):
            surface.update(text=media.caption, reply_markup=kwargs.get("reply_markup"))
            return message

        message.edit_text = update.callback_query.edit_message_text
        message.edit_reply_markup = update.callback_query.edit_message_reply_markup
        message.edit_media = AsyncMock(side_effect=edit_media)
        message.reply_photo = AsyncMock(return_value=SimpleNamespace(message_id=56))
        context.application.bot = SimpleNamespace(
            edit_message_text=AsyncMock(side_effect=edit_text),
            edit_message_reply_markup=AsyncMock(side_effect=edit_markup),
        )
        return update, context, route, coordinator, record, surface

    async def test_native_result_validation_feedback_preserves_current_projection(self):
        from app.handlers.plugin_handler import handle_feature_result

        invalid_results = (
            {"actions": [], "operation": "invalid"},
            {"actions": [], "operation": {"operation_id": "op-native-feedback", "chat_id": 20,
                "user_id": 1, "state": "running", "stage": "planning", "revision": 3}},
            {"actions": "invalid"},
            {"actions": [{"kind": "run_shell", "text": "invalid"}]},
            {"actions": [], "session": {"state": "invalid"}},
            {"actions": [], "config_patch": ["invalid"]},
        )
        for encoded in (True, False):
            for result in invalid_results:
                with self.subTest(encoded=encoded, result=result):
                    update, context, route, coordinator, record, surface = self._native_callback_request(encoded=encoded)
                    before = dict(surface)
                    await handle_feature_result(update, context, route, result)
                    self.assertEqual(surface, before)
                    update.callback_query.edit_message_text.assert_not_awaited()
                    update.callback_query.edit_message_reply_markup.assert_not_awaited()
                    self.assertEqual(coordinator.get(record.operation_id).status_text, "请选择当前片源")
                    self.assertTrue(update.callback_query.answer.await_count or update.effective_message.reply_text.await_count)

    async def test_missing_callback_route_repairs_current_native_keyboard(self):
        from app.handlers.plugin_handler import dynamic_callback_gateway

        update, context, route, coordinator, record, surface = self._native_callback_request()
        context.application.bot_data["telepiplex_plugin_router"].callback_route.return_value = None
        before = dict(surface)
        with (
            patch("app.handlers.plugin_handler.init.check_user", return_value=True),
            patch("app.handlers.plugin_handler.callback_dispatch_data", return_value="search:release:p1:old"),
            patch("app.handlers.plugin_handler.release_callback_dispatch", AsyncMock(return_value=None)),
        ):
            await dynamic_callback_gateway(update, context)
        self.assertEqual(surface, before)
        update.callback_query.edit_message_reply_markup.assert_not_awaited()
        context.application.bot.edit_message_text.assert_awaited_once()

    async def test_native_actions_without_operation_only_send_independent_feedback(self):
        from app.handlers.plugin_handler import handle_feature_result

        for kind in ("edit_message", "edit_photo", "send_message", "send_photo"):
            with self.subTest(kind=kind):
                update, context, route, coordinator, record, surface = self._native_callback_request()
                before = dict(surface)
                data = {"keyboard": [[{"text": "旧重试", "callback_data": "search:retry:p1"}]]}
                if kind.endswith("photo"):
                    data["photo_url"] = "https://fixtures.invalid/old.jpg"

                await handle_feature_result(update, context, route, {
                    "actions": [{"kind": kind, "text": "无法验证该候选，请重试。", "data": data}],
                    "session": {"state": "close"},
                })

                self.assertEqual(surface, before)
                current = coordinator.get(record.operation_id)
                self.assertEqual((current.state, current.revision), ("awaiting_input", 2))
                update.effective_message.edit_text.assert_not_awaited()
                update.effective_message.edit_media.assert_not_awaited()
                update.callback_query.edit_message_reply_markup.assert_not_awaited()
                update.effective_message.reply_text.assert_awaited_once_with("无法验证该候选，请重试。")
                update.effective_message.reply_photo.assert_not_awaited()

    def test_direct_feature_markup_deduplicates_terminal_controls(self):
        from app.handlers.plugin_handler import _keyboard_markup

        route = SimpleNamespace(
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        markup = _keyboard_markup(route, {
            "keyboard": [[
                {
                    "text": "取消",
                    "callback_data": "search:cancel:p1",
                },
                {
                    "text": "退出",
                    "callback_data": "search:cancel:p1",
                },
            ]],
        })

        self.assertEqual(
            [
                (button.text, button.callback_data)
                for row in markup.inline_keyboard
                for button in row
            ],
            [("取消", "search:cancel:p1")],
        )

    async def test_invalid_action_logs_safe_reason_and_correlation_fields(self):
        from app.handlers import plugin_handler
        from app.handlers.plugin_handler import _render_actions

        update, context, _manager = self._request([], user_id=1)
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        operation = SimpleNamespace(operation_id="op-render-1")
        logger = Mock()

        with patch.object(plugin_handler.init, "logger", logger):
            rendered, message_id, message_kind = await _render_actions(
                update,
                context,
                route,
                {
                    "actions": [{
                        "kind": "send_message",
                        "text": "access_token=must-not-leak",
                        "data": {
                            "keyboard": [[{
                                "text": "选择",
                                "callback_data": "search:select:1",
                            }]],
                            "candidate_key": "internal-secret",
                        },
                    }],
                },
                operation_record=operation,
            )

        self.assertEqual((rendered, message_id, message_kind), (
            False,
            None,
            None,
        ))
        message = logger.warning.call_args.args[0]
        self.assertIn("event=feature.response_invalid", message)
        self.assertIn("reason=action_data_invalid", message)
        self.assertIn("plugin_id=search", message)
        self.assertIn("operation_id=op-render-1", message)
        self.assertIn("update_id=99", message)
        self.assertIn("chat_id=10", message)
        self.assertIn("user_id=1", message)
        self.assertNotIn("must-not-leak", message)
        self.assertNotIn("internal-secret", message)

    async def test_operation_report_conflict_logs_submitted_and_active_ids(self):
        from app.handlers import plugin_handler
        from app.handlers.plugin_handler import handle_feature_result

        update, context, _manager = self._request([], user_id=1)
        coordinator = Mock()
        coordinator.report.side_effect = RuntimeError(
            "operation already owns this user "
            "access_token=must-not-leak"
        )
        coordinator.active.return_value = SimpleNamespace(
            operation_id="op-active",
            state="awaiting_input",
            revision=7,
        )
        context.application.bot_data[
            "telepiplex_interaction_coordinator"
        ] = coordinator
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        logger = Mock()

        with patch.object(plugin_handler.init, "logger", logger):
            await handle_feature_result(
                update,
                context,
                route,
                {
                    "actions": [],
                    "operation": {
                        "operation_id": "op-submitted",
                        "chat_id": 10,
                        "user_id": 1,
                        "state": "running",
                        "stage": "planning",
                        "revision": 1,
                    },
                },
            )

        message = logger.warning.call_args.args[0]
        self.assertIn(
            "event=feature.operation_report_rejected",
            message,
        )
        self.assertIn("operation_id=op-submitted", message)
        self.assertIn("active_operation_id=op-active", message)
        self.assertIn("active_revision=7", message)
        self.assertIn("update_id=99", message)
        self.assertNotIn("must-not-leak", message)

    async def test_central_config_forwards_only_selected_fields_without_stale_snapshot(self):
        from app.handlers.plugin_handler import handle_feature_result

        update, context, manager = self._request([], user_id=1)
        manager.central_config_enabled = True
        manager.configure_patch = AsyncMock(return_value=SimpleNamespace(details={}))
        manager.config = Mock(side_effect=AssertionError("central edits must not fetch a stale complete config"))
        route = SimpleNamespace(plugin_id="search", manifest=SimpleNamespace(callbacks=("search",)))

        await handle_feature_result(update, context, route, {
            "actions": [], "config_patch": {"metadata": {"tmdb": {"api_key": "new-secret"}}},
        })

        manager.configure_patch.assert_awaited_once_with(
            "search", {"metadata": {"tmdb": {"api_key": "new-secret"}}}, should_cancel=None,
        )
        self.assertEqual(manager.configurations, [])
        self.assertNotIn("new-secret", str(update.effective_message.reply_text.await_args_list))

    async def test_feature_config_patch_is_merged_and_reloaded_by_host(self):
        from app.handlers.plugin_handler import handle_feature_result

        update, context, manager = self._request([], user_id=1)
        context.application.bot_data["telepiplex_plugin_sessions"] = {
            (10, 1): {"plugin_id": "search", "expires_at": 9999999999},
        }
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        result = {
            "actions": [],
            "session": {"state": "close"},
            "config_patch": {"ai": {"model": "new-model"}},
        }

        await handle_feature_result(update, context, route, result)

        self.assertEqual(manager.configurations, [(
            "search",
            {
                "ai": {"api_key": "kept-secret", "model": "new-model"},
                "search": {"prowlarr": {"base_url": "http://old"}},
            },
        )])
        self.assertNotIn("telepiplex_plugin_sessions", context.application.bot_data)
        message = update.effective_message.reply_text.await_args.args[0]
        self.assertEqual(message, "配置已更新。")
        self.assertNotIn("kept-secret", message)

    async def test_central_save_feedback_reports_actual_switched_consumers(self):
        from app.handlers.plugin_handler import handle_feature_result

        for affected, expected in ((["sync"], "设置已生效。"), ([], "设置已保存。")):
            with self.subTest(affected=affected):
                update, context, manager = self._request([], user_id=1)
                manager.central_config_enabled = True
                manager.configure_patch = AsyncMock(return_value=SimpleNamespace(details={
                    "affected_plugins": affected, "api_key": "result-secret",
                }))
                route = SimpleNamespace(plugin_id="search", manifest=SimpleNamespace(callbacks=("search",)))
                await handle_feature_result(update, context, route, {
                    "actions": [], "config_patch": {"metadata": {"tmdb": {"api_key": "new-secret"}}},
                })
                message = update.effective_message.reply_text.await_args.args[0]
                self.assertEqual(message, expected)
                self.assertNotIn("search", message)
                self.assertNotIn("new-secret", message)
                self.assertNotIn("result-secret", message)

    async def test_successful_feature_config_patch_completes_operation(self):
        from app.runtime.interaction_coordinator import InteractionCoordinator
        from app.handlers.plugin_handler import handle_feature_result

        with tempfile.TemporaryDirectory() as tmpdir:
            coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
            self.addCleanup(coordinator.close)
            update, context, _manager = self._request([], user_id=1)
            context.application.bot_data["telepiplex_interaction_coordinator"] = coordinator
            route = SimpleNamespace(
                plugin_id="search",
                manifest=SimpleNamespace(callbacks=("search",)),
            )

            await handle_feature_result(update, context, route, {
                "actions": [],
                "session": {"state": "close"},
                "config_patch": {"ai": {"model": "new-model"}},
                "operation": {
                    "operation_id": "op-config",
                    "chat_id": 10,
                    "user_id": 1,
                    "state": "running",
                    "stage": "config_apply",
                    "status_text": "正在保存配置",
                    "control": "cancel",
                    "revision": 4,
                },
            })

            record = coordinator.get("op-config")
            self.assertEqual(record.state, "completed")
            self.assertEqual(record.stage, "config_apply")
            self.assertIsNone(coordinator.active(10, 1))

    async def test_config_apply_rollback_is_owned_by_host_task(self):
        from app.runtime.interaction_coordinator import InteractionCoordinator
        from app.runtime.plugin_manager import PluginOperationError
        from app.handlers.interaction_handler import operation_control_callback
        from app.handlers.plugin_handler import handle_feature_result

        class BlockingManager(FakeManager):
            def __init__(self):
                super().__init__()
                self.started = asyncio.Event()

            async def configure(self, plugin_id, value, should_cancel=None):
                self.configurations.append((plugin_id, deepcopy(value)))
                self.started.set()
                while should_cancel is not None and not should_cancel():
                    await asyncio.sleep(0)
                raise PluginOperationError(
                    "config_cancelled", "configuration cancelled"
                )

        with tempfile.TemporaryDirectory() as tmpdir:
            coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
            self.addCleanup(coordinator.close)
            update, context, _unused = self._request([], user_id=1)
            manager = BlockingManager()
            route = SimpleNamespace(
                plugin_id="search",
                manifest=SimpleNamespace(callbacks=("search",)),
                client=SimpleNamespace(request=AsyncMock()),
            )
            router = Mock()
            router.plugin_route.return_value = route
            context.application.bot = SimpleNamespace(
                send_message=AsyncMock(
                    return_value=SimpleNamespace(message_id=80)
                ),
                edit_message_text=AsyncMock(),
            )
            context.application.bot_data.update({
                "telepiplex_plugin_manager": manager,
                "telepiplex_plugin_router": router,
                "telepiplex_interaction_coordinator": coordinator,
            })
            applying = asyncio.create_task(handle_feature_result(
                update,
                context,
                route,
                {
                    "actions": [],
                    "session": {"state": "close"},
                    "config_patch": {"ai": {"model": "new-model"}},
                    "operation": {
                        "operation_id": "op-config-rollback",
                        "chat_id": 10,
                        "user_id": 1,
                        "state": "running",
                        "stage": "config_apply",
                        "status_text": "正在保存配置",
                        "control": "cancel",
                        "revision": 4,
                    },
                },
            ))
            await manager.started.wait()
            record = coordinator.get("op-config-rollback")
            self.assertEqual(record.control, "rollback")

            query = SimpleNamespace(
                data="host-operation:rollback:op-config-rollback",
                answer=AsyncMock(),
            )
            control_update = SimpleNamespace(
                effective_chat=SimpleNamespace(id=10),
                effective_user=SimpleNamespace(id=1),
                callback_query=query,
            )
            await operation_control_callback(control_update, context)
            await applying

            self.assertEqual(
                coordinator.get("op-config-rollback").state,
                "rolled_back",
            )
            self.assertIsNone(coordinator.active(10, 1))
            route.client.request.assert_not_awaited()
            query.answer.assert_awaited_once_with("正在恢复原配置…")

    async def test_feature_result_persists_operation_and_injects_missing_exit(self):
        from app.runtime.interaction_coordinator import InteractionCoordinator
        from app.handlers.plugin_handler import handle_feature_result

        with tempfile.TemporaryDirectory() as tmpdir:
            coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
            self.addCleanup(coordinator.close)
            update, context, _manager = self._request([], user_id=1)
            update.effective_message.reply_text.return_value = SimpleNamespace(message_id=55)
            context.application.bot_data["telepiplex_interaction_coordinator"] = coordinator
            context.application.bot = SimpleNamespace(
                send_message=AsyncMock(), edit_message_text=AsyncMock()
            )
            route = SimpleNamespace(
                plugin_id="search",
                manifest=SimpleNamespace(callbacks=("search",)),
            )

            await handle_feature_result(update, context, route, {
                "actions": [{"kind": "send_message", "text": "请输入片名"}],
                "session": {"state": "open"},
                "operation": {
                    "operation_id": "op-1",
                    "chat_id": 10,
                    "user_id": 1,
                    "state": "awaiting_input",
                    "stage": "query",
                    "status_text": "等待片名",
                    "control": "exit",
                    "revision": 1,
                },
            })

            record = coordinator.active(10, 1)
            self.assertEqual(record.message_id, 55)
            markup = update.effective_message.reply_text.await_args.kwargs["reply_markup"]
            button = markup.inline_keyboard[-1][0]
            self.assertEqual(button.text, "退出")
            self.assertEqual(button.callback_data, "host-operation:exit:op-1")
            self.assertEqual(
                context.application.bot_data["telepiplex_plugin_sessions"][(10, 1)]["operation_id"],
                "op-1",
            )

    async def test_render_completion_cannot_reopen_or_clear_another_text_session(self):
        from app.handlers.plugin_handler import handle_feature_result

        for replacement in (None, "same", "new_operation", "legacy_config"):
            for session_state in ("open", "close"):
                with self.subTest(replacement=replacement, session_state=session_state):
                    update, context, route, coordinator, record, _surface = self._native_callback_request()
                    report = {
                        "operation_id": record.operation_id, "chat_id": 10, "user_id": 1,
                        "state": "awaiting_input", "stage": "query", "revision": 3,
                        "status_text": "请输入片名", "control": "exit", "details": {},
                        "segment": {"role": "search", "presentation_kind": "text"},
                    }
                    saved_session = {"plugin_id": "search", "expires_at": 9999999999}
                    if replacement == "same":
                        saved_session["operation_id"] = record.operation_id
                    elif replacement == "new_operation":
                        saved_session["operation_id"] = "new-operation"

                    async def complete_while_rendering(*_args, **_kwargs):
                        coordinator.report("search", {
                            **report, "state": "completed", "control": "", "revision": 4,
                        })
                        if replacement == "new_operation":
                            coordinator.report("search", {
                                **report, "operation_id": "new-operation", "revision": 1,
                            })
                        if replacement is not None:
                            context.application.bot_data["telepiplex_plugin_sessions"] = {
                                (10, 1): deepcopy(saved_session),
                            }
                        return 55

                    with patch("app.handlers.plugin_handler.render_operation", side_effect=complete_while_rendering):
                        await handle_feature_result(update, context, route, {
                            "actions": [], "session": {"state": session_state}, "operation": report,
                        })

                    sessions = context.application.bot_data.get("telepiplex_plugin_sessions", {})
                    if replacement in {None, "same"}:
                        self.assertNotIn((10, 1), sessions)
                    else:
                        self.assertEqual(sessions[(10, 1)], saved_session)
                    if replacement == "new_operation":
                        self.assertEqual(coordinator.active(10, 1).operation_id, "new-operation")

    async def test_background_prompt_can_open_text_route_after_start_report_advances(self):
        from app.handlers.plugin_handler import handle_feature_result

        update, context, route, coordinator, record, _surface = self._native_callback_request()
        report = {
            "operation_id": record.operation_id, "chat_id": 10, "user_id": 1,
            "state": "running", "stage": "metadata", "revision": 3,
            "status_text": "正在识别", "control": "cancel", "details": {},
            "segment": {"role": "search", "presentation_kind": "text"},
        }

        async def advance_while_rendering(*_args, **_kwargs):
            coordinator.report("search", {
                **report, "state": "awaiting_input", "stage": "metadata_choice",
                "status_text": "请选择作品", "control": "exit", "revision": 4,
            })
            return 55

        with patch("app.handlers.plugin_handler.render_operation", side_effect=advance_while_rendering):
            await handle_feature_result(update, context, route, {
                "actions": [], "session": {"state": "open"}, "operation": report,
            })

        self.assertEqual(
            context.application.bot_data["telepiplex_plugin_sessions"][(10, 1)]["operation_id"],
            record.operation_id,
        )
        self.assertEqual(coordinator.active(10, 1).state, "awaiting_input")

    async def test_closing_session_releases_awaiting_operation(self):
        from app.runtime.interaction_coordinator import InteractionCoordinator
        from app.handlers.plugin_handler import handle_feature_result

        with tempfile.TemporaryDirectory() as tmpdir:
            coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
            self.addCleanup(coordinator.close)
            coordinator.report("search", {
                "operation_id": "op-1",
                "chat_id": 10,
                "user_id": 1,
                "state": "awaiting_input",
                "stage": "query",
                "status_text": "等待片名",
                "control": "exit",
                "revision": 1,
            })
            update, context, _manager = self._request([], user_id=1)
            context.application.bot_data.update({
                "telepiplex_interaction_coordinator": coordinator,
                "telepiplex_plugin_sessions": {
                    (10, 1): {
                        "plugin_id": "search",
                        "expires_at": 9999999999,
                    },
                },
            })
            context.application.bot = SimpleNamespace(
                send_message=AsyncMock(), edit_message_text=AsyncMock()
            )
            route = SimpleNamespace(
                plugin_id="search",
                manifest=SimpleNamespace(callbacks=("search",)),
            )

            await handle_feature_result(update, context, route, {
                "actions": [{"kind": "send_message", "text": "已退出"}],
                "session": {"state": "close"},
            })

            self.assertIsNone(coordinator.active(10, 1))
            self.assertEqual(coordinator.get("op-1").state, "cancelled")

    async def test_stale_closing_result_keeps_newer_awaiting_operation(self):
        from app.runtime.interaction_coordinator import InteractionCoordinator
        from app.handlers.plugin_handler import handle_feature_result

        with tempfile.TemporaryDirectory() as tmpdir:
            coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
            self.addCleanup(coordinator.close)
            coordinator.report("search", {
                "operation_id": "op-race",
                "chat_id": 10,
                "user_id": 1,
                "state": "awaiting_input",
                "stage": "candidate_recovery",
                "status_text": "请选择重试或退出",
                "control": "exit",
                "revision": 2,
            })
            update, context, _manager = self._request([], user_id=1)
            update.effective_message.reply_text.return_value = SimpleNamespace(
                message_id=55
            )
            context.application.bot_data.update({
                "telepiplex_interaction_coordinator": coordinator,
                "telepiplex_plugin_sessions": {
                    (10, 1): {
                        "plugin_id": "search",
                        "expires_at": 9999999999,
                    },
                },
            })
            context.application.bot = SimpleNamespace(
                send_message=AsyncMock(
                    return_value=SimpleNamespace(message_id=56)
                ),
                edit_message_text=AsyncMock(),
            )
            route = SimpleNamespace(
                plugin_id="search",
                manifest=SimpleNamespace(callbacks=("search",)),
            )

            await handle_feature_result(update, context, route, {
                "actions": [{
                    "kind": "send_message",
                    "text": "正在规划媒体证据",
                }],
                "session": {"state": "close"},
                "operation": {
                    "operation_id": "op-race",
                    "chat_id": 10,
                    "user_id": 1,
                    "state": "running",
                    "stage": "planning",
                    "status_text": "正在规划媒体证据",
                    "control": "cancel",
                    "revision": 1,
                },
            })

            active = coordinator.active(10, 1)
            self.assertIsNotNone(active)
            self.assertEqual(active.state, "awaiting_input")
            self.assertEqual(active.stage, "candidate_recovery")
            self.assertEqual(active.revision, 2)
            self.assertEqual(active.message_id, 56)
            update.effective_message.reply_text.assert_not_awaited()
            self.assertEqual(
                context.application.bot.send_message.await_args.kwargs["text"],
                "请选择重试或退出",
            )

    async def test_feature_result_persists_only_current_prompt_callbacks(self):
        from app.runtime.interaction_coordinator import InteractionCoordinator
        from app.handlers.interaction_handler import operation_gate
        from app.handlers.plugin_handler import handle_feature_result
        from telegram.ext import ApplicationHandlerStop

        with tempfile.TemporaryDirectory() as tmpdir:
            coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
            self.addCleanup(coordinator.close)
            update, context, _manager = self._request([], user_id=1)
            update.effective_message.reply_text.return_value = SimpleNamespace(
                message_id=55
            )
            context.application.bot = SimpleNamespace(
                send_message=AsyncMock(), edit_message_text=AsyncMock()
            )
            route = SimpleNamespace(
                plugin_id="search",
                manifest=SimpleNamespace(callbacks=("search",)),
            )
            router = Mock()
            router.plugin_route.return_value = route
            context.application.bot_data.update({
                "telepiplex_interaction_coordinator": coordinator,
                "telepiplex_plugin_router": router,
            })

            await handle_feature_result(update, context, route, {
                "actions": [{
                    "kind": "send_message",
                    "text": "请选择",
                    "data": {"keyboard": [[{
                        "text": "当前选项",
                        "callback_data": "search:release:current",
                    }]]},
                }],
                "session": {"state": "open"},
                "operation": {
                    "operation_id": "op-current-prompt",
                    "chat_id": 10,
                    "user_id": 1,
                    "state": "awaiting_input",
                    "stage": "release_selection",
                    "status_text": "请选择",
                    "control": "exit",
                    "revision": 1,
                    "details": {},
                },
            })

            def callback_request(data):
                return SimpleNamespace(
                    effective_chat=SimpleNamespace(id=10),
                    effective_user=SimpleNamespace(id=1),
                    effective_message=SimpleNamespace(text=None),
                    callback_query=SimpleNamespace(
                        data=data,
                        answer=AsyncMock(),
                        message=SimpleNamespace(message_id=55),
                    ),
                )

            current = callback_request("search:release:current")
            await operation_gate(current, context)
            stale = callback_request("search:release:stale")
            with self.assertRaises(ApplicationHandlerStop):
                await operation_gate(stale, context)

            self.assertEqual(
                coordinator.get("op-current-prompt").details["keyboard"][0][0][
                    "callback_data"
                ],
                "search:release:current",
            )
            stale.callback_query.answer.assert_awaited_once_with("此按钮已失效，请使用当前任务消息。")

    async def test_feature_result_persists_candidate_photo_for_operation_rendering(self):
        from app.handlers.plugin_handler import _with_rendered_keyboard

        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        operation = {"details": {}}
        result = {"actions": [{
            "kind": "send_photo",
            "text": "候选 1",
            "data": {
                "photo_url": "https://image.example/poster.jpg",
                "keyboard": [[{
                    "text": "选择此项",
                    "callback_data": "search:select:p1:0",
                }]],
            },
        }]}

        normalized = _with_rendered_keyboard(route, result, operation)

        self.assertEqual(
            normalized["details"]["photo_url"],
            "https://image.example/poster.jpg",
        )

    async def test_feature_result_persists_candidate_poster_grid(self):
        from app.handlers.plugin_handler import _with_rendered_keyboard

        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        operation = {"details": {}}
        result = {"actions": [{
            "kind": "send_photo_grid",
            "text": "候选",
            "data": {
                "poster_items": [{
                    "number": 1,
                    "title": "候选一",
                    "poster_url": "https://image.example/one.jpg",
                }, {
                    "number": 2,
                    "title": "候选二",
                    "poster_url": "",
                }],
                "parse_mode": "HTML",
                "keyboard": [[{
                    "text": "1",
                    "callback_data": "search:select:p1:0",
                }]],
            },
        }]}

        normalized = _with_rendered_keyboard(route, result, operation)

        self.assertEqual(len(normalized["details"]["poster_items"]), 2)
        self.assertEqual(normalized["details"]["parse_mode"], "HTML")
        self.assertNotIn("photo_url", normalized["details"])

    async def test_running_action_drops_keyboard_from_previous_prompt(self):
        from app.handlers.plugin_handler import _with_rendered_keyboard

        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        operation = {
            "state": "running",
            "details": {"keyboard": [[{
                "text": "旧选项",
                "callback_data": "search:select:old",
            }]]},
        }
        result = {
            "actions": [{
                "kind": "edit_message",
                "text": "正在继续处理",
            }],
        }

        normalized = _with_rendered_keyboard(route, result, operation)

        self.assertNotIn("keyboard", normalized["details"])

    async def test_photo_to_text_action_edits_caption_and_clears_old_buttons(self):
        from app.handlers.plugin_handler import _render_actions

        update, context, _manager = self._request([], user_id=1)
        update.effective_message.message_id = 55
        update.effective_message.photo = [object()]
        update.effective_message.edit_reply_markup = AsyncMock()
        update.effective_message.edit_caption = AsyncMock(
            return_value=SimpleNamespace(message_id=55)
        )
        update.effective_message.reply_text.return_value = SimpleNamespace(
            message_id=56
        )
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )

        rendered, message_id, message_kind = await _render_actions(
            update,
            context,
            route,
            {
                "actions": [{
                    "kind": "edit_message",
                    "text": "正在搜索片源",
                }],
            },
        )

        self.assertTrue(rendered)
        self.assertEqual((message_id, message_kind), (55, "photo"))
        update.effective_message.edit_caption.assert_awaited_once_with(
            caption="正在搜索片源", reply_markup={"inline_keyboard": []},
        )
        update.effective_message.reply_text.assert_not_awaited()
        update.effective_message.edit_reply_markup.assert_not_awaited()

    async def test_callback_send_action_clears_clicked_message_keyboard(self):
        from app.handlers.plugin_handler import _render_actions

        update, context, _manager = self._request([], user_id=1)
        update.callback_query = SimpleNamespace(
            edit_message_reply_markup=AsyncMock(),
        )
        update.effective_message.reply_text.return_value = SimpleNamespace(
            message_id=57
        )
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )

        rendered, message_id, message_kind = await _render_actions(
            update,
            context,
            route,
            {
                "actions": [{
                    "kind": "send_message",
                    "text": "下一步",
                }],
            },
        )

        self.assertTrue(rendered)
        self.assertEqual((message_id, message_kind), (57, "text"))
        update.callback_query.edit_message_reply_markup.assert_awaited_once_with(
            reply_markup=None
        )

    async def test_callback_edit_without_keyboard_explicitly_clears_it(self):
        from app.handlers.plugin_handler import _render_actions

        update, context, _manager = self._request([], user_id=1)
        update.callback_query = SimpleNamespace(
            edit_message_reply_markup=AsyncMock(),
        )
        update.effective_message.edit_text = AsyncMock(
            return_value=SimpleNamespace(message_id=58)
        )
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )

        rendered, message_id, message_kind = await _render_actions(
            update,
            context,
            route,
            {
                "actions": [{
                    "kind": "edit_message",
                    "text": "正在继续处理",
                }],
            },
        )

        self.assertTrue(rendered)
        self.assertEqual((message_id, message_kind), (58, "text"))
        update.callback_query.edit_message_reply_markup.assert_awaited_once_with(
            reply_markup=None
        )

    async def test_callback_edit_keeps_the_next_stage_keyboard(self):
        from app.handlers.plugin_handler import _render_actions

        update, context, _manager = self._request([], user_id=1)
        update.callback_query = SimpleNamespace(
            edit_message_reply_markup=AsyncMock(),
        )
        update.effective_message.edit_text = AsyncMock(
            return_value=SimpleNamespace(message_id=59)
        )
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )

        rendered, message_id, message_kind = await _render_actions(
            update,
            context,
            route,
            {
                "actions": [{
                    "kind": "edit_message",
                    "text": "请选择下一步",
                    "data": {"keyboard": [[{
                        "text": "继续",
                        "callback_data": "search:next",
                    }]]},
                }],
            },
        )

        self.assertTrue(rendered)
        self.assertEqual((message_id, message_kind), (59, "text"))
        update.callback_query.edit_message_reply_markup.assert_not_awaited()
        markup = update.effective_message.edit_text.await_args.kwargs[
            "reply_markup"
        ]
        self.assertEqual(
            markup.inline_keyboard[0][0].callback_data,
            "search:next",
        )

    async def test_callback_render_persists_message_before_background_status_render(self):
        from app.handlers.interaction_handler import (
            COORDINATOR_KEY,
            ROUTER_KEY,
            render_operation,
        )
        from app.handlers.plugin_handler import handle_feature_result
        from app.runtime.interaction_coordinator import InteractionCoordinator

        with tempfile.TemporaryDirectory() as tmpdir:
            coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
            self.addCleanup(coordinator.close)
            update, context, _manager = self._request([], user_id=1)
            callback_started = asyncio.Event()
            release_callback = asyncio.Event()

            async def blocked_edit(*_args, **_kwargs):
                callback_started.set()
                await release_callback.wait()
                return SimpleNamespace(message_id=55)

            update.callback_query = SimpleNamespace(
                edit_message_reply_markup=AsyncMock(),
            )
            update.effective_message.edit_text = AsyncMock(
                side_effect=blocked_edit
            )
            route = SimpleNamespace(
                plugin_id="search",
                manifest=SimpleNamespace(callbacks=("search",)),
            )
            router = Mock()
            router.plugin_route.return_value = route
            context.application.bot_data.update({
                COORDINATOR_KEY: coordinator,
                ROUTER_KEY: router,
            })
            context.application.bot = SimpleNamespace(
                edit_message_text=AsyncMock(),
                edit_message_reply_markup=AsyncMock(),
                send_message=AsyncMock(
                    return_value=SimpleNamespace(message_id=56)
                ),
            )
            result = {
                "actions": [{
                    "kind": "edit_message",
                    "text": "⏳ 正在搜索片源...",
                }],
                "operation": {
                    "operation_id": "op-render-lock",
                    "chat_id": 10,
                    "user_id": 1,
                    "state": "running",
                    "stage": "prowlarr_search",
                    "status_text": "正在搜索片源。",
                    "control": "cancel",
                    "revision": 1,
                    "details": {},
                },
            }

            callback_task = asyncio.create_task(
                handle_feature_result(update, context, route, result)
            )
            await callback_started.wait()
            latest = coordinator.report("search", {
                **result["operation"],
                "status_text": "搜索结果 3 条",
                "revision": 2,
            })
            status_task = asyncio.create_task(
                render_operation(context.application, router, latest)
            )
            await asyncio.sleep(0)

            context.application.bot.send_message.assert_not_awaited()
            context.application.bot.edit_message_text.assert_not_awaited()

            release_callback.set()
            await asyncio.gather(callback_task, status_task)

            context.application.bot.send_message.assert_not_awaited()
            context.application.bot.edit_message_text.assert_awaited_once()
            self.assertEqual(
                context.application.bot.edit_message_text.await_args.kwargs[
                    "message_id"
                ],
                55,
            )
            self.assertEqual(
                coordinator.get("op-render-lock").message_id,
                55,
            )

    async def test_segment_bound_callback_never_writes_the_legacy_operation_cursor(self):
        from app.handlers.interaction_handler import COORDINATOR_KEY, ROUTER_KEY
        from app.handlers.plugin_handler import handle_feature_result
        from app.runtime.interaction_coordinator import InteractionCoordinator

        with tempfile.TemporaryDirectory() as tmpdir:
            coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
            self.addCleanup(coordinator.close)
            operation, segment = coordinator.accept_segment_report(
                "search",
                {
                    "operation_id": "op-segment-callback",
                    "chat_id": 10,
                    "user_id": 1,
                    "state": "awaiting_input",
                    "stage": "candidate_selection",
                    "status_text": "请选择作品",
                    "control": "exit",
                    "revision": 1,
                    "details": {
                        "photo_url": "https://image.example/candidates.jpg"
                    },
                    "segment": {
                        "role": "identity",
                        "presentation_kind": "photo",
                    },
                },
            )
            segment = coordinator.bind_segment_message(
                segment.segment_id,
                owner_plugin_id="search",
                generation=segment.generation,
                chat_id=10,
                message_id=55,
            )
            coordinator.record_segment_rendered(
                segment.segment_id,
                owner_plugin_id="search",
                generation=segment.generation,
                business_revision=1,
                projection_hash=segment.projection_hash,
            )
            update, context, _manager = self._request([], user_id=1)
            update.callback_query = SimpleNamespace(
                edit_message_reply_markup=AsyncMock(),
            )
            update.effective_message.edit_media = AsyncMock(
                return_value=SimpleNamespace(message_id=55)
            )
            route = SimpleNamespace(
                plugin_id="search",
                manifest=SimpleNamespace(callbacks=("search",)),
            )
            router = Mock()
            router.plugin_route.return_value = route
            context.application.bot_data.update({
                COORDINATOR_KEY: coordinator,
                ROUTER_KEY: router,
            })
            context.application.bot = SimpleNamespace(
                edit_message_media=AsyncMock(),
                edit_message_caption=AsyncMock(),
                edit_message_text=AsyncMock(),
                edit_message_reply_markup=AsyncMock(),
                send_photo=AsyncMock(),
                send_message=AsyncMock(),
            )

            await handle_feature_result(update, context, route, {
                "actions": [{
                    "kind": "edit_photo",
                    "text": "正在确认媒体身份…",
                    "data": {
                        "photo_url": "https://image.example/candidates.jpg"
                    },
                }],
                "operation": {
                    "operation_id": operation.operation_id,
                    "chat_id": 10,
                    "user_id": 1,
                    "state": "running",
                    "stage": "confirming_identity",
                    "status_text": "正在确认媒体身份…",
                    "control": "cancel",
                    "revision": 2,
                    "details": {},
                    "segment": {
                        "role": "identity",
                        "presentation_kind": "photo",
                    },
                },
            })

            current = coordinator.get(operation.operation_id)
            active = coordinator.get_active_segment(operation.operation_id)
            self.assertIsNone(current.message_id)
            self.assertEqual(active.message_id, 55)
            self.assertEqual(active.business_revision, 2)
            self.assertEqual(active.rendered_revision, 2)
            context.application.bot.edit_message_media.assert_awaited_once()
            update.effective_message.edit_media.assert_not_awaited()

    async def test_old_scope_callback_cannot_restore_keyboard_after_search_failure(self):
        from app.handlers.interaction_handler import COORDINATOR_KEY, ROUTER_KEY, OperationReportSink
        from app.handlers.plugin_handler import handle_feature_result
        from app.runtime.interaction_coordinator import InteractionCoordinator

        for callback_first in (True, False):
            with self.subTest(callback_first=callback_first), tempfile.TemporaryDirectory() as tmpdir:
                coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
                self.addCleanup(coordinator.close)
                sink = OperationReportSink(coordinator)
                initial = {
                    "operation_id": "op-scope-failure", "chat_id": 10, "user_id": 1,
                    "state": "awaiting_input", "stage": "series_scope",
                    "status_text": "请选择范围", "control": "exit", "revision": 1,
                    "details": {"keyboard": [[{
                        "text": "全剧", "callback_data": "search:scope:old:whole_series",
                    }]]},
                    "segment": {"role": "identity", "presentation_kind": "photo"},
                }
                await sink("search", initial)
                update, context, _manager = self._request([], user_id=1)
                route = SimpleNamespace(plugin_id="search", manifest=SimpleNamespace(callbacks=("search",)))
                router = Mock()
                router.plugin_route.return_value = route
                context.application.bot_data.update({COORDINATOR_KEY: coordinator, ROUTER_KEY: router})
                bot = SimpleNamespace(**{
                    name: AsyncMock(return_value=SimpleNamespace(message_id=90))
                    for name in ("send_message", "send_photo", "edit_message_text",
                                 "edit_message_media", "edit_message_caption",
                                 "edit_message_reply_markup", "delete_message")
                })
                context.application.bot = bot
                old_result = {"actions": [], "operation": initial}
                if callback_first:
                    await handle_feature_result(update, context, route, old_result)
                terminal = dict(initial, state="failed", stage="identity_confirmation",
                                status_text="媒体信息确认失败，请重新搜索。", control="",
                                revision=2, details={"keyboard": []})
                accepted = await sink("search", terminal)
                self.assertTrue(accepted["accepted"])
                for mock in vars(bot).values():
                    mock.reset_mock()
                update.effective_message.reply_text.reset_mock()
                await handle_feature_result(update, context, route, old_result)
                record = coordinator.get("op-scope-failure")
                self.assertEqual((record.state, record.revision), ("failed", 2))
                self.assertEqual(record.details.get("keyboard", []), [])
                self.assertIsNone(coordinator.active(10, 1))
                for mock in vars(bot).values():
                    mock.assert_not_awaited()
                update.effective_message.reply_text.assert_not_awaited()

    async def test_stale_segment_result_never_renders_the_current_segment(self):
        from app.handlers.interaction_handler import COORDINATOR_KEY, ROUTER_KEY
        from app.handlers.plugin_handler import handle_feature_result
        from app.runtime.interaction_coordinator import InteractionCoordinator

        with tempfile.TemporaryDirectory() as tmpdir:
            coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
            self.addCleanup(coordinator.close)
            _record, first = coordinator.accept_segment_report(
                "search",
                {
                    "operation_id": "op-stale-segment-result",
                    "chat_id": 10,
                    "user_id": 1,
                    "state": "running",
                    "stage": "identity_confirmation",
                    "status_text": "已确认媒体身份",
                    "control": "cancel",
                    "revision": 1,
                    "segment": {
                        "role": "identity",
                        "presentation_kind": "text",
                    },
                },
            )
            first = coordinator.bind_segment_message(
                first.segment_id,
                owner_plugin_id="search",
                generation=first.generation,
                chat_id=10,
                message_id=55,
                message_kind="text",
            )
            first = coordinator.record_segment_rendered(
                first.segment_id,
                owner_plugin_id="search",
                generation=first.generation,
                business_revision=1,
                projection_hash=first.projection_hash,
            )
            coordinator.seal_segment(
                "search",
                "op-stale-segment-result",
                "identity",
            )
            coordinator.complete_segment_seal(
                first.segment_id,
                owner_plugin_id="search",
                generation=first.generation,
            )
            _current, current_segment = coordinator.accept_segment_report(
                "search",
                {
                    "operation_id": "op-stale-segment-result",
                    "chat_id": 10,
                    "user_id": 1,
                    "state": "running",
                    "stage": "prowlarr_search",
                    "status_text": "正在搜索片源",
                    "control": "cancel",
                    "revision": 2,
                    "segment": {
                        "role": "search",
                        "presentation_kind": "text",
                    },
                },
            )
            update, context, _manager = self._request([], user_id=1)
            route = SimpleNamespace(
                plugin_id="search",
                manifest=SimpleNamespace(callbacks=("search",)),
            )
            router = Mock()
            router.plugin_route.return_value = route
            context.application.bot_data.update({
                COORDINATOR_KEY: coordinator,
                ROUTER_KEY: router,
            })
            context.application.bot = SimpleNamespace(
                send_message=AsyncMock(
                    return_value=SimpleNamespace(message_id=90)
                ),
                send_photo=AsyncMock(),
                edit_message_text=AsyncMock(),
                edit_message_media=AsyncMock(),
                edit_message_caption=AsyncMock(),
                edit_message_reply_markup=AsyncMock(),
                delete_message=AsyncMock(),
            )

            await handle_feature_result(update, context, route, {
                "actions": [],
                "operation": {
                    "operation_id": "op-stale-segment-result",
                    "chat_id": 10,
                    "user_id": 1,
                    "state": "running",
                    "stage": "identity_confirmation",
                    "status_text": "迟到的身份结果",
                    "control": "cancel",
                    "revision": 1,
                    "segment": {
                        "role": "identity",
                        "presentation_kind": "text",
                    },
                },
            })

            context.application.bot.send_message.assert_not_awaited()
            update.effective_message.reply_text.assert_not_awaited()
            self.assertIsNone(
                coordinator.get_segment(current_segment.segment_id).message_id
            )

    async def test_segmentless_result_cannot_reopen_legacy_cursor_after_native_segment(self):
        from app.handlers.interaction_handler import COORDINATOR_KEY, ROUTER_KEY
        from app.handlers.plugin_handler import handle_feature_result
        from app.runtime.interaction_coordinator import InteractionCoordinator

        with tempfile.TemporaryDirectory() as tmpdir:
            coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
            self.addCleanup(coordinator.close)
            _record, segment = coordinator.accept_segment_report(
                "rename",
                {
                    "operation_id": "op-native-history",
                    "chat_id": 10,
                    "user_id": 1,
                    "state": "running",
                    "stage": "organizing",
                    "status_text": "正在整理",
                    "control": "cancel",
                    "revision": 1,
                    "segment": {
                        "role": "rename",
                        "presentation_kind": "text",
                    },
                },
            )
            segment = coordinator.bind_segment_message(
                segment.segment_id,
                owner_plugin_id="rename",
                generation=segment.generation,
                chat_id=10,
                message_id=55,
                message_kind="text",
            )
            segment = coordinator.record_segment_rendered(
                segment.segment_id,
                owner_plugin_id="rename",
                generation=segment.generation,
                business_revision=1,
                projection_hash=segment.projection_hash,
            )
            coordinator.seal_segment("rename", "op-native-history", "rename")
            coordinator.complete_segment_seal(
                segment.segment_id,
                owner_plugin_id="rename",
                generation=segment.generation,
            )
            update, context, _manager = self._request([], user_id=1)
            update.effective_message.reply_text = AsyncMock(
                return_value=SimpleNamespace(message_id=77)
            )
            route = SimpleNamespace(
                plugin_id="rename",
                manifest=SimpleNamespace(callbacks=("rename",)),
            )
            context.application.bot_data.update({
                COORDINATOR_KEY: coordinator,
                ROUTER_KEY: Mock(),
            })

            await handle_feature_result(update, context, route, {
                "actions": [{
                    "kind": "send_message",
                    "text": "迟到的旧通道消息",
                }],
                "operation": {
                    "operation_id": "op-native-history",
                    "chat_id": 10,
                    "user_id": 1,
                    "state": "running",
                    "stage": "organizing",
                    "status_text": "迟到的旧通道状态",
                    "control": "cancel",
                    "revision": 2,
                },
            })

            update.effective_message.reply_text.assert_not_awaited()
            self.assertIsNone(coordinator.get("op-native-history").message_id)

    async def test_native_segment_adoption_cannot_race_legacy_action_delivery(self):
        from app.handlers.interaction_handler import (
            COORDINATOR_KEY,
            ROUTER_KEY,
            OperationMilestoneSink,
            OperationProjectionLifecycle,
            OperationReportSink,
            operation_render_lock,
            render_operation,
        )
        from app.handlers.plugin_handler import handle_feature_result
        from app.runtime.interaction_coordinator import InteractionCoordinator

        with tempfile.TemporaryDirectory() as tmpdir:
            coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
            self.addCleanup(coordinator.close)
            update, context, _manager = self._request([], user_id=1)
            legacy_delivery_started = asyncio.Event()
            release_legacy_delivery = asyncio.Event()
            native_adoption_started = asyncio.Event()

            async def send_legacy_message(*_args, **_kwargs):
                legacy_delivery_started.set()
                await release_legacy_delivery.wait()
                return SimpleNamespace(message_id=70)

            update.effective_message.reply_text = AsyncMock(
                side_effect=send_legacy_message
            )
            route = SimpleNamespace(
                plugin_id="rename",
                manifest=SimpleNamespace(callbacks=("rename",)),
            )
            router = Mock()
            router.plugin_route.return_value = route
            context.application.bot_data.update({
                COORDINATOR_KEY: coordinator,
                ROUTER_KEY: router,
            })
            context.application.bot = SimpleNamespace(
                send_message=AsyncMock(
                    return_value=SimpleNamespace(message_id=90)
                ),
                send_photo=AsyncMock(),
                edit_message_text=AsyncMock(),
                edit_message_media=AsyncMock(),
                edit_message_caption=AsyncMock(),
                edit_message_reply_markup=AsyncMock(),
                delete_message=AsyncMock(),
            )
            operation_sink = OperationReportSink(
                coordinator,
                router=router,
            )
            lifecycle = OperationProjectionLifecycle(
                operation_sink,
                OperationMilestoneSink(coordinator, AsyncMock()),
            )
            lifecycle.attach(
                lambda record: render_operation(
                    context.application,
                    router,
                    record,
                ),
                AsyncMock(),
                lambda operation_id: operation_render_lock(
                    context.application,
                    operation_id,
                ),
            )

            async def adopt_native_segment():
                native_adoption_started.set()
                return await operation_sink(
                    "rename",
                    {
                        "operation_id": "op-adopt-legacy-cursor",
                        "chat_id": 10,
                        "user_id": 1,
                        "state": "running",
                        "stage": "organizing",
                        "status_text": "正在整理",
                        "control": "cancel",
                        "revision": 2,
                        "segment": {
                            "role": "rename",
                            "presentation_kind": "text",
                        },
                    },
                )

            legacy_task = asyncio.create_task(handle_feature_result(
                update,
                context,
                route,
                {
                    "actions": [{
                        "kind": "send_message",
                        "text": "正在整理",
                    }],
                    "operation": {
                        "operation_id": "op-adopt-legacy-cursor",
                        "chat_id": 10,
                        "user_id": 1,
                        "state": "running",
                        "stage": "organizing",
                        "status_text": "正在整理",
                        "control": "cancel",
                        "revision": 1,
                    },
                },
            ))
            await legacy_delivery_started.wait()
            native_task = asyncio.create_task(adopt_native_segment())
            await native_adoption_started.wait()
            await asyncio.sleep(0)
            native_waited_for_legacy_claim = not native_task.done()
            self.assertFalse(coordinator.has_nonlegacy_message_segments(
                "op-adopt-legacy-cursor"
            ))
            release_legacy_delivery.set()
            legacy_result, native_result = await asyncio.gather(
                legacy_task,
                native_task,
                return_exceptions=True,
            )
            await operation_sink.drain()

            self.assertTrue(native_waited_for_legacy_claim)
            self.assertNotIsInstance(legacy_result, Exception)
            self.assertNotIsInstance(native_result, Exception)
            self.assertTrue(native_result["accepted"])
            segment = coordinator.get_active_segment(
                "op-adopt-legacy-cursor"
            )
            self.assertIsNotNone(segment)
            self.assertEqual(segment.message_id, 70)
            self.assertIsNone(
                coordinator.get("op-adopt-legacy-cursor").message_id
            )
            update.effective_message.reply_text.assert_awaited_once()
            context.application.bot.send_message.assert_not_awaited()
            context.application.bot.edit_message_text.assert_awaited()
            self.assertEqual(
                context.application.bot.edit_message_text.await_args.kwargs[
                    "message_id"
                ],
                70,
            )

    async def test_direct_native_result_waits_for_legacy_action_claim(self):
        from app.handlers.interaction_handler import (
            COORDINATOR_KEY,
            ROUTER_KEY,
        )
        from app.handlers.plugin_handler import handle_feature_result
        from app.runtime.interaction_coordinator import InteractionCoordinator

        with tempfile.TemporaryDirectory() as tmpdir:
            coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
            self.addCleanup(coordinator.close)
            legacy_update, context, _manager = self._request([], user_id=1)
            native_update, native_context, _manager = self._request(
                [],
                user_id=1,
            )
            native_context.application = context.application
            legacy_delivery_started = asyncio.Event()
            release_legacy_delivery = asyncio.Event()
            native_adoption_started = asyncio.Event()

            async def send_legacy_message(*_args, **_kwargs):
                legacy_delivery_started.set()
                await release_legacy_delivery.wait()
                return SimpleNamespace(message_id=71)

            legacy_update.effective_message.reply_text = AsyncMock(
                side_effect=send_legacy_message
            )
            native_update.effective_message.reply_text = AsyncMock()
            route = SimpleNamespace(
                plugin_id="rename",
                manifest=SimpleNamespace(callbacks=("rename",)),
            )
            router = Mock()
            router.plugin_route.return_value = route
            context.application.bot_data.update({
                COORDINATOR_KEY: coordinator,
                ROUTER_KEY: router,
            })
            context.application.bot = SimpleNamespace(
                send_message=AsyncMock(
                    return_value=SimpleNamespace(message_id=91)
                ),
                send_photo=AsyncMock(),
                edit_message_text=AsyncMock(),
                edit_message_media=AsyncMock(),
                edit_message_caption=AsyncMock(),
                edit_message_reply_markup=AsyncMock(),
                delete_message=AsyncMock(),
            )
            legacy_result = {
                "actions": [{
                    "kind": "send_message",
                    "text": "正在整理",
                }],
                "operation": {
                    "operation_id": "op-direct-adoption",
                    "chat_id": 10,
                    "user_id": 1,
                    "state": "running",
                    "stage": "organizing",
                    "status_text": "正在整理",
                    "control": "cancel",
                    "revision": 1,
                },
            }
            native_result = {
                "actions": [],
                "operation": {
                    "operation_id": "op-direct-adoption",
                    "chat_id": 10,
                    "user_id": 1,
                    "state": "running",
                    "stage": "organizing",
                    "status_text": "正在整理",
                    "control": "cancel",
                    "revision": 2,
                    "segment": {
                        "role": "rename",
                        "presentation_kind": "text",
                    },
                },
            }

            async def deliver_native_result():
                native_adoption_started.set()
                return await handle_feature_result(
                    native_update,
                    native_context,
                    route,
                    native_result,
                )

            legacy_task = asyncio.create_task(handle_feature_result(
                legacy_update,
                context,
                route,
                legacy_result,
            ))
            await legacy_delivery_started.wait()
            native_task = asyncio.create_task(deliver_native_result())
            await native_adoption_started.wait()
            await asyncio.sleep(0)
            native_waited_for_legacy_claim = not native_task.done()
            self.assertFalse(coordinator.has_nonlegacy_message_segments(
                "op-direct-adoption"
            ))
            release_legacy_delivery.set()
            legacy_outcome, native_outcome = await asyncio.gather(
                legacy_task,
                native_task,
                return_exceptions=True,
            )

            self.assertTrue(native_waited_for_legacy_claim)
            self.assertNotIsInstance(legacy_outcome, Exception)
            self.assertNotIsInstance(native_outcome, Exception)
            segment = coordinator.get_active_segment(
                "op-direct-adoption"
            )
            self.assertIsNotNone(segment)
            self.assertEqual(segment.message_id, 71)
            self.assertIsNone(
                coordinator.get("op-direct-adoption").message_id
            )
            legacy_update.effective_message.reply_text.assert_awaited_once()
            native_update.effective_message.reply_text.assert_not_awaited()
            context.application.bot.send_message.assert_not_awaited()
            context.application.bot.edit_message_text.assert_awaited()
            self.assertEqual(
                context.application.bot.edit_message_text.await_args.kwargs[
                    "message_id"
                ],
                71,
            )

    async def test_feature_config_delivery_timeout_does_not_cancel_write_or_override_success(self):
        from telegram.error import TimedOut
        from app.handlers.plugin_handler import handle_feature_result

        update, context, manager = self._request([])
        update.callback_query = SimpleNamespace(edit_message_text=AsyncMock(side_effect=TimedOut()))
        route = SimpleNamespace(plugin_id="search", manifest=SimpleNamespace(callbacks=("search",)))
        await handle_feature_result(update, context, route, {"config_patch": {"ai": {"model": "new"}}})
        self.assertEqual(len(manager.configurations), 1)
        self.assertEqual(manager.configs["search"]["ai"]["model"], "new")
        update.effective_message.reply_text.assert_awaited_once_with("配置已更新。")

    async def test_feature_config_patch_from_callback_updates_original_message(self):
        from app.handlers.plugin_handler import handle_feature_result

        update, context, manager = self._request([], user_id=1)
        update.callback_query = Mock()
        update.callback_query.edit_message_text = AsyncMock()
        context.application.bot_data["telepiplex_plugin_sessions"] = {
            (10, 1): {"plugin_id": "search", "expires_at": 9999999999},
        }
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        result = {
            "actions": [],
            "session": {"state": "close"},
            "config_patch": {"ai": {"model": "new-model"}},
        }

        await handle_feature_result(update, context, route, result)

        self.assertEqual(manager.configurations, [(
            "search",
            {
                "ai": {"api_key": "kept-secret", "model": "new-model"},
                "search": {"prowlarr": {"base_url": "http://old"}},
            },
        )])
        messages = [
            call.args[0]
            for call in update.callback_query.edit_message_text.await_args_list
        ]
        self.assertEqual(
            messages,
            [
                "正在保存配置…",
                "配置已更新。",
            ],
        )
        update.effective_message.reply_text.assert_not_awaited()
        self.assertNotIn("telepiplex_plugin_sessions", context.application.bot_data)

    async def test_invalid_feature_config_patch_is_rejected_without_write(self):
        from app.handlers.plugin_handler import handle_feature_result

        update, context, manager = self._request([], user_id=1)
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )

        await handle_feature_result(
            update, context, route,
            {"actions": [], "config_patch": ["not-a-mapping"]},
        )

        self.assertEqual(manager.configurations, [])
        self.assertIn(
            "配置内容无效。",
            update.effective_message.reply_text.await_args.args[0],
        )

    async def test_config_patch_without_manager_returns_terminal_feedback(self):
        from app.runtime.interaction_coordinator import InteractionCoordinator
        from app.handlers.plugin_handler import handle_feature_result

        with tempfile.TemporaryDirectory() as tmpdir:
            coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
            self.addCleanup(coordinator.close)
            update, context, _manager = self._request([], user_id=1)
            context.application.bot_data.pop(
                "telepiplex_plugin_manager", None
            )
            context.application.bot_data[
                "telepiplex_interaction_coordinator"
            ] = coordinator
            route = SimpleNamespace(
                plugin_id="search",
                manifest=SimpleNamespace(callbacks=("search",)),
            )

            await handle_feature_result(update, context, route, {
                "actions": [],
                "config_patch": {"ai": {"model": "new-model"}},
                "operation": {
                    "operation_id": "op-no-config-manager",
                    "chat_id": 10,
                    "user_id": 1,
                    "state": "running",
                    "stage": "config_apply",
                    "status_text": "正在保存配置",
                    "control": "cancel",
                    "revision": 1,
                },
            })

            message = update.effective_message.reply_text.await_args.args[0]
            self.assertIn("配置暂不可用", message)
            self.assertIn("未保存", message)
            self.assertIn("/config", message)
            self.assertEqual(coordinator.get("op-no-config-manager").status_text, message)
            self.assertEqual(
                coordinator.get("op-no-config-manager").state,
                "failed",
            )

    async def test_invalid_feature_config_patch_from_callback_updates_original_message(self):
        from app.handlers.plugin_handler import handle_feature_result

        update, context, manager = self._request([], user_id=1)
        update.callback_query = Mock()
        update.callback_query.edit_message_text = AsyncMock()
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )

        await handle_feature_result(
            update, context, route,
            {"actions": [], "config_patch": ["not-a-mapping"]},
        )

        self.assertEqual(manager.configurations, [])
        update.callback_query.edit_message_text.assert_awaited_once()
        self.assertIn(
            "配置内容无效。",
            update.callback_query.edit_message_text.await_args.args[0],
        )
        update.effective_message.reply_text.assert_not_awaited()

    async def test_module_command_delivery_errors_never_override_completed_changes(self):
        from telegram.error import TimedOut
        from app.handlers.plugin_handler import plugin_command

        for command, result in (("disable", "已停用"), ("enable", "已启用"), ("remove", "已移除")):
            with self.subTest(command=command):
                update, context, manager = self._request([command, "echo"])
                update.effective_message.message_id = 48
                progress = SimpleNamespace(message_id=49, edit_text=AsyncMock(side_effect=TimedOut()))
                send = update.effective_message.reply_text
                send.side_effect = [progress, TimedOut(), True]
                with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
                    await plugin_command(update, context)
                    update.update_id += 1
                    await plugin_command(update, context)
                self.assertEqual(manager.calls, [(command, "echo")])
                self.assertIn(result, send.await_args.args[0])
                self.assertNotIn("未完成", str(send.await_args_list))

    async def test_install_claim_precedes_telegram_feedback_and_blocks_other_panel_choices(self):
        from telegram.error import TimedOut
        from app.handlers.plugin_handler import plugin_install_callback

        update, context, manager = self._request([])
        query = SimpleNamespace(data="host-plugin-install:confirm:echo@1.0.0", answer=AsyncMock(),
                                message=SimpleNamespace(message_id=44), edit_message_text=AsyncMock())
        update.callback_query = query
        started, release = asyncio.Event(), asyncio.Event()

        async def install(value):
            started.set()
            await release.wait()
            return await manager._operation("install", value)

        manager.install = AsyncMock(side_effect=install)
        query.answer.side_effect = [TimedOut(), True, True]
        query.edit_message_text.side_effect = TimedOut()
        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            first = asyncio.create_task(plugin_install_callback(update, context))
            await asyncio.wait_for(started.wait(), 2)
            try:
                query.data = "host-plugin-install:confirm:other@1.0.0"
                await plugin_install_callback(update, context)
                self.assertIn("正在安装", query.answer.await_args.kwargs["text"])
            finally:
                release.set()
                await first
            await plugin_install_callback(update, context)
        manager.install.assert_awaited_once_with("echo@1.0.0")
        self.assertIn("已安装 echo", query.answer.await_args.kwargs["text"])
        self.assertIn("已安装 echo", update.effective_message.reply_text.await_args.args[0])

    async def test_manager_timeout_checks_actual_version_and_keeps_unknown_outcomes_explicit(self):
        from app.handlers.plugin_handler import plugin_command

        for version, expected in (("2.0.0", "当前版本为 2.0.0"), ("1.0.0", "待核对")):
            with self.subTest(version=version):
                update, context, manager = self._request(["update", "echo@2.0.0"])
                manager.update = AsyncMock(side_effect=TimeoutError("sensitive"))
                manager.status = Mock(return_value={"version": version})
                with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
                    await plugin_command(update, context)
                manager.status.assert_called_once_with("echo")
                self.assertIn(expected, update.effective_message.reply_text.await_args.args[0])
                self.assertNotIn("sensitive", str(update.effective_message.reply_text.await_args_list))

    async def test_plugin_overview_reuses_progress_message(self):
        from app.handlers.plugin_handler import plugin_command

        update, context, manager = self._request([])
        progress = SimpleNamespace(message_id=101, edit_text=AsyncMock())
        update.effective_message.reply_text.return_value = progress
        async def candidates():
            update.effective_message.reply_text.assert_awaited_once_with("正在获取模块列表…")
            return []
        manager.available_plugins = AsyncMock(side_effect=candidates)
        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_command(update, context)
        self.assertIn("模块管理", progress.edit_text.await_args.args[0])
        update.effective_message.reply_text.assert_awaited_once()

    async def test_lifecycle_subcommands_dispatch_exact_arguments(self):
        from app.handlers.plugin_handler import plugin_command

        cases = (
            ("install", "echo@1.0.0", "已安装"),
            ("update", "echo@2.0.0", "已更新至"),
            ("enable", "echo", "已启用"),
            ("disable", "echo", "已停用"),
            ("rollback", "echo", "已回滚到"),
            ("remove", "echo", "已移除"),
        )
        for command, raw, expected in cases:
            with self.subTest(command=command):
                update, context, manager = self._request([command, raw])
                with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
                    await plugin_command(update, context)
                before = [("status", raw)] if command == "rollback" else []
                self.assertEqual(manager.calls, before + [(command, raw)])
                messages = [call.args[0] for call in update.effective_message.reply_text.await_args_list]
                self.assertIn(f" {raw}…", messages[0])
                self.assertIn(expected, messages[-1])

    async def test_status_doctor_usage_and_authorization(self):
        from app.handlers.plugin_handler import plugin_command

        update, context, manager = self._request(["status", "echo"])
        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_command(update, context)
        self.assertEqual(manager.calls, [("status", "echo")])
        self.assertIn("echo", update.effective_message.reply_text.await_args.args[0])

        update, context, manager = self._request(["doctor"])
        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_command(update, context)
        self.assertEqual(manager.calls, [("doctor", None)])

        update, context, manager = self._request(["remove", "echo"], user_id=2)
        with patch("app.handlers.plugin_handler.init.check_user", return_value=False):
            await plugin_command(update, context)
        self.assertEqual(manager.calls, [])
        self.assertIn("无权", update.effective_message.reply_text.await_args.args[0])

        update, context, manager = self._request(["unknown"])
        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_command(update, context)
        self.assertIn("用法", update.effective_message.reply_text.await_args.args[0])

    async def test_dynamic_command_uses_current_route_without_handler_reload(self):
        from app.handlers.plugin_handler import dynamic_command_gateway

        first_client = AsyncMock()
        first_client.request.return_value = {
            "actions": [{"kind": "send_message", "text": "v1"}]
        }
        second_client = AsyncMock()
        second_client.request.return_value = {
            "actions": [{"kind": "send_message", "text": "v2"}]
        }
        routes = [
            SimpleNamespace(plugin_id="echo", client=first_client),
            SimpleNamespace(plugin_id="echo", client=second_client),
        ]
        router = Mock()
        router.command_route.side_effect = routes
        update, context, manager = self._request([], user_id=1)
        update.effective_message.text = "/echo hello world"
        context.application.bot_data.update({
            "telepiplex_plugin_router": router,
        })

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await dynamic_command_gateway(update, context)
            await dynamic_command_gateway(update, context)

        replies = [call.args[0] for call in update.effective_message.reply_text.await_args_list]
        self.assertEqual(replies, ["v1", "v2"])
        first_request = first_client.request.await_args.args
        self.assertEqual(first_request[0], "command.dispatch")
        self.assertEqual(first_request[1]["command"], "echo")
        self.assertEqual(first_request[1]["args"], ["hello", "world"])

    async def test_caption_reply_uses_only_current_owned_result_and_preserves_explicit_arguments(self):
        from app.handlers.plugin_handler import COORDINATOR_KEY, ROUTER_KEY, dynamic_command_gateway

        token = "f" * 12
        segment = SimpleNamespace(role="caption", owner_plugin_id="caption", operation_id="op",
                                  segment_id="seg", rendered_revision=3, message_id=42)
        record = SimpleNamespace(plugin_id="caption", state="completed", revision=3,
                                 details={"caption_reply": ["results", token]})
        coordinator = Mock()
        coordinator.find_message_segment.return_value = segment
        coordinator.get_segment.return_value = segment
        coordinator.get.return_value = record
        client, router = AsyncMock(), Mock()
        client.request.return_value = {"actions": []}
        router.command_route.return_value = SimpleNamespace(plugin_id="caption", client=client)
        update, context, _ = self._request([], user_id=1)
        context.application.bot_data.update({ROUTER_KEY: router, COORDINATOR_KEY: coordinator})
        message = update.effective_message

        async def dispatch(text):
            message.text = text
            await dynamic_command_gateway(update, context)
            return client.request.await_args.args[1]["args"]

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            message.reply_to_message = None
            self.assertEqual(await dispatch("/caption"), [])
            message.reply_to_message = SimpleNamespace(message_id=42, text="/caption remove " + token)
            self.assertEqual(await dispatch("/caption@mybot"), ["results", token])
            coordinator.find_message_segment.assert_called_once_with(10, 1, 42)
            self.assertEqual(await dispatch("/caption scan /Movies"), ["scan", "/Movies"])
            coordinator.get_segment.return_value = SimpleNamespace(message_id=43)
            self.assertEqual(await dispatch("/caption"), [])
            coordinator.get_segment.return_value = segment
            segment.rendered_revision = 2
            self.assertEqual(await dispatch("/caption"), [])
            segment.rendered_revision = 3
            for invalid in (["remove", token], ["resume", "bad"], ["results", token, "1"]):
                record.details["caption_reply"] = invalid
                self.assertEqual(await dispatch("/caption"), [])

    async def test_feature_session_routes_followup_text_and_closes_explicitly(self):
        from app.handlers.plugin_handler import (
            dynamic_command_gateway,
            dynamic_message_gateway,
        )

        client = AsyncMock()
        client.request.side_effect = [
            {"actions": [{"kind": "send_message", "text": "请输入名称"}],
             "session": {"state": "open"}},
            {"actions": [{"kind": "send_message", "text": "已完成"}],
             "session": {"state": "close"}},
        ]
        route = SimpleNamespace(plugin_id="download", client=client)
        router = Mock()
        router.command_route.return_value = route
        router.plugin_route.return_value = route
        update, context, _manager = self._request([], user_id=1)
        context.application.bot_data["telepiplex_plugin_router"] = router
        update.effective_message.text = "/auth"

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await dynamic_command_gateway(update, context)
            update.effective_message.text = "授权码"
            await dynamic_message_gateway(update, context)

        methods = [call.args[0] for call in client.request.await_args_list]
        self.assertEqual(methods, ["command.dispatch", "message.dispatch"])
        self.assertNotIn("telepiplex_plugin_sessions", context.application.bot_data)

    async def test_supported_link_without_session_routes_directly_to_feature(self):
        from app.handlers.plugin_handler import dynamic_message_gateway

        client = AsyncMock()
        client.request.return_value = {
            "actions": [{"kind": "send_message", "text": "已接收作品链接"}],
            "session": {"state": "close"},
        }
        route = SimpleNamespace(
            plugin_id="search",
            client=client,
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        router = Mock()
        router.direct_message_route.return_value = route
        update, context, _manager = self._request([], user_id=1)
        update.effective_message.text = (
            "分享《繁花》 "
            "https://m.douban.com/movie/subject/36490422/"
        )
        context.application.bot_data.update({
            "telepiplex_plugin_router": router,
        })

        with patch(
            "app.handlers.plugin_handler.init.check_user",
            return_value=True,
        ):
            await dynamic_message_gateway(update, context)

        router.direct_message_route.assert_called_once_with(
            update.effective_message.text
        )
        method, params = client.request.await_args.args
        self.assertEqual(method, "message.dispatch")
        self.assertEqual(params["text"], update.effective_message.text)
        update.effective_message.reply_text.assert_awaited_once_with(
            "已接收作品链接"
        )

    async def test_finished_or_invalid_operation_session_releases_the_next_direct_message(self):
        from app.runtime.interaction_coordinator import InteractionCoordinator
        from app.handlers.plugin_handler import dynamic_message_gateway

        cases = ("completed", "cancelled", "failed", "interrupted", "missing", "wrong_owner", "wrong_plugin")
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmpdir:
                coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
                self.addCleanup(coordinator.close)
                if case != "missing":
                    coordinator.report("rename" if case == "wrong_plugin" else "caption", {
                        "operation_id": "caption-finished", "chat_id": 20 if case == "wrong_owner" else 10,
                        "user_id": 1, "state": "awaiting_input" if case == "wrong_owner" else "completed" if case == "wrong_plugin" else case,
                        "stage": "completed", "status_text": "字幕处理完成", "control": "exit" if case == "wrong_owner" else "", "revision": 2,
                    })
                update, context, _manager = self._request([], user_id=1)
                update.effective_message.text = "https://www.themoviedb.org/movie/157336"
                search = SimpleNamespace(plugin_id="search", client=AsyncMock())
                search.client.request.return_value = {"actions": []}
                router = Mock()
                router.direct_message_route.return_value = search
                context.application.bot_data.update({
                    "telepiplex_interaction_coordinator": coordinator,
                    "telepiplex_plugin_router": router,
                    "telepiplex_plugin_sessions": {(10, 1): {
                        "plugin_id": "caption", "operation_id": "caption-finished", "expires_at": 9999999999,
                    }},
                })

                with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
                    await dynamic_message_gateway(update, context)

                self.assertNotIn("telepiplex_plugin_sessions", context.application.bot_data)
                router.plugin_route.assert_not_called()
                router.direct_message_route.assert_called_once_with(update.effective_message.text)
                search.client.request.assert_awaited_once()
                self.assertEqual(search.client.request.await_args.args[0], "message.dispatch")

    async def test_active_bound_operation_keeps_its_text_session(self):
        from app.runtime.interaction_coordinator import InteractionCoordinator
        from app.handlers.plugin_handler import dynamic_message_gateway

        with tempfile.TemporaryDirectory() as tmpdir:
            coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
            self.addCleanup(coordinator.close)
            coordinator.report("caption", {
                "operation_id": "caption-active", "chat_id": 10, "user_id": 1,
                "state": "awaiting_input", "stage": "metadata_choice", "status_text": "请选择作品",
                "control": "exit", "revision": 2,
            })
            update, context, _manager = self._request([], user_id=1)
            update.effective_message.text = "1"
            caption = SimpleNamespace(plugin_id="caption", client=AsyncMock())
            caption.client.request.return_value = {"actions": []}
            router = Mock()
            router.plugin_route.return_value = caption
            session = {"plugin_id": "caption", "operation_id": "caption-active", "expires_at": 9999999999}
            context.application.bot_data.update({
                "telepiplex_interaction_coordinator": coordinator,
                "telepiplex_plugin_router": router,
                "telepiplex_plugin_sessions": {(10, 1): deepcopy(session)},
            })

            with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
                await dynamic_message_gateway(update, context)

            router.direct_message_route.assert_not_called()
            caption.client.request.assert_awaited_once()
            self.assertEqual(context.application.bot_data["telepiplex_plugin_sessions"][(10, 1)], session)

    async def test_legacy_config_session_remains_usable_after_a_completed_operation(self):
        from app.runtime.interaction_coordinator import InteractionCoordinator
        from app.handlers.plugin_handler import dynamic_message_gateway

        with tempfile.TemporaryDirectory() as tmpdir:
            coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
            self.addCleanup(coordinator.close)
            coordinator.report("caption", {
                "operation_id": "caption-old", "chat_id": 10, "user_id": 1,
                "state": "completed", "stage": "completed", "status_text": "已完成",
                "control": "", "revision": 2,
            })
            update, context, _manager = self._request([], user_id=1)
            update.effective_message.text = "/字幕保存目录"
            caption = SimpleNamespace(plugin_id="caption", client=AsyncMock())
            caption.client.request.return_value = {"actions": []}
            router = Mock()
            router.plugin_route.return_value = caption
            session = {"plugin_id": "caption", "expires_at": 9999999999}
            context.application.bot_data.update({
                "telepiplex_interaction_coordinator": coordinator,
                "telepiplex_plugin_router": router,
                "telepiplex_plugin_sessions": {(10, 1): deepcopy(session)},
            })

            with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
                await dynamic_message_gateway(update, context)

            caption.client.request.assert_awaited_once()
            router.direct_message_route.assert_not_called()
            self.assertEqual(context.application.bot_data["telepiplex_plugin_sessions"][(10, 1)], session)

    async def test_active_button_only_operation_blocks_direct_message_dispatch(self):
        from app.handlers.plugin_handler import dynamic_message_gateway

        client = AsyncMock()
        route = SimpleNamespace(
            plugin_id="search",
            client=client,
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        router = Mock()
        router.direct_message_route.return_value = route
        coordinator = Mock()
        coordinator.active.return_value = SimpleNamespace(
            plugin_id="search",
            state="awaiting_input",
        )
        update, context, _manager = self._request([], user_id=1)
        update.effective_message.text = (
            "https://www.douban.com/doubanapp/dispatch/movie/"
            "36235977?dt_dapp=1"
        )
        context.application.bot_data.update({
            "telepiplex_plugin_router": router,
            "telepiplex_interaction_coordinator": coordinator,
        })

        with patch(
            "app.handlers.plugin_handler.init.check_user",
            return_value=True,
        ):
            await dynamic_message_gateway(update, context)

        router.direct_message_route.assert_not_called()
        client.request.assert_not_awaited()
        self.assertIn(
            "当前任务未结束",
            update.effective_message.reply_text.await_args.args[0],
        )

    async def test_route_loss_closes_feature_session_without_dispatch(self):
        from app.handlers.plugin_handler import dynamic_message_gateway

        update, context, _manager = self._request([], user_id=1)
        update.effective_message.text = "follow up"
        context.application.bot_data.update({
            "telepiplex_plugin_router": Mock(),
            "telepiplex_plugin_sessions": {
                (10, 1): {"plugin_id": "download", "expires_at": 9999999999},
            },
        })
        context.application.bot_data["telepiplex_plugin_router"].plugin_route.return_value = None

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await dynamic_message_gateway(update, context)

        self.assertNotIn("telepiplex_plugin_sessions", context.application.bot_data)
        self.assertIn("已结束", update.effective_message.reply_text.await_args.args[0])

    async def test_inline_keyboard_callback_must_belong_to_feature_namespace(self):
        from app.handlers.plugin_handler import dynamic_command_gateway

        client = AsyncMock()
        client.request.return_value = {
            "actions": [{
                "kind": "send_message",
                "text": "选择",
                "data": {"keyboard": [[
                    {"text": "安全", "callback_data": "echo:next"},
                    {"text": "越权", "callback_data": "other:next"},
                ]]},
            }]
        }
        manifest = SimpleNamespace(callbacks=("echo",))
        route = SimpleNamespace(plugin_id="echo", client=client, manifest=manifest)
        router = Mock()
        router.command_route.return_value = route
        update, context, _manager = self._request([], user_id=1)
        update.effective_message.text = "/echo"
        context.application.bot_data["telepiplex_plugin_router"] = router

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await dynamic_command_gateway(update, context)

        self.assertIn("暂时无法获取结果", update.effective_message.reply_text.await_args.args[0])

    async def test_feature_send_photo_action_preserves_namespaced_keyboard(self):
        from app.handlers.plugin_handler import _render_actions

        update, context, _manager = self._request([], user_id=1)
        update.effective_message.reply_photo = AsyncMock(
            return_value=SimpleNamespace(message_id=81)
        )
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        result = {
            "actions": [{
                "kind": "send_photo",
                "text": "候选 1",
                "data": {
                    "photo_url": "https://image.example/poster.jpg",
                    "keyboard": [[{
                        "text": "选择此项",
                        "callback_data": "search:select:p1:0",
                    }]],
                },
            }]
        }

        rendered, message_id, message_kind = await _render_actions(
            update, context, route, result
        )

        self.assertTrue(rendered)
        self.assertEqual(message_id, 81)
        self.assertEqual(message_kind, "photo")
        update.effective_message.reply_photo.assert_awaited_once()
        kwargs = update.effective_message.reply_photo.await_args.kwargs
        self.assertEqual(kwargs["photo"], "https://image.example/poster.jpg")
        self.assertEqual(
            kwargs["reply_markup"].inline_keyboard[0][0].callback_data,
            "search:select:p1:0",
        )

    async def test_rendered_feature_action_logs_the_exact_frontend_payload_and_message_id(self):
        from app.handlers import plugin_handler
        from app.handlers.plugin_handler import _render_actions

        update, context, _manager = self._request([], user_id=1)
        update.effective_message.reply_text.return_value = SimpleNamespace(
            message_id=912
        )
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        logger = Mock()

        with patch.object(plugin_handler.init, "logger", logger):
            rendered, message_id, message_kind = await _render_actions(
                update,
                context,
                route,
                {"actions": [{"kind": "send_message", "text": "前台完整文案"}]},
            )

        self.assertEqual((rendered, message_id, message_kind), (True, 912, "text"))
        call = logger.info.call_args
        self.assertEqual(call.kwargs["event_name"], "telegram.feature_action.delivered")
        fields = call.kwargs["diagnostic_fields"]
        self.assertEqual(fields["user_surface"]["text"], "前台完整文案")
        self.assertEqual(fields["user_surface"]["action"], "send_message")
        self.assertEqual(fields["output"]["message_id"], 912)
        self.assertEqual(fields["input"]["plugin_id"], "search")

    async def test_feature_feedback_logs_the_exact_frontend_reply(self):
        from app.handlers import plugin_handler
        from app.handlers.plugin_handler import _feature_feedback

        update, _context, _manager = self._request([], user_id=1)
        logger = Mock()

        with patch.object(plugin_handler.init, "logger", logger):
            await _feature_feedback(update, "❌ Feature 返回了无效响应。")

        call = logger.info.call_args
        self.assertEqual(call.kwargs["event_name"], "telegram.feedback.delivered")
        self.assertEqual(call.kwargs["diagnostic_fields"]["user_surface"], {
            "direction": "outgoing",
            "action": "send_message",
            "text": "❌ Feature 返回了无效响应。",
        })

    @patch("app.handlers.plugin_handler.build_poster_grid")
    async def test_feature_send_photo_grid_action(self, build_grid):
        from io import BytesIO
        from app.handlers.plugin_handler import _render_actions

        grid = BytesIO(b"grid")
        grid.name = "grid.jpg"
        build_grid.return_value = grid
        update, context, _manager = self._request([], user_id=1)
        update.effective_message.reply_photo = AsyncMock(
            return_value=SimpleNamespace(message_id=83)
        )
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        result = {"actions": [{
            "kind": "send_photo_grid",
            "text": "候选",
            "parse_mode": "HTML",
            "data": {
                "poster_items": [{
                    "number": 1,
                    "title": "候选一",
                    "poster_url": "https://image.example/one.jpg",
                }],
                "keyboard": [[{
                    "text": "1",
                    "callback_data": "search:select:p1:0",
                }]],
            },
        }]}

        rendered, message_id, message_kind = await _render_actions(
            update,
            context,
            route,
            result,
        )

        self.assertTrue(rendered)
        self.assertEqual((message_id, message_kind), (83, "photo"))
        self.assertIs(
            update.effective_message.reply_photo.await_args.kwargs["photo"],
            grid,
        )

    @patch(
        "app.handlers.plugin_handler.build_poster_grid",
        side_effect=RuntimeError(
            "poster_grid_no_images "
            "https://img9.doubanio.com/private/poster.jpg "
            "http_status:403"
        ),
    )
    async def test_feature_poster_grid_failure_logs_and_falls_back_to_text(
        self,
        _build_grid,
    ):
        from app.handlers.plugin_handler import _render_actions

        update, context, _manager = self._request([], user_id=1)
        update.effective_message.reply_text = AsyncMock(
            return_value=SimpleNamespace(message_id=85)
        )
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        result = {"actions": [{
            "kind": "send_photo_grid",
            "text": "候选文本",
            "data": {
                "poster_items": [{
                    "number": 1,
                    "title": "想见你",
                    "poster_url": "https://image.example/one.jpg",
                }],
                "keyboard": [[{
                    "text": "1. 想见你 (想見你) 2019",
                    "callback_data": "search:select:p1:0",
                }]],
            },
        }]}
        logger = Mock()

        with patch("app.handlers.plugin_handler.init.logger", logger):
            rendered, message_id, message_kind = await _render_actions(
                update,
                context,
                route,
                result,
            )

        self.assertTrue(rendered)
        self.assertEqual((message_id, message_kind), (85, "text"))
        update.effective_message.reply_photo.assert_not_called()
        update.effective_message.reply_text.assert_awaited_once()
        logged = logger.warning.call_args.args[0]
        self.assertIn("event=poster_grid_unavailable", logged)
        self.assertIn("http_status:403", logged)
        self.assertNotIn("img9.doubanio.com/private", logged)

    @patch("app.handlers.plugin_handler.build_poster_grid")
    async def test_long_html_photo_caption_falls_back_to_bounded_plain_text(
        self, build_grid
    ):
        from io import BytesIO
        from app.handlers.plugin_handler import _render_actions

        grid = BytesIO(b"grid")
        grid.name = "grid.jpg"
        build_grid.return_value = grid
        update, context, _manager = self._request([], user_id=1)
        update.effective_message.reply_photo = AsyncMock(
            return_value=SimpleNamespace(message_id=84)
        )
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        result = {"actions": [{
            "kind": "send_photo_grid",
            "text": "<b>" + ("候选内容" * 400) + "</b>",
            "parse_mode": "HTML",
            "data": {
                "poster_items": [{
                    "number": 1,
                    "title": "候选一",
                    "poster_url": "https://image.example/one.jpg",
                }],
            },
        }]}

        await _render_actions(update, context, route, result)

        kwargs = update.effective_message.reply_photo.await_args.kwargs
        self.assertLessEqual(len(kwargs["caption"]), 1024)
        self.assertNotIn("<b>", kwargs["caption"])
        self.assertNotIn("parse_mode", kwargs)

    async def test_feature_photo_failure_falls_back_to_same_text_card(self):
        from app.handlers.plugin_handler import _render_actions

        update, context, _manager = self._request([], user_id=1)
        update.effective_message.reply_photo = AsyncMock(
            side_effect=RuntimeError("image unavailable")
        )
        update.effective_message.reply_text = AsyncMock(
            return_value=SimpleNamespace(message_id=82)
        )
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        result = {"actions": [{
            "kind": "send_photo",
            "text": "候选 1",
            "data": {"photo_url": "https://image.example/poster.jpg"},
        }]}

        rendered, _message_id, message_kind = await _render_actions(
            update, context, route, result
        )

        self.assertTrue(rendered)
        self.assertEqual(message_kind, "text")
        update.effective_message.reply_text.assert_awaited_once_with("候选 1")

    async def test_feature_rejects_non_https_photo_url(self):
        from app.handlers.plugin_handler import _render_actions

        update, context, _manager = self._request([], user_id=1)
        update.effective_message.reply_photo = AsyncMock()
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        result = {"actions": [{
            "kind": "send_photo",
            "text": "候选 1",
            "data": {"photo_url": "http://image.example/poster.jpg"},
        }]}

        rendered, message_id, message_kind = await _render_actions(
            update, context, route, result
        )

        self.assertFalse(rendered)
        self.assertIsNone(message_id)
        self.assertIsNone(message_kind)
        update.effective_message.reply_photo.assert_not_awaited()
        self.assertIn(
            "暂时无法获取结果",
            update.effective_message.reply_text.await_args.args[0],
        )

    async def test_feature_text_update_on_photo_edits_original_caption(self):
        from app.handlers.plugin_handler import _render_actions

        update, context, _manager = self._request([], user_id=1)
        update.effective_message.message_id = 55
        update.effective_message.photo = [SimpleNamespace(file_id="poster")]
        update.effective_message.edit_text = AsyncMock()
        update.effective_message.edit_caption = AsyncMock(
            return_value=SimpleNamespace(message_id=55)
        )
        update.effective_message.reply_text = AsyncMock(
            return_value=SimpleNamespace(message_id=82)
        )
        route = SimpleNamespace(
            plugin_id="search",
            manifest=SimpleNamespace(callbacks=("search",)),
        )

        rendered, message_id, message_kind = await _render_actions(
            update,
            context,
            route,
            {"actions": [{
                "kind": "edit_message",
                "text": "正在搜索片源",
            }]},
        )

        self.assertTrue(rendered)
        self.assertEqual((message_id, message_kind), (55, "photo"))
        update.effective_message.edit_text.assert_not_awaited()
        update.effective_message.edit_caption.assert_awaited_once_with(
            caption="正在搜索片源", reply_markup={"inline_keyboard": []},
        )
        update.effective_message.reply_text.assert_not_awaited()

    async def test_sync_photo_edit_timeout_retries_original_card(self):
        from telegram.error import BadRequest, TimedOut
        from app.handlers.plugin_handler import _render_actions

        for not_modified in (False, True):
            with self.subTest(not_modified=not_modified):
                update, context, _manager = self._request([], user_id=1)
                message = update.effective_message
                message.message_id = 55
                message.photo = [SimpleNamespace(file_id="poster")]
                message.edit_media = AsyncMock(side_effect=[
                    TimedOut(),
                    BadRequest("Message is not modified") if not_modified
                    else SimpleNamespace(message_id=55),
                ])
                message.reply_text = AsyncMock(return_value=SimpleNamespace(message_id=82))
                message.reply_photo = AsyncMock()
                update.callback_query = SimpleNamespace(edit_message_reply_markup=AsyncMock())
                route = SimpleNamespace(plugin_id="sync", manifest=SimpleNamespace(callbacks=("sync",)))
                rendered, message_id, kind = await _render_actions(update, context, route, {
                    "actions": [{"kind": "edit_photo", "text": "海报 2",
                        "data": {"photo_url": "https://image.example/2.jpg", "keyboard": [[{
                            "text": "选择", "callback_data": "sync:choice:1:n:pick:1",
                        }]]}}],
                })
                self.assertTrue(rendered)
                self.assertEqual((message_id, kind), (55, "photo"))
                self.assertEqual(message.edit_media.await_count, 2)
                for call in message.edit_media.await_args_list:
                    self.assertEqual(call.kwargs["media"].caption, "海报 2")
                    self.assertEqual(call.kwargs["reply_markup"].inline_keyboard[0][0].callback_data,
                                     "sync:choice:1:n:pick:1")
                message.reply_text.assert_not_awaited()
                message.reply_photo.assert_not_awaited()
                update.callback_query.edit_message_reply_markup.assert_not_awaited()

    async def test_sync_photo_edit_exhaustion_preserves_cursor_and_can_recover(self):
        from telegram.error import TimedOut
        from app.handlers.plugin_handler import handle_feature_result
        from app.runtime.interaction_coordinator import InteractionCoordinator

        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        coordinator = InteractionCoordinator(Path(temporary.name) / "host.db")
        self.addCleanup(coordinator.close)
        operation = {"operation_id": "sync-edit", "chat_id": 10, "user_id": 1,
            "state": "awaiting_input", "stage": "artwork", "control": "cancel",
            "status_text": "海报 1", "revision": 1, "details": {}}
        coordinator.report("sync", operation)
        coordinator.set_message_id("sync-edit", 55, "photo")
        update, context, _manager = self._request([], user_id=1)
        message = update.effective_message
        message.message_id = 55
        message.photo = [SimpleNamespace(file_id="poster")]
        message.edit_media = AsyncMock(side_effect=TimedOut())
        message.reply_text = AsyncMock(return_value=SimpleNamespace(message_id=82))
        message.reply_photo = AsyncMock()
        update.callback_query = SimpleNamespace(edit_message_reply_markup=AsyncMock())
        context.application.bot_data["telepiplex_interaction_coordinator"] = coordinator
        route = SimpleNamespace(plugin_id="sync", manifest=SimpleNamespace(callbacks=("sync",)))
        result = {"operation": {**operation, "revision": 2, "status_text": "海报 2"},
            "actions": [{"kind": "edit_photo", "text": "海报 2",
                "data": {"photo_url": "https://image.example/2.jpg", "keyboard": [[{
                    "text": "选择", "callback_data": "sync:choice:1:n:pick:1",
                }]]}}]}
        await handle_feature_result(update, context, route, result)
        current = coordinator.get("sync-edit")
        self.assertEqual((current.message_id, current.message_kind), (55, "photo"))
        self.assertEqual(message.edit_media.await_count, 3)
        self.assertIsNone(coordinator.get_message_cleanup("sync-edit", 55))
        message.reply_text.assert_not_awaited()
        message.reply_photo.assert_not_awaited()
        update.callback_query.edit_message_reply_markup.assert_not_awaited()

        message.edit_media.side_effect = None
        message.edit_media.return_value = SimpleNamespace(message_id=55)
        await handle_feature_result(update, context, route, result)
        current = coordinator.get("sync-edit")
        self.assertEqual((current.message_id, current.message_kind), (55, "photo"))
        self.assertEqual(message.edit_media.await_count, 4)
        self.assertIsNone(coordinator.get_message_cleanup("sync-edit", 55))

    async def test_sync_text_edit_exhaustion_preserves_original_controls(self):
        from telegram.error import TimedOut
        from app.handlers.plugin_handler import _render_actions

        for photo in (False, True):
            with self.subTest(photo=photo):
                update, context, _manager = self._request([], user_id=1)
                message = update.effective_message
                message.message_id = 55
                message.photo = [SimpleNamespace(file_id="poster")] if photo else []
                message.edit_text = AsyncMock(side_effect=TimedOut())
                message.edit_caption = AsyncMock(side_effect=TimedOut())
                message.reply_text = AsyncMock()
                update.callback_query = SimpleNamespace(edit_message_reply_markup=AsyncMock())
                route = SimpleNamespace(plugin_id="sync", manifest=SimpleNamespace(callbacks=("sync",)))
                rendered, message_id, kind = await _render_actions(update, context, route, {
                    "actions": [{"kind": "edit_message", "text": "正在处理",
                        "data": {"keyboard": [[{
                            "text": "取消任务", "callback_data": "sync:cancel",
                        }]]}}],
                })
                self.assertFalse(rendered)
                self.assertEqual((message_id, kind), (None, None))
                editor = message.edit_caption if photo else message.edit_text
                self.assertEqual(editor.await_count, 3)
                message.reply_text.assert_not_awaited()
                update.callback_query.edit_message_reply_markup.assert_not_awaited()

    async def test_retired_callback_clears_only_its_message_without_replaying(self):
        import yaml
        from app.handlers.plugin_handler import dynamic_callback_gateway
        from app.runtime.capability_router import CapabilityRouter
        from app.runtime.plugin_manifest import PluginManifest

        manifest = PluginManifest.from_mapping(yaml.safe_load(
            (Path(__file__).resolve().parents[1] / "features/sync/manifest.yaml")
            .read_text(encoding="utf-8")
        ))
        client = AsyncMock()
        router = CapabilityRouter()
        router.activate("sync", manifest, client)
        keyboards = {88: ["plex:scan:all"], 99: ["sync:scan:all"]}
        feedback = []

        async def answer(*, text):
            feedback.append(text)

        async def clear_clicked(*, reply_markup):
            keyboards[88] = reply_markup

        update = SimpleNamespace(
            update_id=100,
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=10),
            callback_query=SimpleNamespace(
                data="plex:scan:all",
                message=SimpleNamespace(message_id=88),
                answer=answer,
                edit_message_reply_markup=clear_clicked,
            ),
        )
        context = SimpleNamespace(application=SimpleNamespace(bot_data={
            "telepiplex_plugin_router": router,
        }))
        with patch("app.handlers.plugin_handler.init.check_user", return_value=False):
            await dynamic_callback_gateway(update, context)
        self.assertEqual(keyboards[88], ["plex:scan:all"])
        self.assertEqual(feedback, [])
        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await dynamic_callback_gateway(update, context)
        self.assertIsNone(keyboards[88])
        self.assertEqual(keyboards[99], ["sync:scan:all"])
        self.assertEqual(len(feedback), 1)
        self.assertIn("失效", feedback[0])
        client.request.assert_not_awaited()

    async def test_callback_routes_namespace_and_rejects_unknown_response_action(self):
        from app.handlers.plugin_handler import dynamic_callback_gateway

        client = AsyncMock()
        client.request.return_value = {
            "actions": [{"kind": "run_shell", "text": "forbidden"}]
        }
        router = Mock()
        router.callback_route.return_value = SimpleNamespace(plugin_id="echo", client=client)
        update = Mock()
        update.update_id = 100
        update.effective_user.id = 1
        update.effective_chat.id = 10
        update.effective_message.reply_text = AsyncMock()
        update.callback_query.edit_message_text = AsyncMock()
        update.callback_query.data = "echo:next"
        update.callback_query.answer = AsyncMock()
        context = Mock()
        context.application.bot_data = {"telepiplex_plugin_router": router}

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await dynamic_callback_gateway(update, context)

        update.callback_query.answer.assert_awaited_once()
        client.request.assert_awaited_once()
        self.assertIn(
            "暂时无法获取结果",
            update.callback_query.edit_message_text.await_args.args[0],
        )
        update.effective_message.reply_text.assert_not_awaited()

    async def test_feature_callback_acknowledges_with_progress_feedback(self):
        from app.handlers.plugin_handler import dynamic_callback_gateway

        client = AsyncMock()
        client.request.return_value = {
            "actions": [{"kind": "edit_message", "text": "已完成"}]
        }
        route = SimpleNamespace(
            plugin_id="search",
            client=client,
            manifest=SimpleNamespace(callbacks=("search",)),
        )
        router = Mock()
        router.callback_route.return_value = route
        update = Mock()
        update.update_id = 100
        update.effective_user.id = 1
        update.effective_chat.id = 10
        update.effective_message.reply_text = AsyncMock()
        update.effective_message.edit_text = AsyncMock()
        update.callback_query.data = "search:confirm:plan-a"
        update.callback_query.answer = AsyncMock()
        context = Mock()
        context.application.bot_data = {"telepiplex_plugin_router": router}

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await dynamic_callback_gateway(update, context)

        update.callback_query.answer.assert_awaited_once_with(
            text="正在处理…",
        )
        update.effective_message.edit_text.assert_awaited_once()

    async def test_encoded_callback_cancellation_always_releases_claim(self):
        from app.handlers.plugin_handler import dynamic_callback_gateway

        client = SimpleNamespace(
            request=AsyncMock(side_effect=asyncio.CancelledError()),
        )
        router = Mock()
        router.callback_route.return_value = SimpleNamespace(
            plugin_id="search",
            client=client,
        )
        update = SimpleNamespace(
            update_id=100,
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=10),
            callback_query=SimpleNamespace(
                data="~1.1~search:select:p1:0",
                answer=AsyncMock(),
            ),
        )
        context = SimpleNamespace(application=SimpleNamespace(bot_data={
            "telepiplex_plugin_router": router,
            "telepiplex_interaction_coordinator": Mock(),
        }))
        release = AsyncMock(return_value=None)

        with (
            patch(
                "app.handlers.plugin_handler.init.check_user",
                return_value=True,
            ),
            patch(
                "app.handlers.plugin_handler.callback_dispatch_data",
                return_value="search:select:p1:0",
            ),
            patch(
                "app.handlers.plugin_handler.release_callback_dispatch",
                release,
            ),
        ):
            with self.assertRaises(asyncio.CancelledError):
                await dynamic_callback_gateway(update, context)

        release.assert_awaited_once()
        update.callback_query.answer.assert_not_awaited()

    async def test_callback_cancelled_while_release_waits_still_finishes_release(self):
        from app.handlers.plugin_handler import dynamic_callback_gateway

        client = SimpleNamespace(
            request=AsyncMock(return_value={"actions": []}),
        )
        router = Mock()
        router.callback_route.return_value = SimpleNamespace(
            plugin_id="search",
            client=client,
        )
        update = SimpleNamespace(
            update_id=100,
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=10),
            callback_query=SimpleNamespace(
                data="~1.1~search:select:p1:0",
                answer=AsyncMock(),
            ),
        )
        context = SimpleNamespace(application=SimpleNamespace(bot_data={
            "telepiplex_plugin_router": router,
            "telepiplex_interaction_coordinator": Mock(),
        }))
        release_started = asyncio.Event()
        release_allowed = asyncio.Event()
        release_calls = 0

        async def blocked_release(*_args):
            nonlocal release_calls
            release_calls += 1
            release_started.set()
            await release_allowed.wait()
            return None

        with (
            patch(
                "app.handlers.plugin_handler.init.check_user",
                return_value=True,
            ),
            patch(
                "app.handlers.plugin_handler.callback_dispatch_data",
                return_value="search:select:p1:0",
            ),
            patch(
                "app.handlers.plugin_handler.release_callback_dispatch",
                side_effect=blocked_release,
            ),
        ):
            gateway = asyncio.create_task(
                dynamic_callback_gateway(update, context)
            )
            await release_started.wait()
            gateway.cancel()
            await asyncio.sleep(0)
            cancelled_before_release = gateway.done()
            release_allowed.set()
            with self.assertRaises(asyncio.CancelledError):
                await gateway

        self.assertFalse(cancelled_before_release)
        self.assertEqual(release_calls, 1)

    async def test_encoded_callback_auth_change_releases_claim(self):
        from app.handlers.plugin_handler import dynamic_callback_gateway

        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            callback_query=SimpleNamespace(
                data="~1.1~search:select:p1:0",
                answer=AsyncMock(),
            ),
        )
        context = SimpleNamespace(application=SimpleNamespace(bot_data={
            "telepiplex_interaction_coordinator": Mock(),
        }))
        release = AsyncMock(return_value=None)

        with (
            patch(
                "app.handlers.plugin_handler.init.check_user",
                return_value=False,
            ),
            patch(
                "app.handlers.plugin_handler.release_callback_dispatch",
                release,
            ),
        ):
            await dynamic_callback_gateway(update, context)

        release.assert_awaited_once()
        update.callback_query.answer.assert_not_awaited()

    async def test_encoded_callback_state_change_does_not_answer_twice(self):
        from app.handlers.plugin_handler import dynamic_callback_gateway

        update = SimpleNamespace(
            effective_user=SimpleNamespace(id=1),
            callback_query=SimpleNamespace(
                data="~1.1~search:select:p1:0",
                answer=AsyncMock(),
            ),
        )
        context = SimpleNamespace(application=SimpleNamespace(bot_data={
            "telepiplex_interaction_coordinator": Mock(),
        }))
        release = AsyncMock(return_value=None)

        with (
            patch(
                "app.handlers.plugin_handler.init.check_user",
                return_value=True,
            ),
            patch(
                "app.handlers.plugin_handler.callback_dispatch_data",
                return_value=None,
            ),
            patch(
                "app.handlers.plugin_handler.release_callback_dispatch",
                release,
            ),
        ):
            await dynamic_callback_gateway(update, context)

        release.assert_awaited_once()
        update.callback_query.answer.assert_not_awaited()

    async def test_manager_error_is_sanitized_and_does_not_escape_handler(self):
        from app.runtime.plugin_manager import PluginOperationError
        from app.handlers.plugin_handler import plugin_command

        update, context, manager = self._request(["enable", "echo"])
        manager.enable = AsyncMock(
            side_effect=PluginOperationError("enable_failed", "token=secret-value")
        )

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_command(update, context)

        message = update.effective_message.reply_text.await_args_list[-1].args[0]
        self.assertIn("启用失败", message)
        self.assertNotIn("enable_failed", message)
        self.assertNotIn("secret-value", message)

    async def test_successful_lifecycle_reports_command_menu_sync_failure(self):
        from app.runtime.capability_router import CapabilityRouter
        from app.handlers.plugin_handler import plugin_command

        update, context, manager = self._request(["enable", "echo"])
        context.application.bot_data["telepiplex_plugin_router"] = CapabilityRouter()
        context.application.bot.set_my_commands = AsyncMock(
            side_effect=RuntimeError("telegram unavailable")
        )

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_command(update, context)

        self.assertEqual(manager.calls, [("enable", "echo")])
        context.application.bot.set_my_commands.assert_awaited_once()
        message = update.effective_message.reply_text.await_args_list[-1].args[0]
        self.assertIn("命令菜单暂未更新", message)
        self.assertEqual(message.count("已启用"), 1)

    async def test_disabling_feature_clears_its_sessions(self):
        from app.handlers.plugin_handler import plugin_command

        update, context, manager = self._request(["disable", "echo"])
        context.application.bot_data["telepiplex_plugin_sessions"] = {
            (10, 1): {"plugin_id": "echo", "expires_at": 9999999999},
            (20, 2): {"plugin_id": "other", "expires_at": 9999999999},
        }
        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_command(update, context)

        sessions = context.application.bot_data["telepiplex_plugin_sessions"]
        self.assertEqual(list(sessions.values())[0]["plugin_id"], "other")

    async def test_disabling_feature_interrupts_its_operation_and_clears_buttons(self):
        from app.runtime.interaction_coordinator import InteractionCoordinator
        from app.handlers.plugin_handler import plugin_command

        with tempfile.TemporaryDirectory() as tmpdir:
            coordinator = InteractionCoordinator(Path(tmpdir) / "host.db")
            self.addCleanup(coordinator.close)
            record = coordinator.report("echo", {
                "operation_id": "op-disabled",
                "chat_id": 10,
                "user_id": 1,
                "state": "awaiting_input",
                "stage": "selection",
                "status_text": "等待选择",
                "control": "exit",
                "revision": 1,
                "details": {"keyboard": [[{
                    "text": "旧选项",
                    "callback_data": "echo:select:1",
                }]]},
            })
            coordinator.set_message_id(record.operation_id, 55)
            update, context, manager = self._request(
                ["disable", "echo"], user_id=1
            )
            manager.router.snapshot.plugin_ids = ("other",)
            context.application.bot_data[
                "telepiplex_interaction_coordinator"
            ] = coordinator
            context.application.bot_data[
                "telepiplex_plugin_router"
            ] = manager.router
            context.application.bot = SimpleNamespace(
                edit_message_text=AsyncMock(),
                edit_message_reply_markup=AsyncMock(),
                send_message=AsyncMock(),
                set_my_commands=AsyncMock(),
            )

            with patch(
                "app.handlers.plugin_handler.init.check_user",
                return_value=True,
            ):
                await plugin_command(update, context)

            current = coordinator.get("op-disabled")
            self.assertEqual(current.state, "interrupted")
            context.application.bot.edit_message_text.assert_awaited_once()
            self.assertIsNone(
                context.application.bot.edit_message_text.await_args.kwargs[
                    "reply_markup"
                ]
            )

    async def test_manual_update_clears_stale_host_config_state(self):
        from app.handlers.plugin_handler import plugin_command

        update, context, manager = self._request(["update", "echo@2.0.0"])
        context.user_data.update({
            "host_config_plugins": ["echo"],
            "host_config_plugin": "echo",
        })

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_command(update, context)

        self.assertEqual(context.user_data, {})
        markup = update.effective_message.reply_text.await_args_list[-1].kwargs[
            "reply_markup"
        ]
        self.assertEqual(
            markup.inline_keyboard[0][0].callback_data,
            "host-config-direct:echo",
        )

    async def test_host_update_callback_requires_authorization_and_confirmation(self):
        from app.handlers.plugin_handler import plugin_update_callback

        update, context, manager = self._request([], user_id=1)
        update.callback_query = Mock()
        update.callback_query.data = "host-plugin-update:confirm:echo@1.1.0"
        update.callback_query.answer = AsyncMock()
        update.callback_query.edit_message_text = AsyncMock()

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_update_callback(update, context)

        self.assertEqual(manager.calls, [("update", "echo@1.1.0")])
        update.callback_query.answer.assert_awaited_once()
        self.assertIn(
            "1.0.0",
            update.callback_query.edit_message_text.await_args_list[-1].args[0],
        )

        update, context, manager = self._request([], user_id=2)
        update.callback_query = Mock()
        update.callback_query.data = "host-plugin-update:confirm:echo@1.1.0"
        update.callback_query.answer = AsyncMock()
        update.callback_query.edit_message_text = AsyncMock()
        with patch("app.handlers.plugin_handler.init.check_user", return_value=False):
            await plugin_update_callback(update, context)
        self.assertEqual(manager.calls, [])

    async def test_host_update_callback_can_decline_without_update(self):
        from app.handlers.plugin_handler import plugin_update_callback

        update, context, manager = self._request([], user_id=1)
        update.callback_query = Mock()
        update.callback_query.data = "host-plugin-update:decline:echo@1.1.0"
        update.callback_query.answer = AsyncMock()
        update.callback_query.edit_message_text = AsyncMock()

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_update_callback(update, context)

        self.assertEqual(manager.calls, [])
        self.assertIn(
            "已跳过本次更新",
            update.callback_query.edit_message_text.await_args.args[0],
        )

    async def test_expired_update_callback_answer_does_not_abort_update(self):
        from telegram.error import BadRequest
        from app.handlers.plugin_handler import plugin_update_callback

        update, context, manager = self._request([], user_id=1)
        update.callback_query = Mock()
        update.callback_query.data = (
            "host-plugin-update:confirm:echo@1.1.0"
        )
        update.callback_query.answer = AsyncMock(side_effect=BadRequest(
            "Query is too old and response timeout expired or query id is invalid"
        ))
        update.callback_query.edit_message_text = AsyncMock()

        with patch(
            "app.handlers.plugin_handler.init.check_user",
            return_value=True,
        ):
            await plugin_update_callback(update, context)

        self.assertEqual(manager.calls, [("update", "echo@1.1.0")])
        self.assertIn(
            "1.0.0",
            update.callback_query.edit_message_text.await_args_list[-1].args[0],
        )

    async def test_update_success_clears_stale_config_state_and_links_current_wizard(self):
        from app.handlers.plugin_handler import plugin_update_callback

        update, context, manager = self._request([], user_id=1)
        update.callback_query = Mock()
        update.callback_query.data = "host-plugin-update:confirm:download@1.0.1"
        update.callback_query.answer = AsyncMock()
        update.callback_query.edit_message_text = AsyncMock()
        context.user_data.update({
            "host_config_plugins": ["download"],
            "host_config_plugin": "download",
        })
        manager.update = AsyncMock(return_value=SimpleNamespace(
            state="active", plugin_id="download", version="1.0.1",
            message="Feature updated", details={},
        ))

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_update_callback(update, context)

        self.assertEqual(context.user_data, {})
        markup = update.callback_query.edit_message_text.await_args_list[-1].kwargs[
            "reply_markup"
        ]
        self.assertEqual(
            markup.inline_keyboard[0][0].callback_data,
            "host-config-direct:download",
        )

    async def test_update_success_shows_version_without_migration_keys_or_values(self):
        from app.handlers.plugin_handler import plugin_update_callback

        update, context, manager = self._request([], user_id=1)
        update.callback_query = Mock()
        update.callback_query.data = "host-plugin-update:confirm:echo@2.0.0"
        update.callback_query.answer = AsyncMock()
        update.callback_query.edit_message_text = AsyncMock()
        manager.update = AsyncMock(return_value=SimpleNamespace(
            state="active", plugin_id="echo", version="2.0.0",
            message="Feature updated",
            details={
                "config_added_keys": ["mcp.path", "service.timeout"],
                "config_removed_keys": ["ai"],
                "config_values": {"api_key": "operator-secret"},
            },
        ))

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_update_callback(update, context)

        message = update.callback_query.edit_message_text.await_args_list[-1].args[0]
        self.assertEqual(message, "echo · 已更新至 2.0.0")
        self.assertNotIn("operator-secret", message)

    async def test_host_update_callback_sanitizes_manager_errors(self):
        from app.runtime.plugin_manager import PluginOperationError
        from app.handlers.plugin_handler import plugin_update_callback

        update, context, manager = self._request([], user_id=1)
        update.callback_query = Mock()
        update.callback_query.data = "host-plugin-update:confirm:echo@1.1.0"
        update.callback_query.answer = AsyncMock()
        update.callback_query.edit_message_text = AsyncMock()
        manager.update = AsyncMock(side_effect=PluginOperationError(
            "update_failed",
            "token=secret-value",
        ))

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_update_callback(update, context)

        message = update.callback_query.edit_message_text.await_args_list[-1].args[0]
        self.assertIn("更新失败", message)
        self.assertNotIn("update_failed", message)
        self.assertNotIn("secret-value", message)

    async def test_host_update_callback_links_to_repair_without_internal_paths(self):
        from app.runtime.plugin_manager import PluginOperationError
        from app.handlers.plugin_handler import plugin_update_callback

        update, context, manager = self._request([], user_id=1)
        update.callback_query = Mock()
        update.callback_query.data = "host-plugin-update:confirm:echo@2.0.0"
        update.callback_query.answer = AsyncMock()
        update.callback_query.edit_message_text = AsyncMock()
        manager.update = AsyncMock(side_effect=PluginOperationError(
            "config_migration_required",
            "plugin config cannot be migrated automatically",
            {
                "config_error_paths": ["legacy", "service.timeout"],
                "config_value": "operator-secret",
            },
        ))

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_update_callback(update, context)

        message = update.callback_query.edit_message_text.await_args_list[-1].args[0]
        self.assertEqual(message, "请在 /config 打开“迁移诊断与修复”。")
        self.assertNotIn("operator-secret", message)

    async def test_plugin_overview_lists_ready_and_blocked_candidates(self):
        from app.handlers.plugin_handler import plugin_command

        update, context, manager = self._request([], user_id=1)
        manager.doctor = Mock(return_value=[])
        manager.candidates = [
            SimpleNamespace(
                plugin_id="download",
                target_version="1.0.0",
                reference="download@1.0.0",
                ready=True,
                missing_capabilities=(),
                dependency_plugins=(),
            ),
            SimpleNamespace(
                plugin_id="search",
                target_version="1.0.0",
                reference="search@1.0.0",
                ready=False,
                missing_capabilities=("download.provider",),
                dependency_plugins=("download",),
            ),
            SimpleNamespace(
                plugin_id="orphan",
                target_version="1.0.0",
                reference="orphan@1.0.0",
                ready=False,
                missing_capabilities=("missing.provider",),
                dependency_plugins=(),
            ),
        ]

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_command(update, context)

        self.assertEqual(manager.calls, [])
        call = update.effective_message.reply_text.await_args
        self.assertIn("download", call.args[0])
        self.assertIn("先安装：download", call.args[0])
        self.assertIn("缺少能力：missing.provider", call.args[0])
        buttons = call.kwargs["reply_markup"].inline_keyboard
        self.assertEqual(len(buttons), 1)
        self.assertEqual(
            buttons[0][0].callback_data,
            "host-plugin-install:confirm:download@1.0.0",
        )

    async def test_plugin_overview_lists_update_action_for_installed_feature(self):
        from app.handlers.plugin_handler import plugin_command

        update, context, manager = self._request([], user_id=1)
        manager.doctor = Mock(return_value=[{
            "plugin_id": "download",
            "state": "active",
            "version": "1.0.0",
        }])
        manager.updates = [SimpleNamespace(
            plugin_id="download",
            current_version="1.0.0",
            target_version="1.1.0",
            reference="download@1.1.0",
        )]

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_command(update, context)

        call = update.effective_message.reply_text.await_args
        message = call.args[0]
        self.assertEqual(message.count("download 1.0.0"), 1)
        self.assertIn("download 1.0.0 → 1.1.0", message)
        callbacks = [
            row[0].callback_data
            for row in call.kwargs["reply_markup"].inline_keyboard
        ]
        self.assertIn(
            "host-plugin-update:confirm:download@1.1.0",
            callbacks,
        )

    async def test_plugin_overview_keeps_install_buttons_when_update_discovery_fails(self):
        from app.runtime.plugin_catalog import CatalogError
        from app.handlers.plugin_handler import plugin_command

        update, context, manager = self._request([], user_id=1)
        manager.available_updates = AsyncMock(side_effect=CatalogError(
            "updates_unavailable",
            "network token=secret-value",
        ))
        manager.candidates = [SimpleNamespace(
            plugin_id="download",
            target_version="1.0.0",
            reference="download@1.0.0",
            ready=True,
            missing_capabilities=(),
            dependency_plugins=(),
        )]

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_command(update, context)

        call = update.effective_message.reply_text.await_args
        message = call.args[0]
        callbacks = [
            row[0].callback_data
            for row in call.kwargs["reply_markup"].inline_keyboard
        ]
        self.assertIn("模块列表可能不完整", message)
        self.assertNotIn("updates_unavailable", message)
        self.assertNotIn("secret-value", message)
        self.assertIn(
            "host-plugin-install:confirm:download@1.0.0",
            callbacks,
        )

    async def test_plugin_overview_keeps_update_buttons_when_install_discovery_fails(self):
        from app.runtime.plugin_catalog import CatalogError
        from app.handlers.plugin_handler import plugin_command

        update, context, manager = self._request([], user_id=1)
        manager.available_plugins = AsyncMock(side_effect=CatalogError(
            "catalog_unavailable",
            "network api_key=secret-value",
        ))
        manager.updates = [SimpleNamespace(
            plugin_id="download",
            current_version="1.0.0",
            target_version="1.1.0",
            reference="download@1.1.0",
        )]

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_command(update, context)

        call = update.effective_message.reply_text.await_args
        message = call.args[0]
        callbacks = [
            row[0].callback_data
            for row in call.kwargs["reply_markup"].inline_keyboard
        ]
        self.assertIn("模块列表可能不完整", message)
        self.assertNotIn("catalog_unavailable", message)
        self.assertNotIn("secret-value", message)
        self.assertIn(
            "host-plugin-update:confirm:download@1.1.0",
            callbacks,
        )

    async def test_plugin_overview_links_installed_features_to_config_ui(self):
        from app.handlers.plugin_handler import plugin_command

        update, context, manager = self._request([], user_id=1)
        manager.available_plugins = AsyncMock(return_value=[])

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_command(update, context)

        buttons = update.effective_message.reply_text.await_args.kwargs[
            "reply_markup"
        ].inline_keyboard
        self.assertEqual(buttons[0][0].callback_data, "host-config-open")
        self.assertIn("配置", buttons[0][0].text)

    async def test_plugin_overview_keeps_manual_entry_when_catalog_is_unavailable(self):
        from app.runtime.plugin_catalog import CatalogError
        from app.handlers.plugin_handler import plugin_command

        update, context, manager = self._request([], user_id=1)
        manager.available_plugins = AsyncMock(side_effect=CatalogError(
            "catalog_unavailable",
            "network token=secret-value",
        ))

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_command(update, context)

        message = update.effective_message.reply_text.await_args.args[0]
        self.assertIn("模块列表可能不完整", message)
        self.assertNotIn("catalog_unavailable", message)
        self.assertIn("/plugin help", message)
        self.assertNotIn("secret-value", message)

    async def test_host_install_callback_requires_authorization_and_click(self):
        from app.handlers.plugin_handler import plugin_install_callback

        update, context, manager = self._request([], user_id=1)
        update.callback_query = Mock()
        update.callback_query.data = "host-plugin-install:confirm:echo@1.1.0"
        update.callback_query.answer = AsyncMock()
        update.callback_query.edit_message_text = AsyncMock()

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_install_callback(update, context)

        self.assertEqual(manager.calls, [("install", "echo@1.1.0")])
        self.assertIn(
            "1.0.0",
            update.callback_query.edit_message_text.await_args_list[-1].args[0],
        )
        markup = update.callback_query.edit_message_text.await_args_list[-1].kwargs[
            "reply_markup"
        ]
        self.assertEqual(
            markup.inline_keyboard[0][0].callback_data,
            "host-config-direct:echo",
        )

        update, context, manager = self._request([], user_id=2)
        update.callback_query = Mock()
        update.callback_query.data = "host-plugin-install:confirm:echo@1.1.0"
        update.callback_query.answer = AsyncMock()
        update.callback_query.edit_message_text = AsyncMock()
        with patch("app.handlers.plugin_handler.init.check_user", return_value=False):
            await plugin_install_callback(update, context)
        self.assertEqual(manager.calls, [])

    async def test_host_install_callback_sanitizes_manager_errors(self):
        from app.runtime.plugin_manager import PluginOperationError
        from app.handlers.plugin_handler import plugin_install_callback

        update, context, manager = self._request([], user_id=1)
        update.callback_query = Mock()
        update.callback_query.data = "host-plugin-install:confirm:echo@1.1.0"
        update.callback_query.answer = AsyncMock()
        update.callback_query.edit_message_text = AsyncMock()
        manager.install = AsyncMock(side_effect=PluginOperationError(
            "install_failed",
            "api_key=secret-value",
        ))

        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            await plugin_install_callback(update, context)

        message = update.callback_query.edit_message_text.await_args_list[-1].args[0]
        self.assertIn("安装失败", message)
        self.assertNotIn("install_failed", message)
        self.assertNotIn("secret-value", message)


if __name__ == "__main__":
    unittest.main()
