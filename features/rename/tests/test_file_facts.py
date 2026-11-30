import pytest

from telepiplex_rename.file_facts import (
    build_file_facts,
    parse_file_evidence,
)
from telepiplex_rename.content_probe import build_metadata_probe
from telepiplex_rename.file_groups import build_provisional_groups


def _facts(*nodes):
    return build_file_facts(
        list(nodes),
        root_path="/Downloads/乱序根目录",
        provider="115",
        snapshot_id="snapshot-1",
    )


def test_veep_year_is_qualifier_not_part_of_title_key():
    video, subtitle = _facts(
        {
            "file_id": "video-1",
            "relative_path": "wrong/Veep.S07E01.mkv",
            "name": "Veep.S07E01.mkv",
            "is_dir": False,
        },
        {
            "file_id": "subtitle-1",
            "relative_path": "also-wrong/Veep (2012) S07E01.chs.srt",
            "name": "Veep (2012) S07E01.chs.srt",
            "is_dir": False,
        },
    )

    video_evidence = parse_file_evidence(video)
    subtitle_evidence = parse_file_evidence(subtitle)

    assert video_evidence.title_key == "veep"
    assert subtitle_evidence.title_key == "veep"
    assert video_evidence.year_hint is None
    assert subtitle_evidence.year_hint == 2012
    assert video_evidence.directory_hints == ("wrong",)
    assert subtitle_evidence.directory_hints == ("also-wrong",)


def test_unmarked_four_digit_suffix_survives_provisional_identity():
    fact = _facts({
        "file_id": "raw-movie",
        "relative_path": "任意目录/Raw.Movie.2024.Source.mkv",
        "is_dir": False,
    })[0]

    evidence = parse_file_evidence(fact)

    assert evidence.title_candidates == ("Raw Movie 2024",)
    assert evidence.title_key == "rawmovie2024"
    assert evidence.year_hint is None


@pytest.mark.parametrize(("filename", "query", "year_hint"), [
    ("1917.mkv", "1917", ""),
    ("1917.2019.1080p.mkv", "1917 2019", "2019"),
    ("Blade.Runner.2049.2017.2160p.mkv", "Blade Runner 2049 2017", "2017"),
    ("Blade.Runner.2099.S01E01.2160p.mkv", "Blade Runner 2099", ""),
    ("Blade Runner 2099 (2026) S01E01.mkv", "Blade Runner 2099 (2026)", "2026"),
    ("Silver Horizon 2099 2102 S01E01.mkv", "Silver Horizon 2099 2102", ""),
    ("Raw.Movie.2024.Source.mkv", "Raw Movie 2024", "2024"),
])
def test_probe_preserves_numbered_titles_for_metadata_search(filename, query, year_hint):
    probe = build_metadata_probe({
        "resource_name": filename,
        "file_tree": [{"relative_path": filename}],
    })

    assert probe["identity_query"] == query
    assert query in probe["identity_candidates"]
    assert probe["year_hint"] == year_hint
    assert not probe["requires_recovery"]


def test_provisional_groups_do_not_merge_distinct_numbered_filename_titles():
    names = (
        "1917.mkv",
        "1917.2019.1080p.mkv",
        "Blade.Runner.2049.2017.2160p.mkv",
        "Blade.Runner.2099.S01E01.2160p.mkv",
        "Blade Runner 2099 (2026) S01E02.mkv",
    )
    facts = _facts(*({"file_id": name, "relative_path": name} for name in names))
    groups = build_provisional_groups([parse_file_evidence(fact) for fact in facts])

    assert {group.title_key: group.source_ids for group in groups} == {
        "1917": (names[0],),
        "19172019": (names[1],),
        "bladerunner20492017": (names[2],),
        "bladerunner2099": (names[4], names[3]),
    }


