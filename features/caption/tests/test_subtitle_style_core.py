import codecs
import hashlib

import pytest


STYLE_FORMAT = (
    "Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, "
    "BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, "
    "Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding"
)
EVENT_FORMAT = "Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text"
ORIGINAL_STYLE = (
    "Original,Arial,40,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,"
    "0,0,0,0,100,100,0,0,1,2,1,2,10,10,10,1"
)


def ass(*events, play_res="PlayResX: 1920\nPlayResY: 1080", border="yes",
        event_format=EVENT_FORMAT, codec="utf-8", end=""):
    contents = (
        f"[Script Info]\nScriptType: v4.00+\n{play_res}\n"
        f"ScaledBorderAndShadow: {border}\nTimer: 100.0000\n"
        f"[V4+ Styles]\nFormat: {STYLE_FORMAT}\nStyle: {ORIGINAL_STYLE}\n"
        f"[Events]\nFormat: {event_format}\n" + "\n".join(events) + "\n" + end
    )
    return contents.replace("\n", "\r\n").encode(codec)


def line(text, *, start="0:00:01.00", end="0:00:03.00", margin=0, name="", layer=0):
    return f"Dialogue: {layer},{start},{end},Original,{name},0,0,{margin},,{text}"


def decision(ids, role="dialogue_bilingual", **extras):
    return {"event_ids": ids, "role": role, "evidence": "Reviewed example", **extras}


def core():
    from telepiplex_caption.subtitle_style import core
    return core


def test_ass_core_is_available():
    try:
        module = core()
    except ImportError as error:
        module = None
        failure = str(error)
    assert module is not None, failure


def test_matched_pair_preserves_internal_breaks_and_protected_lines():
    protected = line(r"{\pos(50,90)}原本放在這裡", start="0:00:09.00", end="0:00:11.00")
    source = ass(line("这是一句中文字幕"), line(r"First line, please.\NSecond line."), protected)
    model = core()
    scan = model.inspect_ass(source)
    ids = [event["id"] for event in scan["events"][:2]]
    assert scan["source_sha256"] == hashlib.sha256(source).hexdigest()
    assert scan["candidates"][0]["event_ids"] == ids
    output, report = model.process_ass(source, [decision(ids)])
    assert report["status"] == "changed"
    assert report["changes"][0]["event_ids"] == ids
    assert report["output_sha256"] == hashlib.sha256(output).hexdigest()
    assert r"这是一句中文字幕\N{\fs8}\N{\rTP_dialogue_foreign}First line, please.\NSecond line.".encode() in output
    assert protected.encode() + b"\r\n" in output
    assert b"Style: " + ORIGINAL_STYLE.encode() + b"\r\n" in output
    assert output.count(b"Dialogue: ") == 2
    assert model.process_ass(output, [decision(ids)])[0] == output


def test_external_evidence_does_not_override_effects_or_mismatched_times():
    source = ass(
        line(r"{\k30}逐字效果"),
        line("English follows."),
        line("普通的中文", start="0:00:04.00", end="0:00:07.00"),
        line("English next.", start="0:00:04.01", end="0:00:07.00"),
    )
    model = core()
    scan = model.inspect_ass(source)
    ids = [event["id"] for event in scan["events"]]
    output, report = model.process_ass(source, [decision(ids[:2]), decision(ids[2:])])
    assert output == source
    assert report["status"] == "review"


def test_one_event_bilingual_preserves_bom_and_uses_scaled_two_axis_bounds():
    source = ass(
        line(r"第一行\N第二行\NFirst line.\NSecond line."),
        play_res="PlayResX: 384\nPlayResY: 288",
        codec="utf-16",
    )
    model = core()
    scan = model.inspect_ass(source)
    ids = [scan["events"][0]["id"]]
    assert scan["candidates"][0]["language_boundaries"] == [2]
    assert model.process_ass(source, [decision(ids, language_boundary=1)])[0] == source
    output, _ = model.process_ass(source, [decision(ids, language_boundary=2)])
    assert output.startswith(codecs.BOM_UTF16_LE)
    text = output.decode("utf-16")
    assert "PlayResX: 384\r\nPlayResY: 288" in text
    assert r"{\xbord0.3\ybord0.4\xshad0.25\yshad0.333333}第一行\N第二行\N" in text
    assert r"{\fs2.133333}\N{\rTP_dialogue_foreign\xbord0.3\ybord0.4\xshad0.2\yshad0.266667}" in text
    assert r"First line.\NSecond line." in text


