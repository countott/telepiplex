import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "app"))


def custom_schema(command="config"):
    return {
        "type": "object",
        "x-telepiplex-config-command": command,
        "properties": {"access_token": {"type": "string", "writeOnly": True}},
    }


class FakeManager:
    def __init__(self):
        self.views = {
            "download": {
                "plugin_id": "download",
                "version": "1.0.1",
                "schema": custom_schema(),
                "config": {"access_token": "secret-value"},
            }
        }
        self.statuses = [
            {"plugin_id": "download", "version": "1.0.1", "state": "active"},
        ]

    def doctor(self):
        return list(self.statuses)

    def config(self, plugin_id):
        return self.views[plugin_id]

    def config_state(self, plugin_id):
        view = self.config(plugin_id)
        command = str(
            (view.get("schema") or {}).get("x-telepiplex-config-command") or ""
        )
        return {
            "plugin_id": plugin_id,
            "version": view.get("version") or "",
            "state": "configurable" if command else "not_configurable",
            "configurable": bool(command),
            "command": command,
            "error_code": "" if command else "not_configurable",
        }


class ConfigHandlerTest(unittest.IsolatedAsyncioTestCase):
    def request(self, *, callback_data="", text=""):
        manager = FakeManager()
        update = Mock()
        update.update_id = 99
        update.effective_user.id = 1
        update.effective_chat.id = 10
        update.effective_message = Mock()
        update.effective_message.text = text
        update.effective_message.reply_text = AsyncMock()
        update.callback_query = Mock()
        update.callback_query.data = callback_data
        update.callback_query.answer = AsyncMock()
        update.callback_query.edit_message_text = AsyncMock()
        context = Mock()
        context.user_data = {}
        context.application.bot_data = {
            "telepiplex_plugin_manager": manager,
            "telepiplex_plugin_router": Mock(),
        }
        return update, context, manager

    @staticmethod
    def custom_route(command="config"):
        client = AsyncMock()
        client.request.return_value = {
            "actions": [{
                "kind": "send_message",
                "text": "请选择授权方式",
                "data": {"keyboard": [[{
                    "text": "Access / Refresh Token",
                    "callback_data": "download:auth:direct",
                }]]},
            }],
            "session": {"state": "open"},
        }
        return SimpleNamespace(
            plugin_id="download",
            client=client,
            manifest=SimpleNamespace(
                commands=(SimpleNamespace(name=command),),
                callbacks=("download",),
            ),
        )

    async def test_caption_configuration_is_discoverable_from_config_menu(self):
        import json
        from app.handlers.config_handler import config_command

        update, context, manager = self.request(text="/config")
        manager.views = {"caption": {
            "plugin_id": "caption", "version": "1.3.5",
            "schema": json.loads((ROOT / "features/caption/config.schema.json").read_text()),
            "config": {},
        }}
        manager.statuses = [{"plugin_id": "caption", "version": "1.3.5", "state": "active"}]
        with patch("app.handlers.config_handler.init.check_user", return_value=True):
            await config_command(update, context)

        markup = update.effective_message.reply_text.await_args.kwargs.get("reply_markup")
        labels = [button.text for row in markup.inline_keyboard for button in row] if markup else []
        self.assertIn("外挂字幕设置", labels)

    async def test_custom_config_feature_is_listed_and_handed_to_current_route(self):
        from app.handlers.config_handler import config_command, select_config_plugin

        update, context, _manager = self.request(text="/config")
        route = self.custom_route()
        context.application.bot_data[
            "telepiplex_plugin_router"
        ].plugin_route.return_value = route

        with patch("app.handlers.config_handler.init.check_user", return_value=True):
            await config_command(update, context)

        menu = update.effective_message.reply_text.await_args.args[0]
        self.assertEqual(menu, "设置")
        self.assertEqual(context.user_data["host_config_plugins"], ["download"])
        self.assertNotIn("secret-value", menu)

        update.callback_query.data = "host-config-plugin:0"
        with patch("app.handlers.config_handler.init.check_user", return_value=True):
            state = await select_config_plugin(update, context)

        self.assertEqual(state, -1)
        request = route.client.request.await_args.args
        self.assertEqual(request[0], "command.dispatch")
        self.assertEqual(request[1]["command"], "config")
        self.assertEqual(
            context.application.bot_data[
                "telepiplex_plugin_sessions"
            ][(10, 1)]["plugin_id"],
            "download",
        )

    async def test_central_menu_and_direct_plugin_buttons_do_not_start_feature_sessions(self):
        from app.handlers.config_handler import config_command, direct_config_callback
        from app.handlers.shared_config_handler import host_draft, shared_config_callback
        from app.runtime.config_settings import HOST_MODULES, NAVIGATION, LABELS
        from tests.test_config_semantics_migration import contracts

        update, context, manager = self.request(text="/config")
        manager.central_config_enabled = True
        manager.views = {name: {"schema": schema} for name, (_, schema) in contracts().items()
                         if name in HOST_MODULES}
        manager.statuses = [{"plugin_id": name} for name in manager.views]
        manager.store = Mock()
        manager.store.active.return_value = None
        manager.store.central_config.read.return_value = {
            "config_version": 3, "features": {"download": {"access_token": "private", "refresh_token": "private"}}}
        router = context.application.bot_data["telepiplex_plugin_router"]
        with patch("app.handlers.config_handler.init.check_user", return_value=True):
            await config_command(update, context)
            menu = update.effective_message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
            for plugin in HOST_MODULES:
                data = f"host-config-direct:{plugin}"
                self.assertIn(data, [b.callback_data for row in menu for b in row])
                update.callback_query.data = data
                await direct_config_callback(update, context)
                self.assertEqual(host_draft(update, context)["module"], plugin)
                panel = update.callback_query.edit_message_text.await_args
                self.assertNotIn("private", str(panel))
                buttons = [b for row in panel.kwargs["reply_markup"].inline_keyboard for b in row]
                self.assertTrue(all(len(b.callback_data.encode()) <= 64 for b in buttons))
                self.assertTrue({LABELS[t] for t in NAVIGATION[plugin]} <= {b.text for b in buttons})
                update.callback_query.data = next(b.callback_data for b in buttons if b.text == "返回")
                await shared_config_callback(update, context)
                self.assertIsNone(host_draft(update, context))
        router.plugin_route.assert_not_called()

    async def test_old_module_cards_cannot_reopen_retired_feature_menus(self):
        from app.handlers.plugin_handler import dynamic_callback_gateway
        update, context, manager = self.request()
        manager.central_config_enabled = True
        with patch("app.handlers.plugin_handler.init.check_user", return_value=True):
            for plugin in ("search", "rename", "caption", "download"):
                update.callback_query.data = plugin + ":config:save"
                await dynamic_callback_gateway(update, context)
        self.assertEqual(update.callback_query.answer.await_count, 4)
        context.application.bot_data["telepiplex_plugin_router"].callback_route.assert_not_called()

    async def test_only_explicit_download_authorization_dispatches_and_cannot_replay(self):
        from app.handlers.config_handler import direct_config_callback
        from app.handlers.shared_config_handler import shared_config_callback, host_draft
        update, context, manager = self.request(callback_data="host-config-direct:download")
        manager.central_config_enabled = True
        route = self.custom_route("auth")
        context.application.bot_data["telepiplex_plugin_router"].plugin_route.return_value = route
        with patch("app.handlers.config_handler.init.check_user", return_value=True), patch(
            "app.handlers.config_handler.deliver_feature_result", new_callable=AsyncMock
        ):
            await direct_config_callback(update, context)
            route.client.request.assert_not_awaited()
            buttons = update.callback_query.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
            update.callback_query.data = buttons[0][0].callback_data
            await shared_config_callback(update, context)
            self.assertIsNone(host_draft(update, context))
            await shared_config_callback(update, context)
            route.client.request.assert_awaited_once()
            self.assertEqual(route.client.request.await_args.args[1]["command"], "auth")

    async def test_config_chooser_uses_exit_label_and_copy(self):
        from app.handlers.config_handler import (
            config_command,
            quit_config_conversation,
        )

        update, context, _manager = self.request(text="/config")
        context.application.bot_data[
            "telepiplex_plugin_router"
        ].plugin_route.return_value = self.custom_route()

        with patch(
            "app.handlers.config_handler.init.check_user",
            return_value=True,
        ):
            await config_command(update, context)

        button = update.effective_message.reply_text.await_args.kwargs[
            "reply_markup"
        ].inline_keyboard[-1][0]
        self.assertEqual(button.text, "退出")
        self.assertEqual(button.callback_data, "host-config-cancel")

        await quit_config_conversation(update, context)

        self.assertEqual(
            update.callback_query.edit_message_text.await_args.args[0],
            "已退出配置。",
        )

    async def test_invalid_config_feature_remains_visible_with_stable_error_code(self):
        from app.runtime.plugin_manager import PluginOperationError
        from app.handlers.config_handler import config_command

        update, context, manager = self.request(text="/config")
        manager.statuses.insert(0, {
            "plugin_id": "search",
            "version": "1.0.1",
            "state": "active",
        })
        original_config_state = manager.config_state

        def config_state(plugin_id):
            if plugin_id == "search":
                return {
                    "plugin_id": plugin_id,
                    "version": "1.0.1",
                    "state": "invalid_config",
                    "configurable": False,
                    "command": "search_config",
                    "error_code": "invalid_config",
                }
            return original_config_state(plugin_id)

        manager.config_state = config_state
        route = self.custom_route()
        context.application.bot_data[
            "telepiplex_plugin_router"
        ].plugin_route.side_effect = (
            lambda plugin_id: route if plugin_id == "download" else None
        )

        with patch("app.handlers.config_handler.init.check_user", return_value=True):
            await config_command(update, context)

        menu = update.effective_message.reply_text.await_args.args[0]
        self.assertIn("search", menu)
        self.assertIn("配置有误，请检查设置", menu)
        self.assertNotIn("secret-value", menu)
        self.assertEqual(context.user_data["host_config_plugins"], ["download"])

    async def test_nested_scalars_without_custom_command_are_not_given_a_button(self):
        from app.handlers.config_handler import config_command

        update, context, manager = self.request(text="/config")
        manager.views["search"] = {
            "plugin_id": "search",
            "version": "1.0.1",
            "schema": {
                "type": "object",
                "properties": {
                    "ai": {
                        "type": "object",
                        "properties": {"timeout": {"type": "number"}},
                    }
                },
            },
            "config": {"ai": {"timeout": 60}},
        }
        manager.statuses.append({
            "plugin_id": "search", "version": "1.0.1", "state": "active",
        })
        context.application.bot_data[
            "telepiplex_plugin_router"
        ].plugin_route.return_value = self.custom_route()

        with patch("app.handlers.config_handler.init.check_user", return_value=True):
            await config_command(update, context)

        menu = update.effective_message.reply_text.await_args.args[0]
        self.assertIn("search", menu)
        self.assertIn("未提供独立配置向导", menu)
        self.assertEqual(context.user_data["host_config_plugins"], ["download"])

    async def test_invalid_custom_declaration_is_reported_not_dispatched(self):
        from app.handlers.config_handler import config_command

        update, context, _manager = self.request(text="/config")
        route = self.custom_route(command="auth")
        context.application.bot_data[
            "telepiplex_plugin_router"
        ].plugin_route.return_value = route
        original_config_state = _manager.config_state

        def invalid_state(plugin_id):
            state = original_config_state(plugin_id)
            state.update({
                "state": "invalid_declaration",
                "configurable": False,
                "error_code": "invalid_config_command",
            })
            return state

        _manager.config_state = invalid_state

        with patch("app.handlers.config_handler.init.check_user", return_value=True):
            state = await config_command(update, context)

        self.assertEqual(state, -1)
        message = update.effective_message.reply_text.await_args.args[0]
        self.assertIn("download", message)
        self.assertIn("配置入口声明无效", message)
        route.client.request.assert_not_awaited()

    async def test_direct_config_callback_reloads_current_schema_and_route(self):
        from app.handlers.config_handler import direct_config_callback

        update, context, _manager = self.request(
            callback_data="host-config-direct:download"
        )
        route = self.custom_route()
        context.application.bot_data[
            "telepiplex_plugin_router"
        ].plugin_route.return_value = route

        with patch("app.handlers.config_handler.init.check_user", return_value=True):
            state = await direct_config_callback(update, context)

        self.assertEqual(state, -1)
        self.assertEqual(route.client.request.await_args.args[1]["command"], "config")

    async def test_custom_config_dispatch_error_is_sanitized(self):
        from app.handlers.config_handler import config_command, select_config_plugin

        update, context, _manager = self.request(text="/config")
        route = self.custom_route()
        route.client.request.side_effect = RuntimeError("token=secret-value")
        context.application.bot_data[
            "telepiplex_plugin_router"
        ].plugin_route.return_value = route

        with patch("app.handlers.config_handler.init.check_user", return_value=True):
            await config_command(update, context)
        update.callback_query.data = "host-config-plugin:0"
        with patch("app.handlers.config_handler.init.check_user", return_value=True):
            state = await select_config_plugin(update, context)

        self.assertEqual(state, -1)
        message = update.callback_query.edit_message_text.await_args.args[0]
        self.assertEqual(message, "暂时无法打开设置。请在 /plugin 检查模块状态后重试。")
        self.assertNotIn("secret-value", message)

    async def test_unauthorized_command_does_not_read_manager(self):
        from app.handlers.config_handler import config_command

        update, context, manager = self.request(text="/config")
        manager.doctor = Mock(side_effect=AssertionError("must not be called"))
        with patch("app.handlers.config_handler.init.check_user", return_value=False):
            state = await config_command(update, context)

        self.assertEqual(state, -1)
        self.assertIn("无权", update.effective_message.reply_text.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