def test_probe_does_not_discard_numbered_title_on_prefix_majority():
    probe = build_metadata_probe({
        "resource_name": "Blade Runner",
        "file_tree": [{"relative_path": filename} for filename in (
            "Blade.Runner.S01E01.mkv",
            "Blade.Runner.S01E02.mkv",
            "Blade.Runner.2099.S01E03.mkv",
        )],
    })

    assert probe["identity_query"] == ""
    assert probe["query_confidence"] == "low"
    assert probe["requires_recovery"]
    assert "identity_conflict" in probe["recovery_reasons"]
    assert set(probe["identity_candidates"]) == {"Blade Runner", "Blade Runner 2099"}


def test_probe_keeps_consensus_with_marked_year_and_release_markers():
    probe = build_metadata_probe({
        "resource_name": "Veep",
        "file_tree": [{"relative_path": filename} for filename in (
            "Veep.S07E01.mkv",
            "Veep.S07E02.1080p.mkv",
            "Veep (2012) S07E03.mkv",
        )],
    })

    assert probe["identity_query"] == "Veep"
    assert probe["query_confidence"] == "high"
    assert probe["year_hint"] == "2012"
    assert not probe["requires_recovery"]


def test_video_and_subtitle_keep_independent_filename_identity():
    video, subtitle = _facts(
        {
            "file_id": "v",
            "relative_path": "Mixed/Veep.S07E01.mkv",
            "is_dir": False,
        },
        {
            "file_id": "s",
            "relative_path": "Mixed/Honey.and.Clover.S01E01.eng.ass",
            "is_dir": False,
        },
    )

    video_evidence = parse_file_evidence(video)
    subtitle_evidence = parse_file_evidence(subtitle)

    assert video_evidence.title_candidates == ("Veep",)
    assert subtitle_evidence.title_candidates == ("Honey and Clover",)
    assert video_evidence.title_key == "veep"
    assert subtitle_evidence.title_key == "honeyandclover"


def test_honey_and_clover_dash_episode_is_file_level_episode_evidence():
    fact = _facts({
        "file_id": "honey-1",
        "relative_path": "混乱/Honey and Clover S1 - 01.mkv",
        "is_dir": False,
    })[0]

    evidence = parse_file_evidence(fact)

    assert evidence.title_candidates == ("Honey and Clover",)
    assert evidence.season_number == 1
    assert evidence.episode_number == 1
    assert evidence.confidence == "high"


def test_anime_auxiliary_markers_keep_work_identity_without_episode_identity():
    main, opening, ending = _facts(
        {
            "file_id": "main",
            "relative_path": (
                "混乱/[Kirion] Honey and Clover S2 - 01 "
                "(BD 1280x720 x264 QAAC).mp4"
            ),
            "is_dir": False,
        },
        {
            "file_id": "opening",
            "relative_path": (
                "混乱/[Kirion] Honey and Clover S2 - NCOP - 01 "
                "(BD 1280x720 x264 QAAC).mp4"
            ),
            "is_dir": False,
        },
        {
            "file_id": "ending",
            "relative_path": (
                "混乱/[Kirion] Honey and Clover S2 - NCED - 03 [ S2 ] "
                "(BD 1280x720 x264 QAAC).mp4"
            ),
            "is_dir": False,
        },
    )

    main_evidence = parse_file_evidence(main)
    opening_evidence = parse_file_evidence(opening)
    ending_evidence = parse_file_evidence(ending)

    assert opening_evidence.title_key == main_evidence.title_key
    assert ending_evidence.title_key == main_evidence.title_key
    assert opening_evidence.content_role == "opening"
    assert ending_evidence.content_role == "ending"
    assert opening_evidence.season_number == 2
    assert ending_evidence.season_number == 2
    assert opening_evidence.episode_number is None
    assert ending_evidence.episode_number is None
    assert opening_evidence.confidence == "high"
    assert ending_evidence.confidence == "high"


