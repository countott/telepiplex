from unittest.mock import Mock

from telepiplex_search.adapters import tmdb, wikidata
from telepiplex_search.candidate_hydration import hydrate_frozen_candidate_anchor
from telepiplex_search.edition_evidence import merge_edition_options
from telepiplex_search.media_metadata_v2 import project_confirmed_media_metadata_v2
from telepiplex_search.search_plan import confirm_media_metadata
from telepiplex_search.work_discovery import build_root_work_search_plan


def _release_dates(*notes):
    return {"results": [{
        "iso_3166_1": "US",
        "release_dates": [
            {"type": 3, "certification": "Unrated", "note": note} for note in notes
        ],
    }]}


def test_tmdb_preserves_explicit_combinations_but_not_independent_labels(monkeypatch):
    get = Mock(return_value={
        "id": 123, "title": "The Final Cut", "runtime": 115,
        "release_dates": _release_dates(
            "Director's Cut (IMAX Enhanced 1.90:1, 151 min)",
            "Director's Cut (IMAX Enhanced 1.90:1, 151 min)",
            "Theatrical Cut, Extended Edition", "Ultimate Edition (183 min)",
        ),
        "alternative_titles": {"titles": [
            {"iso_3166_1": "CN", "type": "未删减版", "title": "另一片名"},
            {"iso_3166_1": "US", "type": "working title", "title": "IMAX"},
        ]},
    })
    monkeypatch.setattr(tmdb, "_tmdb_get", get)
    fact = tmdb.get_tmdb_entity("movie", "123")
    get.assert_called_once()
    assert "release_dates" in get.call_args.kwargs["params"]["append_to_response"]
    assert "IMAX" in fact["aliases"]
    assert fact["certifications"] == ["US:Unrated"]
    assert fact["edition_options"] == [
        {"provider": "tmdb", "scope": "movie", "region": "CN", "tags": ["uncut"]},
        {"provider": "tmdb", "scope": "movie", "region": "US",
         "tags": ["directors_cut", "imax"], "minutes": 151, "aspect_ratio": "1.90:1"},
        {"provider": "tmdb", "scope": "movie", "region": "US", "tags": ["theatrical"]},
        {"provider": "tmdb", "scope": "movie", "region": "US", "tags": ["extended"]},
        {"provider": "tmdb", "scope": "movie", "region": "US",
         "tags": ["ultimate"], "minutes": 183},
    ]


def test_tmdb_does_not_infer_cuts_from_venues_packaging_ratings_or_aliases():
    fact = tmdb._normalize_entity({
        "id": 123, "title": "The Final Cut",
        "overview": "The director’s cut was filmed with IMAX cameras.",
        "alternative_titles": {"titles": [{"title": "Director’s Cut", "type": ""}]},
        "release_dates": _release_dates(
            "IMAX", "IMAX screening", "IMAX Enhanced DTS:X", "IMAX Enhanced Audio",
            "Shot on IMAX 1.90:1", "IMAX 摄影机", "IMAX 音轨", "Theatrical",
            "Special Edition", "Ultimate Edition", "Special Edition steelbook 152 min",
            "收藏版", "4K修复版", "4K remastered", "Unrated", "Extended theatrical run",
            "Extended trailer", "not a Director's Cut", None,
        ),
    }, "movie")
    assert not fact["edition_options"]


def test_tmdb_does_not_present_runtime_differences_as_total_minutes():
    fact = tmdb._normalize_entity({
        "id": 123, "runtime": 104,
        "release_dates": _release_dates(
            "Extended Cut (10 minutes longer)",
            "Director's cut includes 15 minutes of extra footage",
            "加长版（新增12分钟）",
        ),
    }, "movie")
    assert [row["tags"] for row in fact["edition_options"]] == [["extended"], ["directors_cut"]]
    assert all("minutes" not in row for row in fact["edition_options"])


def test_framing_does_not_turn_packaging_into_a_verified_cut():
    fact = tmdb._normalize_entity({
        "id": 123, "title": "Film",
        "release_dates": _release_dates("Special Edition IMAX Enhanced", "Ultimate Edition Open Matte"),
    }, "movie")
    assert [row["tags"] for row in fact["edition_options"]] == [["imax"], ["open_matte"]]


def test_tmdb_series_uses_only_explicit_alternative_title_type():
    fact = tmdb._normalize_entity({
        "id": 456, "name": "Some series",
        "content_ratings": {"results": [{"rating": "Unrated"}]},
        "alternative_titles": {"results": [
            {"title": "Some series IMAX Enhanced", "type": "alias"},
            {"title": "Some series", "type": "Director's Cut", "iso_3166_1": "KR"},
        ]},
    }, "series")
    assert fact["edition_options"] == [{
        "tags": ["directors_cut"], "scope": "series", "provider": "tmdb", "region": "KR",
    }]


