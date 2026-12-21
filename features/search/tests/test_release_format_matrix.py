"""Independent, user-visible format combinations rather than parser-table echoes."""

from itertools import product
from urllib.parse import quote

import pytest

from telepiplex_search.release_identity import stable_release_id
from telepiplex_search.release_report import format_release_report, release_confirmation, release_keyboard


# These expected pairs are deliberately owned by the display tests; do not
# derive them from the production alias registry or parse_release_specs().
RESOLUTIONS = (
    ("4K", "2160p"),
    ("1920x1080", "1080p"),
    ("720p", "HD"),
    ("480p", "SD"),
)
VIDEO_CODECS = ("x265", "H.264", "AV1", "VP9")
AUDIO_TRACKS = (
    ("AAC2.0", "2.0有损"),
    ("DD+5.1", "5.1有损"),
    ("DTS5.1", "5.1有损"),
    ("DTS-HD.7.1", "7.1高码"),
    ("DTS-HD.MA.7.1", "7.1无损"),
    ("TrueHD.Atmos.7.1", "7.1无损"),
    ("FLAC.Stereo", "2声道无损"),
    ("Opus.6CH", "6声道有损"),
)
SEPARATORS = (" ", ".", "_", "-", "/", "][")
CASINGS = ("original", "lower", "upper")


def specification_row(item):
    report = format_release_report(
        "Feature", None, [item], {"total_indexers": 1, "final": True},
    )
    return next(line for line in report.splitlines() if line.startswith("① "))


def release_title(tokens, separator, casing="original"):
    suffix = separator.join(tokens)
    if separator == "][":
        suffix = f"[{suffix}]"
    title = f"Feature.2026.{suffix}"
    return title.lower() if casing == "lower" else title.upper() if casing == "upper" else title


@pytest.mark.parametrize(
    "resolution,video,audio,separator,casing",
    tuple(product(RESOLUTIONS, VIDEO_CODECS, AUDIO_TRACKS, SEPARATORS, CASINGS)),
)
def test_report_covers_resolution_video_audio_separator_and_case_product(
    resolution, video, audio, separator, casing,
):
    title = release_title(
        (resolution[0], "WEB-DL", video, "10bit", audio[0]),
        separator,
        casing,
    )
    report = format_release_report("Feature", None, [{"title": title}], {})
    tab = resolution[1] if resolution[1] in ("2160p", "1080p") else "其他"
    assert release_keyboard("id", [{"title": title}])[0][0]["text"] == "✓ " + tab
    extra = "" if tab != "其他" else f" · {resolution[1]}"
    assert report.splitlines()[2:] == ["🌐 流媒体", f"① 大小未知{extra} · 10bit · {audio[1]}"]


@pytest.mark.parametrize("alias,expected", (
    ("Dolby Vision", "DV"),
    ("DoVi", "DV"),
    ("HDR10+", "HDR10+"),
    ("HDR10Plus", "HDR10+"),
    ("HDR10", "HDR10"),
    ("HLG", "HLG"),
    ("SDR", "SDR"),
))
@pytest.mark.parametrize("separator", SEPARATORS)
def test_each_dynamic_range_family_reaches_the_report(alias, expected, separator):
    title = release_title(("2160p", "WEB-DL", alias, "HEVC", "DDP5.1"), separator)
    assert specification_row({"title": title}) == (
        f"① 大小未知 · {expected} · 5.1有损"
    )


@pytest.mark.parametrize("marker,expected", [
    ("DV.HDR", "DV HDR"), ("HDR10.DoVi", "DV HDR10"), ("HDR10+DV", "DV HDR10+"),
    ("DVHDR10+", "DV HDR10+"), ("DoViHDR", "DV HDR"),
    ("DV.Dolby.Vision.HDR.HDR10.HDR10+", "DV HDR10+"), ("DV", "DV"), ("HDR10+", "HDR10+"),
])
def test_combined_range_and_compact_audio_are_identical_in_list_and_confirmation(marker, expected):
    title = f"Movie.2026.2160p.BluRay.{marker}.HEVC.10bit.TrueHD.Atmos.7.1.mkv"
    item = {"title": title}
    assert specification_row(item) == f"① 大小未知 · {expected} · 10bit · 7.1无损"
    preview = release_confirmation("plan", "id", item, "/电影")["text"].splitlines()
    assert preview[1] == title
    assert preview[3:5] == [f"大小未知 · 4K · {expected} · 10bit", "蓝光 · 7.1无损"]


def test_only_technical_web_marker_contributes_a_short_source_without_changing_ranking():
    from telepiplex_search.release_formats import release_source_profile

    title = "Madame.Web.2024.1080p"
    assert "❔ 来源未明" in format_release_report("Title", None, [{"title": title}], {})
    assert "🌐 流媒体" in format_release_report("Title", None, [{"title": title + ".WEB"}], {})
    assert release_source_profile(title + ".WEB") == ("", False)
    assert specification_row({"title": title + ".WEB", "sort_title": title + ".WEB-DL.DTS5.1"}) == (
        "① 大小未知 · 5.1有损"
    )


