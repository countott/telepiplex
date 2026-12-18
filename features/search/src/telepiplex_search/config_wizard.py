"""Compatibility response for pre-Host configuration cards and dispatches."""


def retired_config_reply():
    return {
        "actions": [{"kind": "send_message", "text": "请打开 /config，选择“媒体搜索设置”。"}],
        "session": {"state": "close"},
    }