def test_tmdb_season_and_episode_labels_never_become_series_choices():
    labels = [
        "S02E03 Extended Cut", "Season 2 Director's Cut", "第3季第4集 未删减版",
        "Season 1-3 Director's Cut", "Episode 4 Extended Cut", "S00E03 Extended Cut",
        "第七季 导演剪辑版", "Seasons 3 and 4 Unrated Version",
    ]
    fact = tmdb._normalize_entity({
        "id": 456, "name": "Some series",
        "alternative_titles": {"results": [
            {"title": "Some series", "type": label} for label in labels
        ]},
    }, "series")
    assert fact["edition_options"] == [
        {"tags": ["extended"], "scope": "episode", "season": 2, "episode": 3, "provider": "tmdb"},
        {"tags": ["directors_cut"], "scope": "season", "season": 2, "provider": "tmdb"},
        {"tags": ["uncut"], "scope": "episode", "season": 3, "episode": 4, "provider": "tmdb"},
    ]


def _statement(value, *, part=None, rank="normal"):
    claim = {"rank": rank, "mainsnak": {"datavalue": {"value": value}}}
    if part:
        claim["qualifiers"] = {"P518": [{"datavalue": {"value": {"id": part}}}]}
    return claim


def _duration(minutes, part=None):
    return _statement({
        "amount": f"+{minutes}", "unit": "http://www.wikidata.org/entity/Q7727",
    }, part=part)


def test_wikidata_duration_qualifiers_only_and_no_cross_statement_combinations():
    entity = wikidata._normalize({
        "id": "Q127367",
        "aliases": {"en": [{"value": "The Final Cut"}]},
        "claims": {
            "P31": [_statement({"id": "Q11424"})],
            "P2047": [
                _duration(178, "Q26225765"), _duration(208, "Q914242"),
                _duration(168, "Q240862"), _duration(181),
            ],
            "P2061": [
                _statement({"id": "Q22987783"}, part="Q188575"),
                _statement({"id": "Q30302737"}),
                _statement({"id": "Q30302737"}, part="Q188575", rank="deprecated"),
                _statement({"id": "Q24668302"}, part="Q188575"),
            ],
        },
    })
    rows = entity["edition_options"]
    assert [(row["tags"], row.get("minutes"), row.get("aspect_ratio")) for row in rows] == [
        (["theatrical"], 178, None), (["extended"], 208, None),
        (["directors_cut"], 168, None), (["imax"], None, "1.43:1"),
    ]
    copy = merge_edition_options(rows, rows)
    assert copy == rows
    copy[0]["tags"].append("imax")
    assert rows[0]["tags"] == ["theatrical"]


def test_wikidata_imax_reaches_selected_wikipedia_work_without_another_request(monkeypatch):
    qid = "Q29226331"
    title = "银河护卫队3"
    page = {
        "wikibase_item": qid, "title": title, "chinese_title": title, "language": "zh",
        "url": f"https://zh.wikipedia.org/wiki/{title}", "search_rank": 1,
    }
    entity = {
        "id": qid,
        "labels": {"zh": {"value": title}, "en": {"value": "Guardians of the Galaxy Vol. 3"}},
        "claims": {
            "P31": [_statement({"id": "Q11424"})],
            "P577": [_statement({"time": "+2023-05-05T00:00:00Z"})],
            "P2047": [_duration(150)],
            "P2061": [
                _statement({"id": "Q30302737"}, part="Q188575"),
                _statement({"id": "Q24668302"}),
            ],
        },
    }
    get = Mock()
    get.return_value.json.return_value = {"entities": {qid: entity}}
    monkeypatch.setattr(wikidata, "_ENTITY_CACHE", {})
    monkeypatch.setattr(wikidata.requests, "get", get)
    monkeypatch.setattr("telepiplex_search.direct_link.lookup_wikipedia_page", lambda *_: page)
    plan = build_root_work_search_plan(
        title, "case", lambda _: {"source": "wikipedia", "status": "ok", "facts": [page]},
        wikidata.enrich_wikidata_entities,
    )
    expected = [{"provider": "wikidata", "scope": "movie", "tags": ["imax"], "aspect_ratio": "1.90:1"}]
    assert plan["media_metadata"]["evidence"]["edition_options"] == expected
    candidate = hydrate_frozen_candidate_anchor(
        plan["candidates"][0], raw_query=title, metadata_id="case", require_anchor=True,
    )
    get.assert_called_once()
    private = confirm_media_metadata(candidate)
    assert private["evidence"]["edition_options"] == expected
    public = project_confirmed_media_metadata_v2(
        {**candidate, "media_metadata": private}, requested_scope={"kind": "movie"},
    )
    assert "edition_options" not in str(public)
