"""Conservative ASS candidate scanning and evidence-bound, in-memory rewriting."""

from __future__ import annotations

import codecs
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_HALF_UP
from functools import lru_cache
import hashlib
from pathlib import Path
import re
import unicodedata


STYLE_VERSION = "1"
RULES_VERSION = "1"
_STYLE_FIELDS = frozenset(
    "name fontname fontsize primarycolour secondarycolour outlinecolour backcolour "
    "bold italic underline strikeout scalex scaley spacing angle borderstyle outline "
    "shadow alignment marginl marginr marginv encoding".split()
)
_EVENT_FIELDS = frozenset("layer start end style name marginl marginr marginv effect text".split())
_FORMAT_SECTIONS = {"[v4+ styles]": _STYLE_FIELDS, "[events]": _EVENT_FIELDS}
_REQUIRED_SECTIONS = {"[script info]", *_FORMAT_SECTIONS}
_HEADER_KEYS = {
    "scripttype", "playresx", "playresy", "layoutresx", "layoutresy", "scaledborderandshadow",
}
_CLOCK = re.compile(r"([0-9]{1,3}):([0-5][0-9]):([0-5][0-9])\.([0-9]{2})")
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\U00020000-\U0002fa1f]")
_FOREIGN_SCRIPT = re.compile(r"[\u3041-\u30ff\u0400-\u052f\u0600-\u06ff\uac00-\ud7af]")
_CREDIT = re.compile(
    r"(?:字幕\s*(?:by\b|组|組)|(?:原作|编剧|編劇|导演|導演|配音|校对|校對|翻译|翻譯)\s*[:：/／]"
    r"|(?:原作|编剧|編劇|导演|導演|配音)\s{2,}\S|(?:written|directed|subtitles?|translated)\s+by\b)",
    re.IGNORECASE,
)
_BILINGUAL_ROLES = ("dialogue_bilingual", "lyrics_bilingual")
_SINGLE_ROLES = {
    "han": ("dialogue_zh", "lyrics_zh", "note_zh", "title_zh"),
    "foreign": ("dialogue_foreign", "lyrics_foreign"),
}
_BREAK = r"\N"
_RESET = r"\r"
_NUMERIC_FIELDS = ("marginl", "marginr", "marginv")


class _Undetermined(ValueError):
    """A file can't safely participate in the supported rewrite subset."""


@dataclass
class _Event:
    row: int
    prefix: str
    values: dict[str, str]
    ending: str
    interval: tuple[int, int]
    reasons: list[str] = field(default_factory=list)

    @property
    def id(self) -> int:
        return self.row + 1

    @property
    def text(self) -> str:
        return self.values["text"]

    def evidence_context(self) -> dict:
        return {
            "id": self.id,
            "text": self.text,
            "style": self.values["style"].strip(),
            "start": self.values["start"].strip(),
            "end": self.values["end"].strip(),
            "layer": self.values["layer"].strip(),
            "effect": self.values["effect"].strip(),
            "protected_reasons": list(self.reasons),
        }


@dataclass
class _Document:
    lines: list[str]
    codec: str
    bom: bytes
    events: list[_Event] = field(default_factory=list)
    headers: dict[str, str] = field(default_factory=dict)
    event_fields: tuple[str, ...] = ()
    style_fields: tuple[str, ...] = ()
    style_format_row: int = -1
    styles: set[str] = field(default_factory=set)
    diagnostics: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class _Scale:
    sx: Decimal
    sy: Decimal
    bx: Decimal
    by: Decimal


@dataclass(frozen=True)
class _Candidate:
    events: tuple[_Event, ...]
    roles: tuple[str, ...]
    han_span: str
    foreign_span: str = ""
    boundary: int | None = None

    def as_dict(self) -> dict:
        item = {"event_ids": [event.id for event in self.events], "roles": list(self.roles)}
        if self.boundary is not None:
            item["language_boundaries"] = [self.boundary]
        return item


