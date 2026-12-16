from unittest.mock import Mock

from telepiplex_plugin_sdk.operation_cache import OperationCache


def test_cache_bounds_history_without_evicting_live_tasks_or_pending_handoffs():
    evicted = []
    cache = OperationCache(limit=2, on_evict=lambda key, _: evicted.append(key))
    task = Mock()
    task.done.return_value = False
    cache["busy"] = {"state": "completed", "task": task}
    cache["pending"] = {"state": "handed_off"}
    cache["input"] = {"state": "awaiting_input"}
    for i in range(10):
        cache[i] = {"state": "completed"}
    assert set(cache) == {"busy", "pending", "input", 8, 9}
    assert evicted == list(range(8))
    task.done.return_value = True
    cache["pending"]["handoff_completed"] = True
    cache["new"] = {"state": "running"}
    assert set(cache) == {"input", "new", 8, 9}


def test_single_episode_markers_are_shared_by_preflight_and_caption():
    from telepiplex_plugin_sdk.episode_markers import episode_coordinates

    for name in ("Show.S01E02.mkv", "Show.S01.E02.mkv", "Show.1x02.mkv"):
        assert episode_coordinates(name) == (1, 2)
    for name in ("Show.S01E02-E03.mkv", "Show.1x02.1x03.mkv", "unknown.mkv"):
        assert episode_coordinates(name) == (None, None)