@pytest.mark.parametrize("suffix,source,expected", (
    ("480p.DVDRip.MPEG-2.MP2.2CH", "📀 DVD压制", "SD · 2声道有损"),
    ("576p.BDRip.XviD.MP3.2CH", "💿 蓝光压制", "SD · 2声道有损"),
    ("1080i.HDTV.VC-1.AC3.5.1", "📺 电视录制", "1080i · 5.1有损"),
    ("2160p.REMUX.H.265.DTS-HD.HRA.7.1", "🎞️ 重封装", "7.1高码"),
    ("1080p.WEBRip.H264.HE-AAC.2CH", "🌐 流媒体压制", "2声道有损"),
    ("1080p.WEB-DL.VP8.Vorbis.2CH", "🌐 流媒体", "2声道有损"),
    ("1080p.BluRay.AVC.ALAC.6CH", "💿 蓝光", "6声道无损"),
    ("1080p.BluRay.AVC.LPCM.5.1", "💿 蓝光", "5.1无损"),
    ("2160p.REMUX.HEVC.TrueHD.7.1.4.Atmos", "🎞️ 重封装", "7.1.4无损"),
    ("2160p.REMUX.HEVC.DTS-X.7.1.4", "🎞️ 重封装", "7.1.4"),
    ("1080P_WEB_DL_H_264_DDP5_1", "🌐 流媒体", "5.1有损"),
    ("2160p.Blu-Ray.H-265.DTS_HD_MA_7_1", "💿 蓝光", "7.1无损"),
    ("1080p.WEBRip.h264.HE_AAC.2_0", "🌐 流媒体压制", "2.0有损"),
    ("1080p.WEB-DL.AVC.DD51", "🌐 流媒体", "5.1有损"),
))
def test_source_channels_and_tier_survive_internal_separators(suffix, source, expected):
    text = format_release_report("Feature", None, [{"title": "Feature.2026." + suffix}], {})
    assert text.splitlines()[2:] == [source, "① 大小未知 · " + expected]


@pytest.mark.parametrize("title", (
    "Feature.2026.1080p.H.264.AAC2.0",
    "Feature_2026_1080p_H.264_AAC2.0",
))
def test_fullwidth_forms_do_not_drop_known_capabilities(title):
    fullwidth = "".join(chr(ord(value) + 0xFEE0) if "!" <= value <= "~" else value for value in title)
    assert specification_row({"title": fullwidth}) == "① 大小未知 · 2.0有损"


@pytest.mark.parametrize("title,expected", (
    ("Feature 2.0 (2026)", "① 大小未知 · 分辨率未知"),
    ("Feature.2026.1080p.x264.AAC.v2.0", "① 大小未知 · 有损"),
    ("Atmosphere.2026.1080p.AAC", "① 大小未知 · 有损"),
    ("Feature.2026.1080p.AAC.44.1kHz", "① 大小未知 · 有损"),
    ("Feature.2026.1080p.AAC.1.0Mbps", "① 大小未知 · 有损"),
    ("Feature.2026.1080p.DTSx264", "① 大小未知"),
    ("Feature.2026.1080p.StereoType", "① 大小未知"),
    ("Feature.2026.1080p.10bit", "① 大小未知 · 10bit"),
    ("Feature.2026.1080p.Dual.Audio", "① 大小未知"),
))
def test_absent_capabilities_stay_unknown_and_decimals_are_not_channels(title, expected):
    assert specification_row({"title": title}) == expected


def test_container_and_frame_rate_do_not_imply_codec_or_audio_channels():
    item = {"title": "Feature.2026.1080p.23.976fps.mkv"}
    assert specification_row(item) == "① 大小未知 · 23.976fps"
    assert "大小未知 · FHD · 23.976fps" in release_confirmation("p", "r", item, "/电影")["text"]


@pytest.mark.parametrize("evidence_key", ("sort_title", "sortTitle", "magnet_url", "magnetUrl", "download_url", "downloadUrl"))
def test_same_release_alternate_titles_fill_missing_specs_through_all_public_aliases(evidence_key):
    complete = "Feature.2026.2160p.WEB-DL.HEVC.10bit.DDP5.1"
    value = (
        "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=" + quote(complete)
        if "url" in evidence_key.lower() else complete
    )
    assert specification_row({"title": "Feature.2026.2160p", evidence_key: value}) == (
        "① 大小未知 · 10bit · 5.1有损"
    )