def _decode(source: bytes, source_encoding: str | None) -> tuple[str, str, bytes]:
    if source.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE)):
        raise _Undetermined("unsupported_encoding")
    bom, codec = next(
        (bom, codec)
        for bom, codec in (
            (codecs.BOM_UTF8, "utf-8"),
            (codecs.BOM_UTF16_LE, "utf-16-le"),
            (codecs.BOM_UTF16_BE, "utf-16-be"),
            (b"", "utf-8"),
        )
        if source.startswith(bom)
    )
    if source_encoding is not None:
        if not isinstance(source_encoding, str) or source_encoding.casefold() not in {"gb18030", "big5"}:
            raise _Undetermined("unsupported_explicit_encoding")
        if bom:
            raise _Undetermined("source_encoding_conflicts_with_bom")
        if not source.isascii():
            try:
                source.decode("utf-8", errors="strict")
            except UnicodeError:
                pass
            else:
                raise _Undetermined("source_encoding_conflicts_with_utf8")
        codec = source_encoding.casefold()
    try:
        text = source[len(bom):].decode(codec, errors="strict")
        if text.encode(codec, errors="strict") != source[len(bom):]:
            raise _Undetermined("source_encoding_does_not_round_trip")
    except UnicodeError as error:
        raise _Undetermined("unsupported_or_invalid_encoding") from error
    if "\0" in text:
        raise _Undetermined("nul_in_source")
    return text, codec, bom

def _milliseconds(value: str) -> int:
    match = _CLOCK.fullmatch(value.strip())
    if match is None:
        raise _Undetermined("invalid_ass_timing")
    hours, minutes, seconds, centiseconds = map(int, match.groups())
    return ((hours * 60 + minutes) * 60 + seconds) * 1000 + centiseconds * 10


def _field_names(value: str) -> tuple[str, ...]:
    names = (part.strip().casefold() for part in value.split(","))
    return tuple("name" if part == "actor" else part for part in names)


def _values(fields: tuple[str, ...], value: str) -> dict[str, str]:
    parts = value.split(",", maxsplit=len(fields) - 1) if fields[-1] == "text" else value.split(",")
    if len(parts) != len(fields):
        raise _Undetermined("invalid_ass_field_count")
    return dict(zip(fields, parts))


def _event(row: int, line: str, fields: tuple[str, ...]) -> _Event:
    text = line.rstrip("\r\n")
    prefix = re.match(r"^\s*dialogue\s*:\s*", text, flags=re.I).group()
    values = _values(fields, text[len(prefix):])
    interval = (_milliseconds(values["start"]), _milliseconds(values["end"]))
    reasons = []
    if interval[0] >= interval[1]:
        reasons.append("non_rendering_interval")
    if not values["text"].strip():
        reasons.append("blank_text")
    if values["effect"].strip() or any(mark in values["text"] for mark in ("{", "}", r"\n")):
        reasons.append("source_override_or_effect")
    if _CREDIT.search(values["text"]):
        reasons.append("credit_or_attribution_candidate")
    if any(not re.fullmatch(r"0+", values[key].strip()) for key in _NUMERIC_FIELDS):
        reasons.append("explicit_or_invalid_event_margin")
    if not re.fullmatch(r"[0-9]+", values["layer"].strip()):
        reasons.append("unknown_event_layer")
    if values["style"].strip().casefold().startswith("tp_"):
        reasons.append("previous_generated_style")
    return _Event(row, prefix, values, line[len(text):], interval, reasons)


