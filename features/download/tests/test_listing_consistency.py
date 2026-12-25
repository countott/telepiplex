"""An inconsistent listing is not treated as a transient success."""

import pytest

from telepiplex_download.client import Open115Client, Open115Error


@pytest.mark.parametrize("code", [770004, "770004"])
def test_explicit_provider_block_is_not_hidden_as_incomplete_listing(code):
    client = Open115Client({})
    client._request = lambda *args, **kwargs: {"state": False, "code": code, "data": []}
    with pytest.raises(Open115Error) as failure:
        client.get_file_list({"cid": "folder"})
    assert failure.value.code == "770004"


def test_provider_block_stops_queued_batch_reads_without_caching_absence():
    client = Open115Client({"storage_read_workers": 1})
    calls = []

    def request(method, path, **kwargs):
        calls.append(kwargs["data"]["path"])
        return {"state": False, "code": 770004, "data": []}

    client._request = request
    with pytest.raises(Open115Error) as failure:
        client.get_file_info_batch([f"/file-{i}" for i in range(32)])
    assert failure.value.code == "770004"
    assert calls == ["/file-0"]
    client._request = lambda *args, **kwargs: {"state": True, "data": {"file_id": "real"}}
    assert client.get_file_info_batch(["/file-1"])["/file-1"]["file_id"] == "real"


@pytest.mark.parametrize(("operation", "args"), [
    ("create_directory", ("root", "season")),
    ("rename", ("/source.mkv", "dest.mkv")),
    ("delete_single_file", ("/source.mkv",)),
])
def test_storage_mutations_pass_through_explicit_provider_block(operation, args):
    client = Open115Client({})

    def request(method, path, **kwargs):
        if path == "/open/folder/get_info":
            return {"state": True, "data": {"file_id": "1"}}
        return {"state": False, "code": 770004}

    client._request = request
    with pytest.raises(Open115Error) as failure:
        getattr(client, operation)(*args)
    assert failure.value.code == "770004"


def test_inconsistent_count_stops_without_reading_away_the_evidence(monkeypatch):
    monkeypatch.setattr("telepiplex_download.client.time.sleep", lambda _: None)
    observations = []
    client = Open115Client({}, on_observation=lambda event, facts: observations.append((event, facts)))
    responses = iter([
        {"state": True, "code": 0, "count": 1, "offset": 0, "data": []},
        {"state": True, "code": 0, "count": 0, "offset": 0, "data": []},
    ])
    calls = []
    def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return next(responses)
    client._request = request
    params = {"cid": "folder", "offset": 0, "limit": 1, "show_dir": 1}
    with pytest.raises(Open115Error):
        client.get_file_list(params)
    assert len(calls) == 1
    assert all(method == "GET" for method, _, _ in calls)
    query = calls[0][2]["params"]
    assert (query["cur"], query["custom_order"], query["o"], query["asc"]) == (1, 1, "file_name", 1)
    assert "cur" not in params
    assert observations[0][1]["declared_count"] == 1
    assert observations[0][1]["retryable"] is False


@pytest.mark.parametrize("response", [
    {"state": True, "code": 0, "data": [], "count": 1, "offset": 0},
    {"state": True, "code": 0, "data": [{"fid": "x"}], "count": 0, "offset": 0},
    {"state": True, "code": 0, "data": [], "has_more": True},
])
def test_inconsistency_fails_closed_after_one_read(monkeypatch, response):
    monkeypatch.setattr("telepiplex_download.client.time.sleep", lambda _: None)
    client = Open115Client({})
    calls = []
    def request(method, path, **kwargs):
        calls.append(method)
        return response
    client._request = request
    with pytest.raises(Open115Error) as failure:
        client.get_file_list({"cid": "folder", "offset": 0})
    assert failure.value.code == "file_tree_incomplete"
    assert calls == ["GET"]
