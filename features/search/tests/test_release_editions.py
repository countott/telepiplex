"""Edition evidence must belong to the selected movie and the same release."""

import pytest

from telepiplex_search.release_editions import edition_tags, matches_edition, release_tags
from telepiplex_search.release_gate import gate_releases


@pytest.mark.parametrize("label,expected", [
    ("Director’s_Cut", {"directors_cut"}),
    ("Directors.Cut", {"directors_cut"}),
    ("導演剪輯版", {"directors_cut"}),
    ("导演剪辑版2160p", {"directors_cut"}),
    ("Director's Extended Cut", {"directors_cut", "extended"}),
    ("加长剪辑版", {"extended"}),
    ("Final-Cut", {"final_cut"}),
    ("UNCUT.Unrated", {"uncut", "unrated"}),
    ("未删减.未分级版", {"uncut", "unrated"}),
    ("Theatrical Version", {"theatrical"}),
    ("院线版", {"theatrical"}),
    ("IMAX.Enhanced", {"imax"}),
    ("IMAX版", {"imax"}),
    ("Open.Matte", {"open_matte"}),
    ("宽银幕版", {"widescreen"}),
    ("Restored Deleted Scenes", {"restored"}),
    ("还原删减镜头", {"restored"}),
    ("Ultimate.Edition.IMAX", {"ultimate", "imax"}),
    ("特别版", {"special"}),
    ("Special.Edition", {"special"}),
])
def test_explicit_edition_labels(label, expected):
    assert edition_tags(label) == frozenset(expected)


@pytest.mark.parametrize("label", [
    "4K.Restoration.Remastered.Restored", "4K修复版", "Collector's Edition",
    "Complete.S01", "Special", "Uncutlery", "Climax", "1.90:1", "剧场版",
    "IMAX.Enhanced.Audio", "IMAX DTS:X", "IMAX.Soundtrack", "IMAX Camera",
    "DTS:X IMAX Enhanced", "IMAX Enhanced by DTS", "IMAX 5.1",
    "Shot with IMAX cameras", "Filmed.for.IMAX", "使用IMAX摄影机拍摄",
    "IMAX音轨", "非IMAX", "Theatrical.Trailer", "Extended Trailer", "Extended theatrical run",
])
def test_production_details_and_packaging_do_not_create_versions(label):
    assert not edition_tags(label)


def test_verified_title_is_not_a_cut_and_a_real_marker_can_precede_the_year():
    contract = {
        "identity": {"english_title": "The Final Cut", "year": "2004"},
        "retrieval": {"media_type": "movie", "scope": "movie"},
    }
    item, = gate_releases([{
        "title": "The.Final.Cut.Director's.Cut.2004.1080p",
        "download_url": "https://example.org/release",
    }], contract).eligible
    assert matches_edition(item, {"tags": ["directors_cut"]})
    assert release_tags(item) == {"directors_cut"}
    assert not matches_edition(item, {"tags": ["final_cut"]})
    assert not matches_edition({"title": "Uncut.Gems.2019.1080p"}, {"tags": ["uncut"]})


def test_unlabelled_movie_remains_available_only_for_unrestricted_selection():
    item = {"title": "Film.2026.2160p", "description": "Theatrical", "indexer": "IMAX"}
    assert matches_edition(item, {})
    assert not matches_edition(item, {"tags": ["theatrical"]})
    assert "imax" not in release_tags(item)


@pytest.mark.parametrize("field", ["fileName", "filename", "sort_title", "sortTitle", "_spec_titles"])
def test_alternate_title_can_supply_missing_evidence(field):
    name = "Film.2026.IMAX.2160p"
    item = {"title": "Film.2026", field: [name] if field == "_spec_titles" else name}
    assert "imax" in release_tags(item)


def test_only_same_hash_magnet_display_name_can_supply_evidence():
    magnet = "magnet:?xt=urn:btih:"
    item = {"title": "Film.2026", "magnet_url": magnet + "a" * 40}
    item["guid"] = magnet + "b" * 40 + "&dn=Film.2026.IMAX"
    assert "imax" not in release_tags(item)
    item["guid"] = item["magnet_url"] + "&dn=Film.2026.IMAX"
    assert "imax" in release_tags(item)


def test_combination_requires_both_markers_and_beats_a_less_specific_option():
    alternatives = [["ultimate"], ["ultimate", "extended"]]
    combined = {"tags": alternatives[1], "aliases": ["Ultimate Edition"], "alternatives": alternatives}
    plain = {"tags": alternatives[0], "alternatives": alternatives}
    item = {"title": "Film.2026.Ultimate.Edition"}
    assert matches_edition(item, plain)
    assert not matches_edition(item, combined)
    item["fileName"] = "Film.2026.Extended.IMAX.mkv"
    assert release_tags(item) == {"ultimate", "extended", "imax"}
    assert matches_edition(item, combined)
    assert not matches_edition(item, plain)
    assert matches_edition(item, {"tags": ["ultimate"]})


def test_explicit_alias_matches_only_a_whole_phrase():
    option = {"tags": ["extended"], "aliases": ["Redux"]}
    assert matches_edition({"title": "Film.2026.Redux.1080p"}, option)
    assert not matches_edition({"title": "Film.2026.Reduxx.1080p"}, option)


@pytest.mark.parametrize("marker,alternative", [
    ("Theatrical", "Directors.Cut"),
    ("Directors.Cut", "Final.Cut"),
    ("Extended", "2in1"),
    ("Ultimate.Edition", "Both Cuts"),
    ("Uncut", "双版本"),
])
def test_reject_conflicting_names_and_multi_cut_packs(marker, alternative):
    option = {"tags": list(edition_tags(marker))}
    item = {"title": "Film.2026." + marker}
    assert matches_edition(item, option)
    item["filename"] = "Film.2026." + alternative
    assert not matches_edition(item, option)
    assert not release_tags(item)
    assert not matches_edition({"title": item["title"] + "." + alternative}, option)


def test_conflicting_framing_only_hides_framing():
    item = {"title": "Film.2026.Directors.Cut.IMAX", "fileName": "Film.2026.Widescreen.mkv"}
    assert release_tags(item) == {"directors_cut"}
    assert matches_edition(item, {"tags": ["directors_cut"]})
    assert matches_edition(item, {"tags": ["directors_cut", "imax"]})
    assert not matches_edition(item, {"tags": ["extended"]})


def test_later_same_hash_titles_are_rechecked_without_reparsing_earlier_labels(monkeypatch):
    from telepiplex_search import release_editions

    parsed = []
    original = release_editions._tags
    release_editions._release_label.cache_clear()

    def track(words):
        parsed.append(words)
        return original(words)

    monkeypatch.setattr(release_editions, "_tags", track)
    item = {
        "title": "Cache.Test.2026.2160p", "gate_evidence": ["identity:cache test"],
        "magnet_url": "magnet:?xt=urn:btih:" + "a" * 40,
    }
    assert not release_tags(item)
    item["_spec_titles"] = ["Cache.Test.2026.IMAX.2160p"]
    assert release_tags(item) == {"imax"}
    item["_spec_titles"].append("Cache.Test.2026.Widescreen.2160p")
    assert not release_tags(item)
    assert len(parsed) == 3