def _parse(source: bytes, source_encoding: str | None = None) -> _Document:
    text, codec, bom = _decode(source, source_encoding)
    # ASS rows use only CR/LF. Unicode line and paragraph separators are text.
    pieces = re.split(r"(\r\n|\r|\n)", text)
    lines = [pieces[i] + (pieces[i + 1] if i + 1 < len(pieces) else "") for i in range(0, len(pieces), 2)]
    document = _Document(lines, codec, bom)
    seen_sections = set()
    section = ""
    try:
        for row, line in enumerate(lines):
            stripped = line.strip()
            if not stripped or stripped.startswith(";"):
                continue
            if stripped.startswith("[") and stripped.endswith("]"):
                section = stripped.casefold()
                if section in seen_sections and section in _REQUIRED_SECTIONS:
                    raise _Undetermined("duplicate_ass_section")
                seen_sections.add(section)
                continue
            key, _, value = line.partition(":")
            key = key.strip().casefold()
            if section == "[script info]" and key in _HEADER_KEYS:
                if key in document.headers:
                    raise _Undetermined("duplicate_ass_header")
                document.headers[key] = value.strip()
                continue
            if section not in _FORMAT_SECTIONS:
                continue
            if key == "format":
                fields = _field_names(value)
                expected = _FORMAT_SECTIONS[section]
                if len(fields) != len(expected) or set(fields) != expected:
                    raise _Undetermined("unsupported_ass_format")
                if section == "[v4+ styles]" and document.style_format_row < 0:
                    document.style_fields = fields
                    document.style_format_row = row
                elif section == "[events]" and fields[-1] == "text" and not document.event_fields:
                    document.event_fields = fields
                else:
                    raise _Undetermined("duplicate_or_unsupported_ass_format")
            elif section == "[v4+ styles]" and key == "style" and document.style_fields:
                fields = _values(document.style_fields, value.strip())
                name = fields["name"].strip().casefold()
                if not name or name in document.styles:
                    raise _Undetermined("ambiguous_source_style")
                document.styles.add(name)
            elif section == "[events]" and key == "dialogue" and document.event_fields:
                document.events.append(_event(row, line, document.event_fields))
            elif section == "[events]" and key == "comment":
                continue
            else:
                raise _Undetermined("unsupported_ass_record")
        if (
            seen_sections.intersection(_REQUIRED_SECTIONS) != _REQUIRED_SECTIONS
            or document.headers.get("scripttype", "").casefold() != "v4.00+"
            or not document.styles
            or not document.event_fields
        ):
            raise _Undetermined("unsupported_ass_structure")
    except _Undetermined as error:
        document.diagnostics.append(str(error))
    for event in document.events:
        if event.values["style"].strip().lstrip("*").casefold() not in document.styles:
            event.reasons.append("unresolved_style")
    return document


def _dimensions(values: tuple[object, object]) -> tuple[int, int] | None:
    if any(not re.fullmatch(r"[0-9]{1,5}", str(value)) for value in values):
        return None
    x, y = (int(str(value)) for value in values)
    return (x, y) if x and y else None


def _scale(document: _Document, layout_res: tuple[int, int] | None) -> _Scale:
    headers = document.headers
    play_res = _dimensions((headers.get("playresx"), headers.get("playresy")))
    if play_res is None:
        raise _Undetermined("unknown_source_playres")
    sbs = headers.get("scaledborderandshadow", "").casefold()
    if sbs not in {"yes", "no"}:
        raise _Undetermined("unknown_source_border_scaling")
    has_layout = "layoutresx" in headers or "layoutresy" in headers
    header_res = _dimensions((headers.get("layoutresx"), headers.get("layoutresy")))
    if has_layout and header_res is None:
        raise _Undetermined("invalid_source_layoutres")
    if layout_res is not None and (
        not isinstance(layout_res, (tuple, list)) or len(layout_res) != 2 or not _dimensions(tuple(layout_res))
    ):
        raise _Undetermined("invalid_effective_layoutres")
    provided_res = _dimensions(tuple(layout_res)) if layout_res is not None else None
    if header_res and provided_res and header_res != provided_res:
        raise _Undetermined("conflicting_effective_layoutres")
    border_res = play_res if sbs == "yes" else header_res or provided_res
    if border_res is None:
        raise _Undetermined("unknown_effective_layoutres")
    return _Scale(
        Decimal(play_res[0]) / 1920,
        Decimal(play_res[1]) / 1080,
        Decimal(border_res[0]) / 1920,
        Decimal(border_res[1]) / 1080,
    )


def _script(text: str) -> str | None:
    visible = text.replace(_BREAK, "").replace(r"\h", " ")
    han = _HAN.search(visible)
    if _FOREIGN_SCRIPT.search(visible):
        return "foreign"
    latin = any("LATIN" in unicodedata.name(character, "") for character in visible)
    if bool(han) == latin:
        return None
    return "han" if han else "foreign"


