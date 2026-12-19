import unittest

from telepiplex_search.release_identity import (
    deduplicate_releases,
    stable_release_id,
)


class ReleaseIdentityTest(unittest.TestCase):
    def test_same_magnet_keeps_identity_across_rank_updates(self):
        first = {
            "title": "First title",
            "magnet_url": "magnet:?xt=urn:btih:" + "a" * 40,
            "indexer": "A",
        }
        later = {
            "title": "Renamed title",
            "magnet_url": "magnet:?xt=urn:btih:" + "a" * 40,
            "indexer": "B",
        }

        self.assertEqual(stable_release_id(first), stable_release_id(later))
        self.assertEqual(len(stable_release_id(first)), 16)

    def test_distinct_magnets_do_not_collapse(self):
        first = {"magnet_url": "magnet:?xt=urn:btih:" + "a" * 40}
        second = {"magnet_url": "magnet:?xt=urn:btih:" + "b" * 40}

        self.assertNotEqual(stable_release_id(first), stable_release_id(second))
        self.assertEqual(
            deduplicate_releases([first, first, second]),
            [first, second],
        )

    def test_same_infohash_uses_maximum_parsable_seeder_count(self):
        magnet = "magnet:?xt=urn:btih:" + "c" * 40
        merged = deduplicate_releases([
            {"magnet_url": magnet, "title": "Movie", "seeders": 0},
            {"magnet_url": magnet, "title": "Movie", "seeders": "2"},
            {"magnet_url": magnet, "title": "Movie", "seeders": 1},
        ])

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0]["seeders"], 2)
        self.assertEqual(merged[0]["_explicit_seeders"], [0, 2, 1])


if __name__ == "__main__":
    unittest.main()

def test_confirmed_evidence_is_order_independent_and_rejects_conflicts():
    from telepiplex_search.release_identity import confirmed_releases
    from telepiplex_search.release_gate import gate_releases
    contract = {"identity": {"english_title": "Test Work", "year": "2020", "aliases": ["Test Work"]},
                "retrieval": {"media_type": "movie", "scope": "movie"}}
    first = {"title": "Test.Work.1080p", "magnet_url": "magnet:?xt=urn:btih:" + "a"*40, "seeders": 40}
    second = {**first, "title": "Test.Work.2020.1080p", "seeders": 3}
    for order in ([first, second], [second, first]):
        candidates, conflicts = confirmed_releases(order, contract)
        valid, = gate_releases(candidates, contract).eligible
        assert valid["seeders"] == 40 and valid["title"] == second["title"] and not conflicts
    candidates, conflicts = confirmed_releases([second, dict(first, title="Test.Work.2021.1080p")], contract)
    assert not gate_releases(candidates, contract).eligible and stable_release_id(first) in conflicts

def test_same_hash_preserves_compatible_specs_across_waves_and_full_search(monkeypatch):
    from telepiplex_search import release_score
    from telepiplex_search.release_identity import IncrementalReleases, confirmed_releases
    from telepiplex_search.release_report import release_confirmation

    monkeypatch.setattr(release_score, "_get_scoring_config", lambda: {})
    contract = {"identity": {"english_title": "Test Work", "year": "2020", "aliases": ["Test Work"]},
                "retrieval": {"media_type": "movie", "scope": "movie"}}
    first = {"title": "Test.Work.2020.2160p.BluRay.x265", "magnet_url": "magnet:?xt=urn:btih:" + "a"*40}
    second = dict(first, title=first["title"] + ".10bit", sort_title="Test Work 2020 2160p TrueHD Atmos 7 1")
    other = dict(first, magnet_url="magnet:?xt=urn:btih:" + "b"*40, title=first["title"] + ".HDR10")
    for order in ([first, second, other], [second, other, first]):
        full, conflicts = confirmed_releases(order, contract)
        assert not conflicts
        window = IncrementalReleases(contract)
        for n in range(1, 4):
            _, ranked = window.update(order[:n], 10)
        for result in (full, ranked):
            assert len(result) == 2
            short = next(row for row in result if row["magnet_url"] == first["magnet_url"])
            assert short["title"] == first["title"]
            text = release_confirmation("plan", "id", short, "/电影")["text"]
            assert "4K · 10bit\n蓝光压制 · 7.1 声道 · 无损" in text
            assert "HDR10" not in text
            assert "7.1 声道" not in release_confirmation("plan", "id", other, "/电影")["text"]


def test_incremental_rank_visits_only_changed_releases(monkeypatch):
    from telepiplex_search import release_score
    from telepiplex_search.release_identity import IncrementalReleases, confirmed_releases
    from telepiplex_search.release_gate import gate_releases
    from unittest.mock import Mock
    contract = {"identity":{"english_title":"Test Work", "year":"2020", "aliases":["Test Work"]},
                "retrieval":{"media_type":"movie", "scope":"movie"}}
    scorer = Mock(wraps=release_score.score_release_details)
    monkeypatch.setattr(release_score, "score_release_details", scorer)
    monkeypatch.setattr(release_score, "_get_scoring_config", Mock(return_value={}))
    window = IncrementalReleases(contract)
    items = []
    for n in range(8):
        items.extend(dict(title="Test.Work.2020.1080p", magnet_url=f"magnet:?xt=urn:btih:{i:040x}", seeders=i)
                     for i in range(n*50, (n+1)*50))
        gate, results = window.update(items, 12)
    assert scorer.call_count == 400 and release_score._get_scoring_config.call_count == 1
    items.append(dict(items[0], seeders=2000))
    gate, results = window.update(items, 12)
    assert scorer.call_count == 401
    expected = gate_releases(confirmed_releases(items, contract)[0], contract)
    assert gate == expected and results == release_score.rank_releases(expected.eligible, 12)


def test_equivalent_btih_reuses_evidence_without_hiding_conflicts(monkeypatch):
    import base64
    from unittest.mock import Mock
    from telepiplex_search import release_gate, release_score
    from telepiplex_search.release_identity import IncrementalReleases
    from telepiplex_plugin_sdk.magnet import magnet_info_hash
    raw = bytes(range(20))
    url = "magnet:?xt=urn:btih:"
    a = {"title":"Test.Work.2020.1080p", "magnet_url":url+raw.hex()+"&dn=original"}
    b = dict(a, magnet_url=url+base64.b32encode(raw).decode()+"&tr=other")
    assert stable_release_id(a) == stable_release_id(b)
    assert magnet_info_hash(b["magnet_url"]) == raw.hex()
    assert not magnet_info_hash(url+raw.hex()+"&xt=urn:btih:"+"1"*40)
    contract = {"identity":{"english_title":"Test Work", "year":"2020", "aliases":["Test Work"]},
                "retrieval":{"media_type":"movie", "scope":"movie"}}
    monkeypatch.setattr(release_score, "_get_scoring_config", Mock(return_value={}))
    gate = Mock(wraps=release_gate.gate_releases)
    monkeypatch.setattr(release_gate, "gate_releases", gate)
    window = IncrementalReleases(contract)
    rows = []
    for n in range(40):
        rows.append(dict(a if n%2 else b, seeders=n))
        result, _ = window.update(rows, 10)
    assert gate.call_count == 40 and len(result.eligible) == 1
    assert result.eligible[0]["magnet_url"] in {a["magnet_url"], b["magnet_url"]}
    result, _ = window.update(rows+[dict(b, title="Test.Work.2021.1080p")], 10)
    assert result.rejection_counts == {"year_mismatch":1}
