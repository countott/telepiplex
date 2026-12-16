import asyncio

import pytest

from telepiplex_search.service import SearchFeature


@pytest.mark.parametrize("action", ["tmdb", "shared_tmdb", "field:tmdb:api_key", "boolean:on", "confirm"])
def test_old_tmdb_controls_cannot_consume_or_echo_a_credential(action):
    feature = SearchFeature(config={}, host=None)
    owner = {"chat_id": 10, "user_id": 1}
    result = asyncio.run(feature.callback({**owner, "payload": "config:" + action}))
    assert result["session"] == {"state": "close"}
    assert "config_patch" not in result
    response = asyncio.run(feature.message({**owner, "text": "private-key"}))
    assert "private-key" not in repr(response)
    assert "config_patch" not in response
    assert not feature.operations