def test_missing_canvas_and_border_reference_require_evidence():
    model = core()
    source = ass(line("纯中文字幕"), play_res="")
    ids = [model.inspect_ass(source)["events"][0]["id"]]
    assert model.process_ass(source, [decision(ids, "dialogue_zh")])[0] == source
    source = ass(line("纯中文字幕"), border="no")
    ids = [model.inspect_ass(source)["events"][0]["id"]]
    assert model.process_ass(source, [decision(ids, "dialogue_zh")])[0] == source
    output, report = model.process_ass(source, [decision(ids, "dialogue_zh")], layout_res=(1920, 1080))
    assert report["status"] == "changed"
    assert b"ScaledBorderAndShadow: no" in output


def test_nonstandard_field_order_and_attachment_are_preserved():
    old = "Dialogue: Original,0:00:01.00,0:00:03.00,0,person,0,0,0,,附带文件"
    source = ass(
        old, event_format="Style, Start, End, Layer, Actor, MarginL, MarginR, MarginV, Effect, Text",
        end="[Fonts]\nfontname: fake.ttf\n!!!\n",
    )
    model = core()
    ids = [model.inspect_ass(source)["events"][0]["id"]]
    output, report = model.process_ass(source, [decision(ids, "note_zh")])
    assert report["status"] == "changed"
    assert b"[Fonts]\r\nfontname: fake.ttf\r\n!!!\r\n" in output
    assert "Dialogue: TP_note_zh,0:00:01.00,0:00:03.00,0,person,0,0,0,,附带文件".encode() in output


@pytest.mark.parametrize("text", [r"{\fs20}局部字体", "导演：姓名", r"普通的\n软换行"])
def test_inline_or_credit_source_content_is_preserved_without_heuristic_edits(text):
    model = core()
    source = ass(line(text))
    ids = [model.inspect_ass(source)["events"][0]["id"]]
    assert model.process_ass(source, [decision(ids, "dialogue_zh")])[0] == source


@pytest.mark.parametrize("codec", ("gb18030", "big5"))
def test_legacy_sources_require_explicit_encoding_and_keep_codec(codec):
    model = core()
    source = ass(line("已確認的旁白"), codec=codec)
    without_evidence = model.inspect_ass(source)
    assert "unsupported_or_invalid_encoding" in without_evidence["diagnostics"]
    scan = model.inspect_ass(source, source_encoding=codec)
    ids = [scan["events"][0]["id"]]
    out, report = model.process_ass(source, [decision(ids, "dialogue_zh")], source_encoding=codec)
    assert report["status"] == "changed"
    assert "已確認的旁白".encode(codec) in out
    assert not out.startswith(codecs.BOM_UTF8)
    assert report["encoding"] == codec


def test_source_bom_rejects_explicit_conflicting_legacy_codec():
    model = core()
    source = ass(line("保護這個原檔"), codec="utf-16")
    scan = model.inspect_ass(source, source_encoding="gb18030")
    assert "source_encoding_conflicts_with_bom" in scan["diagnostics"]


def test_inspection_binds_rules_version_and_template_digest():
    model = core()
    scan = model.inspect_ass(ass(line("能確認的字幕")))
    assert scan["rules_version"]
    assert len(scan["template_sha256"]) == 64


def test_duplicate_or_unsupported_decisions_leave_bytes_identical():
    model = core()
    source = ass(line("確認的字幕"))
    ids = [model.inspect_ass(source)["events"][0]["id"]]
    change = decision(ids, "dialogue_zh")
    assert model.process_ass(source, [change, change])[0] == source
    assert model.process_ass(source, [{**change, "replacement_text": "擅自修改"}])[0] == source


def test_valid_bomless_unicode_cannot_be_reinterpreted_as_legacy():
    model = core()
    source = ass(line("这本来就是 Unicode"))
    scan = model.inspect_ass(source, source_encoding="gb18030")
    assert scan["diagnostics"] == ["source_encoding_conflicts_with_utf8"]


def test_report_contains_verified_source_to_output_mapping():
    model = core()
    source = ass(line("已确认的字幕"), line("Confirmed subtitle."))
    scan = model.inspect_ass(source)
    output, report = model.process_ass(source, [decision(scan["candidates"][0]["event_ids"])])
    assert report["changes"][0]["output_event_id"] == model.inspect_ass(output)["events"][0]["id"]
