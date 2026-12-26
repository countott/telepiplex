"""Exercise replacement failures with live in-memory 115 identities and paths."""
from pathlib import Path
from copy import deepcopy

import pytest

from tests.business_flow_storage import Memory115


@pytest.fixture
def transfer(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "features" / "download" / "src"))
    from telepiplex_download.video_replacement import replace_reviewed_video

    client = Memory115()
    old = "/Movies/影片 (2020) ⋯ Movie/Movie.mkv"
    source = "/Movies/Release/Movie.2020.mkv"

    def put(path, value):
        client.create_dir_recursive(str(Path(path).parent))
        client._put(path, directory=False)
        client.nodes[path]["sha1"] = value * 40
        return {"path": path, **{k: client.nodes[path][k] for k in ("file_id", "size", "sha1")}}

    previous = put(old, "c")
    new = put(source, "b")
    return client, new, previous, lambda: replace_reviewed_video(client, new, previous, old)


@pytest.mark.parametrize("role", ["new", "old"])
@pytest.mark.parametrize("change", [{"file_id": "unrelated"}, {"size": 12}, {"sha1": "f" * 40}])
def test_rechecks_both_files_before_any_write(transfer, role, change):
    client, new, previous, replace = transfer
    client.nodes[(new if role == "new" else previous)["path"]].update(change)
    assert replace()["state"] == "changed"
    assert client.writes == []


@pytest.mark.parametrize("step", ["move", "stage_lost_response", "old_rename", "install", "delete"])
def test_uncertain_write_never_discards_the_old_bytes(transfer, step, monkeypatch):
    client, new, previous, replace = transfer
    before = deepcopy(client.nodes)
    rename = client.rename
    move = client.move_files_by_id

    def checked_rename(source, name, **kwargs):
        if (step == "old_rename" and source == previous["path"]
                or step == "install" and kwargs["expected_file_id"] == new["file_id"] and name == "Movie.mkv"):
            return False
        return rename(source, name, **kwargs)

    def checked_move(ids, folder):
        if step == "move":
            return {"state": "provider_rejected"}
        result = move(ids, folder)
        if step == "stage_lost_response" and folder == client.nodes[str(Path(previous["path"]).parent)]["file_id"]:
            raise TimeoutError()
        return result

    monkeypatch.setattr(client, "rename", checked_rename)
    monkeypatch.setattr(client, "move_files_by_id", checked_move)
    if step == "delete":
        monkeypatch.setattr(client, "delete_single_file", lambda *a, **kw: False)
    result = replace()
    assert result["state"] == "unconfirmed"
    if step == "delete":
        assert client.nodes[result["check_path"]]["file_id"] == previous["file_id"]
        assert client.nodes[previous["path"]]["file_id"] == new["file_id"]
    else:
        assert client.nodes == before
    assert not any(write[0] == "delete" for write in client.writes)


def test_concurrent_change_during_staging_never_deletes_the_new_occupant(transfer, monkeypatch):
    client, new, previous, replace = transfer
    move = client.move_files_by_id

    def changed(ids, folder):
        result = move(ids, folder)
        client.nodes[previous["path"]]["file_id"] = "someone-else"
        return result

    monkeypatch.setattr(client, "move_files_by_id", changed)
    assert replace()["state"] == "unconfirmed"
    assert client.nodes[previous["path"]]["file_id"] == "someone-else"
    assert client.nodes[new["path"]]["file_id"] == new["file_id"]
    assert not any(write[0] == "delete" for write in client.writes)


def test_delete_is_last_and_bound_to_the_verified_old_file(transfer, monkeypatch):
    client, new, previous, replace = transfer
    delete = client.delete_single_file

    def checked_delete(path, **kwargs):
        assert client.nodes[previous["path"]]["file_id"] == new["file_id"]
        assert client.nodes[path]["file_id"] == previous["file_id"]
        assert kwargs == {"expected_file_id": previous["file_id"], "expected_size": previous["size"],
                          "expected_sha1": previous["sha1"]}
        return delete(path, **kwargs)

    monkeypatch.setattr(client, "delete_single_file", checked_delete)
    assert replace()["state"] == "replaced"
    assert replace()["state"] == "changed"
    assert len([write for write in client.writes if write[0] == "delete"]) == 1