def test_contextual_op_ed_markers_do_not_capture_ordinary_title_tokens():
    opening, ending, ordinary = _facts(
        {
            "file_id": "opening",
            "relative_path": "Honey and Clover S2 - OP - 02.mp4",
            "is_dir": False,
        },
        {
            "file_id": "ending",
            "relative_path": "Honey and Clover S2 - ED - 03.mp4",
            "is_dir": False,
        },
        {
            "file_id": "ordinary",
            "relative_path": "Ed.S01E01.mkv",
            "is_dir": False,
        },
    )

    opening_evidence = parse_file_evidence(opening)
    ending_evidence = parse_file_evidence(ending)
    ordinary_evidence = parse_file_evidence(ordinary)

    assert opening_evidence.title_candidates == ("Honey and Clover",)
    assert ending_evidence.title_candidates == ("Honey and Clover",)
    assert opening_evidence.content_role == "opening"
    assert ending_evidence.content_role == "ending"
    assert opening_evidence.season_number == 2
    assert ending_evidence.season_number == 2
    assert ordinary_evidence.title_candidates == ("Ed",)
    assert ordinary_evidence.content_role == "main"
    assert ordinary_evidence.episode_number == 1


def test_source_id_prefers_provider_id_and_fallback_is_stable():
    facts = _facts(
        {
            "file_id": "provider-file-id",
            "relative_path": "A/Veep.mkv",
            "is_dir": False,
        },
        {
            "relative_path": "B/Veep.mkv",
            "is_dir": False,
        },
        {
            "relative_path": "B/Veep.mkv",
            "is_dir": False,
        },
    )

    assert facts[0].source_id == "provider-file-id"
    assert facts[1].source_id == facts[2].source_id
    assert facts[1].source_id.startswith("path:")


def test_non_media_node_is_retained_without_mutation_identity():
    fact = _facts({
        "file_id": "readme",
        "relative_path": "Release/README.txt",
        "size": 12,
        "is_dir": False,
    })[0]

    evidence = parse_file_evidence(fact)

    assert fact.media_kind == "non_media"
    assert fact.size == 12
    assert evidence.title_candidates == ()
    assert evidence.title_key == ""
    assert evidence.content_role == "unknown"


def test_legacy_probe_exposes_video_and_subtitle_file_evidence():
    probe = build_metadata_probe({
        "provider": "115",
        "download_root": "/Downloads/Raw.Release",
        "file_tree": [{
            "file_id": "video",
            "relative_path": "Video/Veep.S07E01.mkv",
            "is_dir": False,
        }, {
            "file_id": "subtitle",
            "relative_path": "Subs/Honey.and.Clover.S01E01.eng.ass",
            "is_dir": False,
        }],
    })

    assert [item["source_id"] for item in probe["file_evidence"]] == [
        "video",
        "subtitle",
    ]
    assert [item["title_key"] for item in probe["file_evidence"]] == [
        "veep",
        "honeyandclover",
    ]


def test_legacy_probe_does_not_conflict_on_missing_versus_explicit_year():
    probe = build_metadata_probe({
        "provider": "115",
        "download_root": "/Downloads/Raw.Release",
        "file_tree": [{
            "file_id": "video",
            "relative_path": "Video/Veep.S07E01.mkv",
            "is_dir": False,
        }, {
            "file_id": "subtitle",
            "relative_path": "Subs/Veep (2012) S07E01.chs.srt",
            "is_dir": False,
        }],
    })

    assert probe["identity_query"] == "Veep"
    assert "identity_conflict" not in probe["recovery_reasons"]
    assert {item["year_hint"] for item in probe["file_evidence"]} == {
        None,
        2012,
    }


def test_subtitle_filename_never_produces_language_evidence():
    discovered, marked = _facts(
        {
            "file_id": "discovery",
            "relative_path": (
                "Veep.S07E02.Discovery.Weekend."
                "1080p.BluRay.x265.Silence.srt"
            ),
            "is_dir": False,
        },
        {
            "file_id": "marked",
            "relative_path": "Veep.S07E03.CHS&ENG.forced.sdh.cc.ass",
            "is_dir": False,
        },
    )

    evidence = [parse_file_evidence(discovered), parse_file_evidence(marked)]

    assert [item.subtitle_language for item in evidence] == [
        "unknown",
        "unknown",
    ]
    assert [item.subtitle_variant for item in evidence] == [
        "unknown",
        "unknown",
    ]
    assert all(
        "filename:subtitle_language" not in item.evidence
        for item in evidence
    )