def _bilingual(candidate: _Event) -> _Candidate | None:
    parts = candidate.text.split(_BREAK)
    scripts = [_script(part) for part in parts]
    if None in scripts or len(set(scripts)) != 2:
        return None
    boundary = next(index for index, script in enumerate(scripts) if script != scripts[0])
    if len(set(scripts[boundary:])) != 1:
        return None
    spans = (_BREAK.join(parts[:boundary]), _BREAK.join(parts[boundary:]))
    han_span, foreign_span = spans if scripts[0] == "han" else spans[::-1]
    return _Candidate((candidate,), _BILINGUAL_ROLES, han_span, foreign_span, boundary)


def _pair(events: list[_Event]) -> _Candidate | None:
    first, second = events
    if any(event.reasons for event in events):
        return None
    if any(first.values[key] != second.values[key] for key in _EVENT_FIELDS - {"style", "text"}):
        return None
    scripts = tuple(_script(event.text) for event in events)
    if set(scripts) != {"han", "foreign"}:
        return None
    han, foreign = (first, second) if scripts[0] == "han" else (second, first)
    return _Candidate((first, second), _BILINGUAL_ROLES, han.text, foreign.text)


def _candidates(document: _Document) -> list[_Candidate]:
    groups = defaultdict(list)
    for event in document.events:
        if event.interval[0] < event.interval[1]:
            groups[event.interval].append(event)
    intervals = sorted(groups)
    blocked = set()
    greatest_end = -1
    longest = None
    for interval in intervals:
        if interval[0] < greatest_end:
            blocked.add(interval)
            blocked.add(longest)
        if interval[1] > greatest_end:
            greatest_end = interval[1]
            longest = interval
    candidates = []
    for interval, group in groups.items():
        if interval in blocked:
            for event in group:
                event.reasons.append("source_events_overlap_different_intervals")
            continue
        if len(group) == 2:
            paired = _pair(group)
            if paired:
                candidates.append(paired)
            else:
                for event in group:
                    event.reasons.append("unsafe_same_interval_group")
        elif len(group) == 1 and not group[0].reasons:
            event = group[0]
            bilingual = _bilingual(event)
            if bilingual:
                candidates.append(bilingual)
            elif roles := _SINGLE_ROLES.get(_script(event.text)):
                candidates.append(_Candidate((event,), roles, event.text))
            else:
                event.reasons.append("ambiguous_language_spans")
        elif len(group) > 2:
            for event in group:
                event.reasons.append("ambiguous_same_interval_group")
    return candidates


def _inspect(source: bytes, layout_res: tuple[int, int] | None, source_encoding: str | None):
    try:
        document = _parse(source, source_encoding)
    except _Undetermined as error:
        document = _Document([], "", b"", diagnostics=[str(error)])
    candidates = []
    scale = None
    if not document.diagnostics:
        try:
            scale = _scale(document, layout_res)
        except _Undetermined as error:
            document.diagnostics.append(str(error))
    if scale is not None:
        candidates = _candidates(document)
    metadata = {
        "source_sha256": hashlib.sha256(source).hexdigest(),
        "style_version": STYLE_VERSION,
        "rules_version": RULES_VERSION,
        "template_sha256": hashlib.sha256(_template_bytes()).hexdigest(),
        "encoding": document.codec,
        "playres": [document.headers.get("playresx"), document.headers.get("playresy")],
        "events": [event.evidence_context() for event in document.events],
        "candidates": [candidate.as_dict() for candidate in candidates],
        "diagnostics": list(document.diagnostics),
    }
    return document, scale, candidates, metadata


def inspect_ass(
    source: bytes, *, layout_res: tuple[int, int] | None = None, source_encoding: str | None = None,
) -> dict:
    """Return read-only structural candidates and original event context."""
    return _inspect(source, layout_res, source_encoding)[3]


@lru_cache(maxsize=1)
def _template_bytes() -> bytes:
    return Path(__file__).with_name("template.ass").read_bytes()


@lru_cache(maxsize=1)
def _template() -> dict[str, dict[str, str]]:
    lines = _template_bytes().decode("utf-8").splitlines()
    section = lines.index("[V4+ Styles]")
    fields = _field_names(lines[section + 1].partition(":")[2])
    styles = [_values(fields, line.partition(":")[2].strip()) for line in lines if line.startswith("Style:")]
    return {style["name"]: style for style in styles}


