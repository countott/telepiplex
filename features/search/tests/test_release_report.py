import unittest
from urllib.parse import quote

from telepiplex_search.release_gate import ReleaseGateResult
from telepiplex_search.release_report import (
    format_release_report,
    release_confirmation,
    release_keyboard,
)
from telepiplex_search.release_identity import stable_release_id


class ReleaseReportTest(unittest.TestCase):
    def test_long_confirmation_keeps_the_path_and_facts_within_telegram_budget(self):
        item = {"title": "Movie." + "🎬" * 2300, "indexer": "🎬" * 110, "seeders": 1}
        path = "/" + "🎞" * 180
        preview = release_confirmation("p", "id", item, path)
        text = preview["text"]
        self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 4096)
        self.assertTrue(text.splitlines()[1].endswith("…"))
        self.assertIn(path, text)
        self.assertIn("做种 1", text)
        self.assertNotIn("�", text)

    def test_private_detail_urls_never_enter_the_operation_payload(self):
        for url in (
            "https://site.example/file?passkey=private", "https://site.example/file?api%5FKey=private",
            "https://site.example/file#access_token=private", "https://user:private@site.example/item",
            "https://site.example/file?return=https%3A%2F%2Fother.example%2F%3Ftoken%3Dprivate",
            "https://site.example:wrong/file", "https://site.example/file\\bad",
        ):
            with self.subTest(url=url):
                preview = release_confirmation("p", "id", {"title": "Movie", "info_url": url}, "/电影")
                self.assertNotIn("url", str(preview))
                self.assertNotIn("private", str(preview))
                self.assertIn("确认下载", str(preview["data"]))

    def test_logged_flac_title_stays_unknown_but_explicit_filename_has_two_channels(self):
        title = "[yolerejiju] The Secret World of Arrietty 2010 (BD Remux 1080p FLAC H.264) [Multi-Audio] | Karigurashi no Arrietty | 借りぐらしのアリエッティ"
        row = self._specification_row({"title": title})
        self.assertIn("无损", row)
        filename = "The.Secret.World.of.Arrietty.2010.1080p.BluRay.Remux.AVC.MULTi.FLAC.2.0-yolerejiju.mkv"
        self.assertIn("2.0无损", self._specification_row({"title": filename}))
        preview = release_confirmation("plan", "release", {
            "title": title, "indexer": "test", "size": 100, "seeders": 20,
            "info_url": "https://example.com/torrents/123",
        }, "/动画电影")
        self.assertIn(title, preview["text"])
        self.assertIn("蓝光重封 · 无损", preview["text"])
        self.assertIn("无损", preview["text"])
        self.assertEqual(preview["data"]["keyboard"][1][0]["url"], "https://example.com/torrents/123")
        self.assertLessEqual(len(preview["text"]), 4096)

    def test_confirmation_distinguishes_zero_seeders_from_missing_data(self):
        from telepiplex_search.adapters.prowlarr import _normalize_result

        for fields, expected in (
            ({"seeders": 0}, "🔴 死种　做种 0"),
            ({"seeders": 0, "leechers": 1}, "🟠 疑似死种　做种 0 · 下载中 1"),
            ({"seeders": 1, "leechers": 0}, "🟢 活种　做种 1 · 下载中 0"),
            ({}, "⚪ 做种情况未知"),
            ({"seeders": -1}, "⚪ 做种情况未知"),
        ):
            with self.subTest(fields=fields):
                item = _normalize_result({"title": "Movie", "size": 2 * 1024**3, **fields})
                preview = release_confirmation("plan", "release", item, "/电影")
                self.assertEqual(preview["text"].splitlines(), [
                    "下载到 115 · /电影", "Movie", "", "2GB · 分辨率未知", "来源未明", "", expected,
                ])
                self.assertEqual(preview["data"]["keyboard"][0][0]["text"], "确认下载")

    def _specification_row(self, item):
        text = format_release_report(
            "Movie", None, [item], {"total_indexers": 1},
        )
        return next(line for line in text.splitlines() if line.startswith("① "))

    def test_resolution_tabs_preserve_page_limits_source_order_and_selection(self):
        from telepiplex_search.release_report import display_versions

        def release(number, tags):
            return {"title": "Movie.2026." + tags, "size": number * 1024**3,
                    "magnet_url": f"magnet:?xt=urn:btih:{number:040x}"}

        ranked = [
            release(1, "4320p.WEB.HDR10"), release(2, "2160p.WEBRip"),
            release(3, "4K.WEB-DL.AI.Upscaled"), release(4, "2160p.BDRemux.DV.HDR10.10bit.TrueHD7.1"),
            release(5, "2160p.WEBRip"), release(6, "2160p.BDRip"),
            release(7, "1080p.WEB"), release(8, "7680x4320.BluRay.超分"),
            release(9, "1440p.WEB-DL"), release(10, "1080i.HDTV"),
        ]
        selected = display_versions(ranked, 4)
        self.assertEqual(len(selected), 9)
        self.assertNotIn(ranked[5], selected)
        text = format_release_report("蜘蛛人：重生日 (2026)", None, selected, {"total_indexers": 25})
        self.assertEqual(text.splitlines(), [
            "蜘蛛人：重生日 (2026) · 已查 25/25 站点", "",
            "💿 蓝光重封", "① 4GB · DV HDR10 · 10bit · 7.1无损", "",
            "🌐 流媒体压制", "② 2GB", "③ 5GB", "", "⬆️ 超分", "④ 3GB",
        ])
        keyboard = release_keyboard("p", selected)
        self.assertEqual([button["text"] for button in keyboard[0]], ["✓ 2160p", "1080p", "其他"])
        self.assertEqual([button["callback_data"] for row in keyboard[1:-1] for button in row], [
            "search:release:p:" + stable_release_id(ranked[i]) for i in (3, 1, 4, 2)
        ])
        other = format_release_report("Movie", None, selected, {}, page="other")
        self.assertEqual(other.splitlines()[2:], [
            "🌐 流媒体", "① 1GB · 8K · HDR10", "② 9GB · 1440p", "",
            "📺 电视录制", "③ 10GB · 1080i", "", "⬆️ 超分", "④ 8GB · 8K",
        ])
        self.assertEqual(release_keyboard("p", selected, page="other")[0][2]["text"], "✓ 其他")

    def test_explicit_upscale_retains_its_original_source_in_confirmation_only(self):
        for marker in ("Upscale", "Upscaled", "AI Upscale", "超分"):
            with self.subTest(marker=marker):
                item = {"title": f"Movie.2026.2160p.BDRip.{marker}.DTS-HD.MA.5.1",
                        "indexer": "Site", "seeders": 3, "leechers": 2, "files": 4,
                        "publish_date": "2026-12-09T12:13:14Z", "size": int(15.2 * 1024**3)}
                text = format_release_report("Movie", None, [item], {})
                self.assertEqual(text.splitlines()[2:], ["⬆️ 超分", "① 15.2GB · 5.1无损"])
                self.assertEqual(release_confirmation("p", "r", item, "/电影")["text"].splitlines(), [
                    "下载到 115 · /电影", item["title"], "", "15.2GB · 4K", "超分 · 蓝光压制 · 5.1 声道 · 无损",
                    "", "🟢 活种　做种 3 · 下载中 2", "站点 Site · 共 4 个文件", "发布于 2026-12-09",
                ])
        normal = format_release_report("Movie", None, [{"title": "Movie.2026.8K.WEB.TheUpscaler"}], {})
        self.assertNotIn("超分", normal)
        self.assertIn("8K", normal)

    def test_specs_recognize_release_separators_cjk_and_video_aliases(self):
        cases = (
            ("剧集_1080P_WEB_DL_DDP5_1", "① 大小未知 · 5.1有损"),
            ("电影2160p蓝光杜比视界HDR10Plus国语5.1声道", "① 大小未知 · DV HDR10+ · 5.1"),
            ("Movie.3840x2160.WEBRip.Dolby-Vision.HDR10Plus.EAC3.6CH", "① 大小未知 · DV HDR10+ · 6声道有损"),
            ("Movie.1920×1080.Blu-Ray.HDR10P.AAC.2CH", "① 大小未知 · HDR10+ · 2声道有损"),
            ("Movie_4K_WEBRip_HLG_DD51", "① 大小未知 · HLG · 5.1有损"),
            ("Movie.1080p.WEB.DL.DD+5.1", "① 大小未知 · 5.1有损"),
            ("Movie.720p.WEBRip.AAC.Stereo", "① 大小未知 · HD · 2声道有损"),
            ("Movie.1080p.BluRay.FLAC.Mono", "① 大小未知 · 1声道无损"),
            ("Movie.1080i.1920x1080.x264.8-bit.AAC2.0", "① 大小未知 · 1080i · 8bit · 2.0有损"),
            ("Movie.2160p.AV1.10.bit.Opus.6ch", "① 大小未知 · 10bit · 6声道有损"),
        )
        for title, expected in cases:
            with self.subTest(title=title):
                self.assertEqual(self._specification_row({"title": title}), expected)

    def test_specs_choose_largest_explicit_track_and_ignore_title_decimals(self):
        cases = (
            ("Movie.1080p.AAC2.0.DTS-HD.MA.5.1", "① 大小未知 · 5.1无损"),
            ("Movie.1080p.AAC2.0.TrueHD7.1.Atmos", "① 大小未知 · 7.1无损"),
            ("Movie.3.0.2026.1080p.WEB-DL.AAC", "① 大小未知 · 有损"),
            ("Movie.2026.1080p.AAC10.0.2", "① 大小未知 · 10.0.2有损"),
            ("Movie.2026.1080p.DD5.1.640kbps", "① 大小未知 · 5.1有损"),
        )
        for title, expected in cases:
            with self.subTest(title=title):
                self.assertEqual(self._specification_row({"title": title}), expected)

    def test_source_labels_are_compact_and_remux_needs_origin_evidence(self):
        for expected, sources in (
            ("💿 蓝光重封", ("BDRemux", "BD Remux", "BluRay.REMUX", "UHD.Blu-Ray.Remux")),
            ("💿 蓝光压制", ("BDRip", "BRRip", "BluRay.x264", "BluRay.x265")),
            ("🌐 流媒体", ("WEB", "WEB-DL", "WEBMux", "WEBRemux", "WEB-DL.REMUX")),
            ("🌐 流媒体压制", ("WEBRip", "WEB-Rip")),
            ("📀 DVD重封", ("DVD Remux", "DVDRemux")),
            ("📀 DVD压制", ("DVDRip", "DVD.Rip")),
            ("💽 蓝光原盘", ("BDMV", "BDISO", "BD ISO", "BluRay.ISO")),
            ("💽 DVD原盘", ("DVD ISO", "DVDISO", "VIDEO_TS")),
            ("📺 电视录制", ("HDTV", "UHDTV", "TVRip", "PDTV", "SDTV", "DSR")),
            ("💿 蓝光", ("BluRay", "BD", "蓝光", "BluRay.HEVC", "Blu-Ray.AVC")),
            ("📀 DVD", ("DVD", "DVD5", "DVD9")),
            ("🎞️ 重封装", ("REMUX", "UHDRemux")),
            ("💽 HD DVD", ("HD DVD", "HDDVDRip")),
            ("📼 录像带", ("VHS", "VHSRip")),
            ("💿 VCD", ("VCD", "SVCD")),
            ("🎬 预览版", ("DVDSCR", "Screener", "SCR")),
            ("🎬 工作样片", ("WORKPRINT", "WP")),
            ("🎥 枪版", ("CAM", "HDCAM", "TS", "HDTS")),
            ("🎞️ 胶片转录", ("Telecine", "TC", "HDTC")),
            ("❔ 来源未明", ("", "MPEG-TS")),
        ):
            for source in sources:
                with self.subTest(source=source):
                    item = {"title": f"Movie.2026.1080p.{source}.AAC2.0.ts"}
                    text = format_release_report("Movie", None, [item], {})
                    self.assertEqual(text.splitlines()[2:], [expected, "① 大小未知 · 2.0有损"])
        for scan, expected in (("1080p", "💿 蓝光重封"), ("2160p", "🎞️ 重封装")):
            item = {"title": "Movie.1080p.REMUX.AAC2.0", "sort_title": f"Movie.{scan}.BDRemux.AAC2.0"}
            self.assertIn(expected, format_release_report("Movie", None, [item], {}))

    def test_capabilities_do_not_come_from_substrings_or_codec_defaults(self):
        for title, expected in (
            ("Atmosphere.2026.1080p.AAC-GROUP", "① 大小未知 · 有损"),
            ("Movie.1080p.DTSx264-GROUP", "① 大小未知"),
            ("Movie.1080p.AC3-GROUP", "① 大小未知 · 有损"),
            ("Movie.1080p.TrueHD-GROUP", "① 大小未知 · 无损"),
            ("Movie.1080p.Dual.Audio-GROUP", "① 大小未知"),
        ):
            with self.subTest(title=title):
                self.assertEqual(self._specification_row({"title": title}), expected)

    def test_detailed_specs_keep_remux_origin_and_reject_conflicting_source(self):
        item = {"title": "Movie.2026.2160p.BDRemux.HEVC", "sort_title": "Movie.2026.2160p.WEBRemux.AAC5.1"}
        self.assertEqual(self._specification_row(item), "① 大小未知")
        detail = release_confirmation("plan", "id", item, "/电影")["text"]
        self.assertIn("大小未知 · 4K\n蓝光重封", detail)
        self.assertNotIn("流媒体", detail)

    def test_missing_specs_can_use_same_release_magnet_name_and_sort_title(self):
        shortened = "The Wire (2002) S01-5 S01-S05 (1080p BluRay x265 HEVC 10bit"
        full_name = "The Wire (2002) Season 1-5 S01-S05 (1080p BluRay x265 HEVC 10bit AAC 5.1 Silence)"
        for evidence in (
            {"sort_title": full_name},
            {"magnet_url": "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=" + quote(full_name)},
            {"download_url": "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=" + quote(full_name)},
        ):
            with self.subTest(evidence=evidence):
                self.assertEqual(
                    self._specification_row({"title": shortened, **evidence}),
                    "① 大小未知 · 10bit · 5.1有损",
                )
        self.assertEqual(
            self._specification_row({"title": shortened}),
            "① 大小未知 · 10bit",
        )

    def test_real_magnet_name_survives_synthetic_link_only_for_matching_hash(self):
        from telepiplex_search.adapters.prowlarr import _normalize_result

        title = "Spider-Man: Brand New Day (2026) (2160p UHD BluRay x265 DV HDR10+ r00t) [QxR]"
        full = "Spider-Man - Brand New Day (2026) (2160p UHD BluRay x265 10bit DV HDR10+ TrueHD Atmos 7.1 r00t)"
        for digest in ("a"*40, "b"*40, "invalid"):
            with self.subTest(digest=digest):
                item = _normalize_result({
                    "title": title, "infoHash": "a"*40,
                    "sortTitle": "spider man brand new day 2026 2160p uhd bluray x265 dv hdr10 r00t qxr",
                    "downloadUrl": f"magnet:?xt=urn:btih:{digest}&dn={quote(full)}",
                })
                self.assertEqual(item["download_url"], "magnet:?xt=urn:btih:" + "A"*40 + "&dn=" + quote(title))
                preview = release_confirmation("plan", "id", item, "/电影")["text"]
                self.assertNotIn("排序标题", preview)
                self.assertNotIn("?ch", preview)
                if digest == "a"*40:
                    self.assertIn("4K · DV HDR10+ · 10bit\n蓝光压制 · 7.1 声道 · 无损", preview)
                    self.assertIn("7.1无损", self._specification_row(item))
                else:
                    self.assertNotIn("7.1 声道", preview)
                    self.assertNotIn("10bit", preview)

    def test_primary_specs_win_over_conflicting_fallback(self):
        self.assertEqual(self._specification_row({
            "title": "Movie.1080p.WEB-DL.SDR.AAC2.0",
            "sort_title": "Movie.2160p.BluRay.HDR10.DTS5.1",
        }), "① 大小未知 · SDR · 2.0有损")
        self.assertEqual(self._specification_row({
            "title": "Movie.1080p.WEB-DL.SDR.AAC",
            "sort_title": "Movie.2160p.BluRay.HDR10.DTS5.1",
        }), "① 大小未知 · SDR · 有损")
        self.assertEqual(self._specification_row({
            "title": "Movie.1080p.Atmos",
            "sort_title": "Movie.1080p.DDP5.1.Atmos",
        }), "① 大小未知 · 5.1有损")
        self.assertEqual(self._specification_row({
            "title": "Movie.1080p",
            "sort_title": "Movie.1080p.DDP.Atmos",
        }), "① 大小未知 · 有损")
        self.assertEqual(self._specification_row({
            "title": "Movie.1080p.AAC",
            "sort_title": "Movie.1080p.DTS5.1",
        }), "① 大小未知 · 有损")
        self.assertEqual(self._specification_row({
            "title": "Movie.1080p.AAC2.0",
            "sort_title": "Movie.1080p.AAC5.1.Atmos",
        }), "① 大小未知 · 2.0有损")
        self.assertEqual(self._specification_row({
            "title": "Movie.1080p.Atmos",
            "sort_title": "Movie.1080p.TrueHD7.1",
        }), "① 大小未知 · 7.1无损")

    def test_logged_the_wire_resource_keeps_known_capabilities_visible(self):
        self.assertEqual(self._specification_row({
            "title": "The.Wire.S01.2160p.x265.10bit.DTS-HD.MA.5.1[TheUpscaler]",
        }), "① 大小未知 · 10bit · 5.1无损")

    def test_catalog_integration_keeps_normalized_edition_markers(self):
        item = {"title": "Movie_1080p_IMAX_Remastered_AAC_2CH"}
        self.assertEqual(self._specification_row(item), "① 大小未知 · IMAX · 2声道有损")
        preview = release_confirmation("p", "r", item, "/电影")["text"]
        self.assertIn("大小未知 · IMAX · FHD", preview)
        self.assertIn("Remastered", preview)
        self.assertEqual(preview.count(" · IMAX"), 1)

    def test_only_explicit_framing_appears_after_size_on_every_resolution_page(self):
        for name, expected in (
            ("2160p.IMAX.DV.HDR10.10bit", "IMAX · DV HDR10 · 10bit"),
            ("1080p.Open.Matte.10bit", "OPEN · 10bit"),
            ("8K.Widescreen.HDR10", "WIDE · 8K · HDR10"),
            ("2160p.IMAX.Enhanced.Audio.HDR10", "HDR10"),
            ("2160p.IMAX.Camera.HDR10", "HDR10"),
            ("2160p.1.90:1.HDR10", "HDR10"),
            ("2160p.IMAX.Widescreen.HDR10", "HDR10"),
        ):
            with self.subTest(name=name):
                item = {"title": "Film.2026." + name, "size": 4 * 1024**3}
                self.assertEqual(self._specification_row(item), "① 4GB · " + expected)
                framing = expected.split(" · ")[0]
                if framing in {"IMAX", "OPEN", "WIDE"}:
                    preview = release_confirmation("p", "r", item, "/电影")["text"]
                    self.assertIn(f"4GB · {framing} · ", preview)
        self.assertIn("4GB · IMAX", self._specification_row({
            "title": "Film.2026.2160p", "fileName": "Film.2026.IMAX.DTS-HD.MA.5.1.mkv",
            "size": 4 * 1024**3,
        }))

    def test_fallback_can_refine_audio_families_without_replacing_siblings(self):
        for title, fuller, expected in (
            ("AAC", "HE-AAC2.0", "2.0有损"),
            ("DTS", "DTS-HD.MA.5.1", "5.1无损"),
            ("DTS-HD", "DTS-HD.HRA.7.1", "7.1高码"),
            ("DTS-HD.MA", "DTS-HD.HRA.7.1", "无损"),
        ):
            with self.subTest(title=title, fuller=fuller):
                self.assertEqual(self._specification_row({
                    "title": "Movie.1080p." + title,
                    "sort_title": "Movie.1080p." + fuller,
                }), "① 大小未知 · " + expected)

    def test_fallback_keeps_explicitly_separate_core_and_subtype_tracks(self):
        title = "Movie.1080p.DTS-HD.MA.7.1.DTS.5.1"
        for evidence in ({}, {"sort_title": title}):
            with self.subTest(evidence=evidence):
                self.assertEqual(self._specification_row({
                    "title": title, **evidence,
                }), "① 大小未知 · 7.1无损")

    def test_report_hides_title_and_score_and_merges_identical_release_sources(self):
        mirrored = [{
            "title": (
                "Constantine 2005 REMASTERED 1080p "
                "BluRay HEVC x265 AC3 5.1 BONE"
            ),
            "scope_label": "电影",
            "score": 10568 - index,
            "score_details": [],
            "seeders": 302 - index,
            "size": 2 * 1024 ** 3,
            "magnet_url": (
                "magnet:?xt=urn:btih:"
                f"{index + 1:040x}"
            ),
        } for index in range(3)]
        distinct = {
            "title": (
                "Constantine.2005.2160p.UHD.BluRay.Remux."
                "HEVC.TrueHD.Atmos.7.1-HexDrift"
            ),
            "scope_label": "电影",
            "score": 3057,
            "score_details": [],
            "seeders": 4,
            "size": 57 * 1024 ** 3,
            "magnet_url": "magnet:?xt=urn:btih:" + "a" * 40,
        }
        ranked = mirrored + [distinct]

        text = format_release_report(
            "康斯坦丁 (2005)",
            ReleaseGateResult(
                raw_count=4,
                eligible=tuple(ranked),
                rejection_counts={},
                classifications=(),
            ),
            ranked,
            {
                "enabled_indexers": ["A", "B", "C"],
                "down_indexers": [],
                "completed_indexers": 3,
                "total_indexers": 3,
                "error": "",
                "final": True,
            },
        )
        keyboard = release_keyboard("plan", ranked)

        self.assertEqual(text.splitlines(), [
            "康斯坦丁 (2005) · 已查 3/3 站点", "", "💿 蓝光重封", "① 57GB · 7.1无损",
        ])
        self.assertNotIn("10568", text)
        self.assertEqual([len(row) for row in keyboard], [2, 1, 1])
        self.assertEqual([button["text"] for button in keyboard[0]], ["✓ 2160p", "1080p"])
        second = format_release_report("康斯坦丁 (2005)", None, ranked, {}, page="1080p")
        self.assertEqual(second.splitlines()[2:], ["💿 蓝光压制", "① 2GB · 5.1有损"])
        selected = release_keyboard("plan", ranked, page="1080p")[1][0]
        self.assertEqual(selected["callback_data"], f"search:release:plan:{stable_release_id(mirrored[0])}")

    def test_specifications_collapse_video_and_audio_aliases_by_dimension(self):
        item = {
            "title": (
                "Movie.2026.2160p.DV.DoVi.DV.HDR.HDR10+."
                "DDP.EAC3.Atmos.7.1.x265-GROUP"
            ),
            "scope_label": "电影",
            "score": 9999,
            "score_details": [
                {"kind": "keyword", "label": "2160p", "score": 35},
                {"kind": "keyword", "label": "HEVC", "score": 18},
                {"kind": "keyword", "label": "x265", "score": 18},
                {"kind": "keyword", "label": "Atmos", "score": 16},
            ],
            "seeders": 8,
            "size": 18 * 1024 ** 3,
            "magnet_url": "magnet:?xt=urn:btih:" + "b" * 40,
        }

        text = format_release_report(
            "Movie",
            ReleaseGateResult(
                raw_count=1,
                eligible=(item,),
                rejection_counts={},
                classifications=(),
            ),
            [item],
            {
                "enabled_indexers": ["A"],
                "down_indexers": [],
                "completed_indexers": 1,
                "total_indexers": 1,
            },
        )

        row = next(line for line in text.splitlines() if line.startswith("① "))
        self.assertEqual(row, "① 18GB · DV HDR10+ · 7.1有损")
        self.assertEqual(row.count("DV"), 1)
        self.assertNotIn("HEVC", row)
        self.assertNotIn("DD+", row)
        self.assertNotIn("x265", row)
        self.assertNotIn("Atmos", row)
        self.assertIn("7.1", row)

    def test_audio_formats_keep_channel_count_and_one_quality_tier(self):
        cases = (
            ("Movie.2.0.FLAC-GROUP", "① 1GB · 分辨率未知 · 2.0无损"),
            ("Movie.5.1.DTS-GROUP", "① 1GB · 分辨率未知 · 5.1有损"),
            ("Movie.7.1.DTS-HD.MA-GROUP", "① 1GB · 分辨率未知 · 7.1无损"),
            ("Movie.7.1.DTS-HD.HRA-GROUP", "① 1GB · 分辨率未知 · 7.1高码"),
            ("Movie.7.1.DTS-HD-GROUP", "① 1GB · 分辨率未知 · 7.1高码"),
            ("Movie.7.1.TrueHD.Atmos-GROUP", "① 1GB · 分辨率未知 · 7.1无损"),
            ("Movie.5.1.AC3-GROUP", "① 1GB · 分辨率未知 · 5.1有损"),
            ("Movie.5.1.EAC3-GROUP", "① 1GB · 分辨率未知 · 5.1有损"),
            ("Movie.5.1.DD+.Atmos-GROUP", "① 1GB · 分辨率未知 · 5.1有损"),
            ("Movie.2.0.AAC-GROUP", "① 1GB · 分辨率未知 · 2.0有损"),
            (
                "Movie.1080p.WEB-DL.x264.AAC.2CH-GROUP",
                "① 1GB · 2声道有损",
            ),
            (
                "Movie.7.1.DTS-HD.MA.DTS:X-GROUP",
                "① 1GB · 分辨率未知 · 7.1无损",
            ),
            ("Movie.5.1.Auro-3D-GROUP", "① 1GB · 分辨率未知 · 5.1"),
            ("Movie.5.1.2.Atmos-GROUP", "① 1GB · 分辨率未知 · 5.1.2"),
            ("Movie.7.1.4.DTS-X-GROUP", "① 1GB · 分辨率未知 · 7.1.4"),
            ("Movie.Atmos-GROUP", "① 1GB · 分辨率未知"),
            ("Movie.FLAC-GROUP", "① 1GB · 分辨率未知 · 无损"),
            ("Movie-GROUP", "① 1GB · 分辨率未知"),
        )

        for title, expected in cases:
            with self.subTest(title=title):
                item = {
                    "title": title,
                    "scope_label": "电影",
                    "seeders": 1,
                    "size": 1024 ** 3,
                }
                text = format_release_report(
                    "Movie",
                    ReleaseGateResult(
                        raw_count=1,
                        eligible=(item,),
                        rejection_counts={},
                        classifications=(),
                    ),
                    [item],
                    {
                        "enabled_indexers": ["A"],
                        "completed_indexers": 1,
                        "total_indexers": 1,
                    },
                )

                first_result = next(line for line in text.splitlines() if line.startswith("① "))
                self.assertEqual(first_result, expected)
                for hidden_format in (
                    "DTS", "DD", "TrueHD", "AAC", "FLAC", "Atmos",
                    "Auro", "x264", "AVC",
                ):
                    self.assertNotIn(hidden_format, first_result)

    def test_keyboard_has_eight_circled_buttons_in_four_columns(self):
        ranked = [{
            "title": f"Title {index}",
            "magnet_url": (
                "magnet:?xt=urn:btih:"
                f"{index + 1:040x}"
            ),
        } for index in range(12)]
        keyboard = release_keyboard("plan", ranked)

        self.assertEqual(
            [len(row) for row in keyboard[:-1]],
            [1, 4, 4],
        )
        self.assertEqual(keyboard[1][0]["text"], "①")
        self.assertEqual(keyboard[2][3]["text"], "⑧")
        self.assertEqual(keyboard[-1][0]["text"], "退出")
        self.assertEqual(
            keyboard[1][0]["callback_data"],
            f"search:release:plan:{stable_release_id(ranked[0])}",
        )
        self.assertLessEqual(
            len(keyboard[1][0]["callback_data"].encode("utf-8")),
            64,
        )

    def test_report_uses_one_summary_line_and_compact_release_rows(self):
        gate = ReleaseGateResult(
            raw_count=18,
            eligible=tuple({"title": f"Title {index}"} for index in range(12)),
            rejection_counts={
                "identity_mismatch": 3,
                "scope_mismatch": 3,
            },
            classifications=(),
        )
        ranked = [{
            "title": f"Constantine.2005.2160p.REMUX.HEVC.Group{index}",
            "scope_label": "电影",
            "score": 128 - index,
            "score_details": [
                {"kind": "keyword", "label": "2160p", "score": 35},
                {"kind": "keyword", "label": "REMUX", "score": 24},
                {"kind": "keyword", "label": "HEVC", "score": 18},
                {"kind": "indexer", "label": "M-Team", "score": 30},
                {"kind": "seeders", "label": "46", "score": 25},
                {
                    "kind": "size",
                    "label": str(35 * 1024 ** 3),
                    "score": 15,
                },
            ],
            "indexer": "M-Team",
            "seeders": 46,
            "size": 35 * 1024 ** 3,
        } for index in range(12)]

        text = format_release_report(
            "Constantine 2005",
            gate,
            ranked,
            {
                "enabled_indexers": ["A", "B", "C"],
                "result_sources": {"A": 10},
                "down_indexers": [
                    {"source": "B", "message": "timeout"},
                    {"source": "C", "message": "server error"},
                ],
                "error": "",
                "completed_indexers": 1,
                "total_indexers": 3,
                "final": False,
            },
        )

        lines = text.splitlines()
        self.assertEqual(lines[0], "Constantine 2005 · 已查 1/3 站点 · 失败 2")
        self.assertEqual(lines[2:4], ["🎞️ 重封装", "① 35GB"])
        self.assertEqual(lines[-1], "选片源将停止搜索。")
        self.assertNotIn("活种", text)
        result_lines = [
            line for line in text.splitlines()
            if line and line[0] in "①②③④⑤⑥⑦⑧⑨⑩⑪⑫"
        ]
        self.assertEqual(len(result_lines), 8)
        for hidden_detail in (
            "128分",
            "Prowlarr",
            "门禁",
            "来源",
            "M-Team",
            "(+",
            "timeout",
            "server error",
        ):
            self.assertNotIn(hidden_detail, text)
        self.assertLessEqual(len(text), 4096)

    def test_long_titles_keep_eight_compact_rows_under_telegram_limit(self):
        ranked = [{
            "title": (
                f"Title-{index}.2160p.REMUX.HEVC.Atmos."
                + "very-long-release-name." * 40
            ),
            "scope_label": "第 1 季整季",
            "score": 100 - index,
            "score_details": [
                {"kind": "keyword", "label": "2160p", "score": 35},
                {"kind": "keyword", "label": "REMUX", "score": 24},
                {"kind": "keyword", "label": "HEVC", "score": 18},
                {"kind": "keyword", "label": "Atmos", "score": 16},
                {"kind": "indexer", "label": "M-Team", "score": 30},
                {"kind": "seeders", "label": "46", "score": 25},
                {
                    "kind": "size",
                    "label": str(35 * 1024 ** 3),
                    "score": 15,
                },
            ],
            "indexer": "M-Team",
            "seeders": 46,
            "size": 35 * 1024 ** 3,
        } for index in range(12)]
        gate = ReleaseGateResult(
            raw_count=12,
            eligible=tuple(ranked),
            rejection_counts={},
            classifications=(),
        )

        text = format_release_report(
            "A very long query",
            gate,
            ranked,
            {
                "enabled_indexers": [
                    f"Very-Long-Indexer-{index}"
                    for index in range(20)
                ],
                "result_sources": {
                    f"Very-Long-Indexer-{index}": 12
                    for index in range(20)
                },
                "down_indexers": [{
                    "source": f"Broken-Indexer-{index}",
                    "message": "FlareSolverr challenge failed " * 8,
                } for index in range(6)],
                "completed_indexers": 10,
                "total_indexers": 20,
                "final": False,
            },
        )

        self.assertLessEqual(len(text), 4096)
        self.assertEqual(
            len([
                line for line in text.splitlines()
                if line and line[0] in "①②③④⑤⑥⑦⑧⑨⑩⑪⑫"
            ]),
            8,
        )
        self.assertIn("🎞️ 重封装", text)
        self.assertNotIn("x265", text)
        self.assertNotIn("M-Team", text)
        self.assertNotIn("(+", text)
        self.assertIn("⑧ 35GB", text)

    def test_zero_eligible_report_keeps_one_short_reason_line(self):
        text = format_release_report(
            "Title S01",
            ReleaseGateResult(
                raw_count=2,
                eligible=(),
                rejection_counts={"scope_mismatch": 2},
                classifications=(),
            ),
            [],
            {
                "enabled_indexers": [],
                "result_sources": {},
                "down_indexers": [],
                "error": "status unavailable",
            },
            search_queries=["Veep S01", "Veep Season 01"],
        )

        self.assertEqual(text.splitlines(), [
            "Title S01",
            "没找到匹配片源。返回的片源不符合所选季集范围。",
        ])

    def test_empty_report_explains_only_confirmed_causes_after_all_sites_finish(self):
        for reasons, eligible, failed, expected in (
            ({"missing_download_url": 2}, (), 0, "没有下载链接"),
            ({"duplicate": 1, "year_mismatch": 1}, (), 0, "年份与所选作品不符"),
            ({"identity_mismatch": 1, "scope_mismatch": 1}, (), 0, "/pr 原文搜索"),
            ({"identity_mismatch": 2}, (), 1, "其余站点没有匹配片源"),
            ({}, ({"title": "Title.2026.CAM"},), 0, "拒绝关键词"),
            ({}, (), 2, "所有站点查询失败"),
        ):
            with self.subTest(expected=expected):
                gate = ReleaseGateResult(2, eligible, reasons, ())
                summary = {"total_indexers": 2, "down_indexers": [{"error": "private"}] * failed}
                progress = format_release_report("Title", gate, [], dict(summary, final=False))
                self.assertNotIn(expected, progress)
                final = format_release_report("Title", gate, [], dict(summary, final=True))
                self.assertIn(expected, final)
                self.assertNotIn("private", final)
                self.assertEqual(len(final.splitlines()), 2)

    def test_cut_on_unrestricted_results_and_missing_codec_in_confirmation(self):
        from telepiplex_search.release_report import ReleasePage

        item = {
            "title": "Film.2026.2160p", "sort_title": "Film.2026.Extended.2160p.x265",
            "gate_evidence": ["identity:film"],
        }
        page = ReleasePage.from_versions([item])
        self.assertIn("① 大小未知 · 加长版", page.render("p", "Film", {})["text"])
        self.assertEqual(page.render("p", "Film", {}, edition="加长版")["text"].count("加长版"), 1)
        self.assertIn("4K · HEVC", release_confirmation("p", "r", item, "/电影")["text"])
        conflict = dict(item, fileName="Film.2026.Theatrical.2160p")
        self.assertNotIn("加长版", self._specification_row(conflict))
        self.assertNotIn("院线版", self._specification_row(conflict))

    def test_empty_progress_is_distinct_from_failure_and_no_match(self):
        from telepiplex_search.release_report import format_release_report

        for final, failed, expected in (
            (False, 0, "已查 1/2 站点"),
            (True, 2, "所有站点查询失败"),
            (True, 0, "没找到匹配"),
        ):
            with self.subTest(final=final, failed=failed):
                text = format_release_report("Title", None, [], {
                    "final": final, "total_indexers": 2, "completed_indexers": 2 if final else 1,
                    "down_indexers": [{"name": str(n)} for n in range(failed)],
                })
                self.assertIn(expected, text)
                self.assertEqual("/pr" in text, final and not failed)

    def test_compact_rows_cover_movie_season_episode_and_unknown_specs(self):
        for query, title, scope, size, header, expected in (
            ("Constantine 2005", "Constantine.2005.2160p", "电影", 1.4,
             "Constantine 2005 · 已查 2/2 站点", ["❔ 来源未明", "① 1.4GB"]),
            ("The Glory", "The.Glory.S02.1080p.WEB-DL.Atmos", "第 2 季整季", 10.6,
             "The Glory · 已查 2/2 站点 · 第2季整季", ["🌐 流媒体", "① 10.6GB"]),
            ("The Glory", "The.Glory.S01E02", "S01E02", 0,
             "The Glory · 已查 2/2 站点 · S01E02", ["❔ 来源未明", "① 大小未知 · 分辨率未知"]),
        ):
            with self.subTest(title=title):
                item = {"title": title, "scope_label": scope, "size": int(size * 1024**3)}
                text = format_release_report(query, None, [item], {"total_indexers": 2})
                self.assertEqual(text.splitlines(), [header, "", *expected])


if __name__ == "__main__":
    unittest.main()