@pytest.mark.parametrize("fallback", (
    "Feature.2026.2160p.WEB-DL.HEVC.DDP5.1.Atmos",
    "Feature.2026.1080p.BluRay.AVC.DDP5.1.Atmos",
    "Feature.2026.1080p.WEB-DL.HEVC.DDP5.1.Atmos",
    "Feature.2026.1080p.WEB-DL.AVC.DTS5.1.Atmos",
    "Feature.2026.1080p.WEB-DL.AVC.SDR.AAC2.0",
))
def test_conflicting_fallback_cannot_upgrade_known_primary_specs(fallback):
    assert specification_row({
        "title": "Feature.2026.1080p.WEB-DL.AVC.HDR10.AAC",
        "sort_title": fallback,
    }) == "① 大小未知 · HDR10 · 有损"


@pytest.mark.parametrize("primary,fallback,expected", (
    (
        "Feature.2160p.DV.HEVC",
        "Feature.2160p.DV.HDR10+.HEVC.DDP5.1",
        "① 大小未知 · DV HDR10+ · 5.1有损",
    ),
    (
        "Feature.2160p.HDR.HEVC",
        "Feature.2160p.HDR10+.HEVC.DDP5.1",
        "① 大小未知 · HDR10+ · 5.1有损",
    ),
    (
        "Feature.2160p.HDR10.HEVC",
        "Feature.2160p.HDR10+.HEVC.DDP5.1",
        "① 大小未知 · HDR10+ · 5.1有损",
    ),
    (
        "Feature.2160p.DV.HDR10.HEVC",
        "Feature.2160p.DV.HDR10+.HEVC.DDP5.1",
        "① 大小未知 · DV HDR10+ · 5.1有损",
    ),
    (
        "Feature.2160p.SDR.HEVC",
        "Feature.2160p.DV.HDR10.HEVC.DDP5.1",
        "① 大小未知 · SDR",
    ),
    (
        "Feature.2160p.HLG.HEVC",
        "Feature.2160p.HDR10.HEVC.DDP5.1",
        "① 大小未知 · HLG",
    ),
    (
        "Feature.2160p.HDR10.HEVC",
        "Feature.2160p.HLG.HEVC.DDP5.1",
        "① 大小未知 · HDR10",
    ),
))
def test_hdr_refinements_and_compatible_layers_fill_without_accepting_conflicts(primary, fallback, expected):
    assert specification_row({"title": primary, "sort_title": fallback}) == expected


@pytest.mark.parametrize("first,second,expected", (
    (
        "Feature.2160p.WEB-DL.HEVC.AAC2.0",
        "Feature.2160p.BluRay.HDR10.HEVC.TrueHD7.1.Atmos",
        "① 大小未知 · 2.0有损",
    ),
    (
        "Feature.2160p.HEVC.AAC2.0",
        "Feature.2160p.HDR10.HEVC.DTS7.1.Atmos",
        "① 大小未知 · 2.0有损",
    ),
    (
        "Feature.2160p.SDR.HEVC",
        "Feature.2160p.DV.HDR10.HEVC.DDP5.1",
        "① 大小未知 · SDR",
    ),
))
def test_later_magnet_facts_must_agree_with_already_accepted_sort_title(first, second, expected):
    assert specification_row({
        "title": "Feature.2160p.HEVC",
        "sort_title": first,
        "magnet_url": "magnet:?xt=urn:btih:" + "b" * 40 + "&dn=" + quote(second),
    }) == expected


def test_eight_dense_format_results_keep_their_callback_targets():
    ranked = [{
        "title": (
            f"Feature{index}.2026.2160p.REMUX.DV.HDR10+.HEVC.12bit."
            "TrueHD.7.1.Atmos.DTS-HD.MA.AAC2.0.FLAC.23.976fps.mkv"
        ),
        "size": (30 + index) * 1024 ** 3,
        "seeders": 10,
        "magnet_url": "magnet:?xt=urn:btih:" + f"{index + 1:040x}",
    } for index in range(12)]
    report = format_release_report("Feature", None, ranked, {"total_indexers": 1, "final": True})
    lines = report.splitlines()
    assert len(report) <= 4096
    assert len(lines) == 3 + 8
    assert lines[2] == "🎞️ 重封装"
    for index in range(8):
        row = lines[3 + index]
        assert row.startswith("①②③④⑤⑥⑦⑧⑨⑩⑪⑫"[index] + " ")
        assert len(row) <= 180
        assert f"{30 + index}GB · DV HDR10+ · 12bit · 23.976fps · 7.1无损" in row
        assert "活种" not in row
    buttons = [button for row in release_keyboard("formats", ranked)[1:-1] for button in row]
    assert [button["callback_data"] for button in buttons] == [
        "search:release:formats:" + stable_release_id(item) for item in ranked[:8]
    ]
    assert all(len(button["callback_data"].encode()) <= 64 for button in buttons)
