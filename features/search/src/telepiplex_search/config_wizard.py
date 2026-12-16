"""Compatibility response for pre-Host configuration cards and dispatches."""


def retired_config_reply():
    return {
        "actions": [{"kind": "send_message", "text": "Search 配置已移至 Host，请从 /config 打开。"}],
        "session": {"state": "close"},
    }