def _number(value: Decimal) -> str:
    rendered = format(value.quantize(Decimal(".000001"), rounding=ROUND_HALF_UP), "f")
    return rendered.rstrip("0").rstrip(".") if "." in rendered else rendered


def _scaled_style(base: dict[str, str], name: str, scale: _Scale) -> tuple[dict[str, str], str]:
    style = {**base, "name": name}
    multipliers = {
        "fontsize": scale.sy, "spacing": scale.sx,
        "marginl": scale.sx, "marginr": scale.sx, "marginv": scale.sy,
    }
    for field_name, factor in multipliers.items():
        scaled = Decimal(style[field_name]) * factor
        style[field_name] = (
            str(scaled.quantize(Decimal(1), rounding=ROUND_HALF_UP))
            if field_name in _NUMERIC_FIELDS else _number(scaled)
        )
    if scale.bx == scale.by:
        for field_name in ("outline", "shadow"):
            style[field_name] = _number(Decimal(style[field_name]) * scale.bx)
        return style, ""
    border = Decimal(style["outline"])
    shadow = Decimal(style["shadow"])
    style["outline"] = style["shadow"] = "0"
    overrides = (
        rf"\xbord{_number(border * scale.bx)}\ybord{_number(border * scale.by)}"
        rf"\xshad{_number(shadow * scale.bx)}\yshad{_number(shadow * scale.by)}"
    )
    return style, overrides


def _style_variants(document: _Document, roles: set[str], scale: _Scale) -> dict[str, tuple[dict, str]]:
    used = document.styles.copy()
    # An undefined named reset or style reference could become effective after
    # a style is added, including in a row the rewrite never touches.
    raw = "".join(document.lines).casefold()
    result = {}
    for template_name in sorted(roles):
        suffix = 1
        name = template_name
        while name.casefold() in raw or name.casefold() in used:
            suffix += 1
            name = f"{template_name}_{suffix}"
        used.add(name.casefold())
        result[template_name] = _scaled_style(_template()[template_name], name, scale)
    return result


def _selected_styles(role: str) -> tuple[str, ...]:
    if role == "dialogue_bilingual":
        return ("TP_dialogue_zh", "TP_dialogue_foreign")
    if role == "lyrics_bilingual":
        return ("TP_lyrics_zh", "TP_lyrics_foreign_bilingual")
    return ("TP_" + role,)


def _accepted_choices(candidates: list[_Candidate], decisions: list[dict], diagnostics: list[str]):
    if not isinstance(decisions, list):
        diagnostics.append("invalid_event_decisions")
        return []
    index = {tuple(event.id for event in candidate.events): candidate for candidate in candidates}
    approved = {}
    duplicates = set()
    for decision in decisions:
        if not isinstance(decision, dict):
            diagnostics.append("invalid_event_decision")
            continue
        ids = decision.get("event_ids")
        if not isinstance(ids, list) or not ids or any(type(value) is not int for value in ids):
            diagnostics.append("invalid_event_decision")
            continue
        ordered_ids = tuple(ids)
        candidate = index.get(ordered_ids)
        role = decision.get("role")
        evidence = decision.get("evidence")
        boundary = decision.get("language_boundary")
        if (
            candidate is None or role not in candidate.roles
            or not isinstance(evidence, str) or not evidence.strip()
            or boundary != candidate.boundary or (boundary is not None and type(boundary) is not int)
            or decision.keys() - {"event_ids", "role", "evidence", "language_boundary"}
        ):
            diagnostics.append(f"unapproved_candidate:{','.join(map(str, ordered_ids))}")
            continue
        if ordered_ids in approved:
            duplicates.add(ordered_ids)
        approved[ordered_ids] = (candidate, role, evidence)
    for ids in sorted(duplicates):
        del approved[ids]
        diagnostics.append(f"duplicate_event_decision:{','.join(map(str, ids))}")
    return [approved[ids] for ids in sorted(approved)]


def _rewrite(
    candidate: _Candidate,
    role: str,
    styles: dict[str, tuple[dict, str]],
    fields: tuple[str, ...],
    scale: _Scale,
) -> str:
    first, *second = _selected_styles(role)
    style, overrides = styles[first]
    initial = "{" + overrides + "}" if overrides else ""
    text = initial + candidate.han_span
    if second:
        foreign_style, foreign_overrides = styles[second[0]]
        gap = _number(8 * scale.sy)
        text += (
            _BREAK + "{\\fs" + gap + "}" + _BREAK
            + "{" + _RESET + foreign_style["name"] + foreign_overrides + "}" + candidate.foreign_span
        )
    original = candidate.events[0]
    values = {**original.values, "style": style["name"], "text": text}
    return original.prefix + ",".join(values[key] for key in fields) + original.ending


def _verify_changes(
    original: _Document,
    rendered: _Document,
    approved: list,
    changes: list[dict],
) -> bool:
    if rendered.diagnostics or original.headers != rendered.headers:
        return False
    by_source_row = {candidate.events[0].row: (candidate, change)
                     for (candidate, _, _), change in zip(approved, changes, strict=True)}
    skipped = {event.row for candidate, _, _ in approved for event in candidate.events[1:]}
    survivors = [event for event in original.events if event.row not in skipped]
    if len(survivors) != len(rendered.events):
        return False
    for old, new in zip(survivors, rendered.events, strict=True):
        selected = by_source_row.get(old.row)
        if selected is None:
            if original.lines[old.row] != rendered.lines[new.row]:
                return False
            continue
        candidate, change = selected
        if any(old.values[key] != new.values[key] for key in _EVENT_FIELDS - {"style", "text"}):
            return False
        visible = re.sub(r"\{[^{}]*\}", "", new.text)
        expected = candidate.han_span
        if candidate.foreign_span:
            expected += _BREAK + _BREAK + candidate.foreign_span
        if visible != expected or new.values["style"] != change["style_names"][0]:
            return False
        change["output_event_id"] = new.id
    return True


def process_ass(
    source: bytes, decisions: list[dict], *,
    layout_res: tuple[int, int] | None = None, source_encoding: str | None = None,
) -> tuple[bytes, dict]:
    """Generate a subtitle candidate entirely in memory. The input is never modified."""
    document, scale, candidates, scan = _inspect(source, layout_res, source_encoding)
    report = {**scan, "output_sha256": scan["source_sha256"], "changes": [], "status": "unchanged"}
    approved = _accepted_choices(candidates, decisions, report["diagnostics"])
    if not approved or scale is None:
        needs_review = not candidates and any(
            "previous_generated_style" not in event.reasons for event in document.events
        )
        if report["diagnostics"] or needs_review:
            report["status"] = "review"
        return source, report
    styles = _style_variants(
        document, {style for _, role, _ in approved for style in _selected_styles(role)}, scale,
    )
    replacements = {}
    for candidate, role, evidence in approved:
        first, *others = candidate.events
        replacements[first.row] = _rewrite(candidate, role, styles, document.event_fields, scale)
        for event in others:
            replacements[event.row] = ""
        report["changes"].append({
            "event_ids": [event.id for event in candidate.events], "role": role, "evidence": evidence,
            "language_boundary": candidate.boundary,
            "style_names": [styles[name][0]["name"] for name in _selected_styles(role)],
        })
    style_row = document.style_format_row
    style_newline = document.lines[style_row][len(document.lines[style_row].rstrip("\r\n")):]
    appended = "".join(
        "Style: " + ",".join(value[key] for key in document.style_fields) + style_newline
        for value, _ in styles.values()
    )
    text = "".join(
        line + appended if index == style_row else replacements.get(index, line)
        for index, line in enumerate(document.lines)
    )
    output = document.bom + text.encode(document.codec, errors="strict")
    reparsed = _parse(output, source_encoding)
    if not _verify_changes(document, reparsed, approved, report["changes"]):
        report["diagnostics"].append("output_reparse_failed")
        report["changes"].clear()
        report["status"] = "review"
        return source, report
    report["status"] = "changed"
    report["output_sha256"] = hashlib.sha256(output).hexdigest()
    return output, report
