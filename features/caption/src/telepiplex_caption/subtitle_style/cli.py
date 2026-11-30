"""Inspect, propose and render ASS changes without replacing source files."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

from .ai import classify
from .core import inspect_ass, process_ass


def _layout(value: str) -> tuple[int, int]:
    width, separator, height = value.lower().partition("x")
    if not separator or not width.isdecimal() or not height.isdecimal():
        raise argparse.ArgumentTypeError("layout must be WIDTHxHEIGHT")
    size = int(width), int(height)
    if min(size) < 1:
        raise argparse.ArgumentTypeError("layout dimensions must be positive")
    return size


def _approval(source: bytes, path: Path) -> tuple[dict, tuple[int, int] | None]:
    approved = json.loads(path.read_text(encoding="utf-8"))
    digest = hashlib.sha256(source).hexdigest()
    if not isinstance(approved, dict) or approved.get("source_sha256") != digest:
        raise ValueError("decision file source hash does not match the original ASS")
    decisions = approved.get("decisions")
    if not isinstance(decisions, list) or not all(isinstance(item, dict) for item in decisions):
        raise ValueError("decision file must contain a decisions array of objects")
    if approved.get("source_encoding") not in (None, "gb18030", "big5"):
        raise ValueError("decision file source_encoding is unsupported")
    layout = approved.get("layout_res")
    if layout is None:
        return approved, None
    if not isinstance(layout, list) or len(layout) != 2 or any(type(n) is not int or n < 1 for n in layout):
        raise ValueError("decision file layout_res must contain two positive integers")
    return approved, (layout[0], layout[1])


def _write_preview(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = NamedTemporaryFile(dir=path.parent, delete=False)
    temporary = Path(staged.name)
    try:
        with staged:
            staged.write(data)
            staged.flush()
            os.fsync(staged.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            if path.is_symlink() or not path.is_file() or path.read_bytes() != data:
                raise ValueError("preview target exists with different content") from None
    finally:
        temporary.unlink()


def _render(source_path: Path, decision_path: Path, output_path: Path) -> dict:
    if output_path.resolve() == source_path.resolve():
        raise ValueError("preview output must differ from the source ASS")
    source = source_path.read_bytes()
    approved, layout = _approval(source, decision_path)
    output, report = process_ass(
        source, approved["decisions"], layout_res=layout, source_encoding=approved.get("source_encoding"),
    )
    for field in ("rules_version", "template_sha256"):
        if field not in approved or report.get(field) != approved[field]:
            raise ValueError(f"decision file {field} does not match the current rules")
    if output != source and report.get("status") == "changed":
        _write_preview(output_path, output)
        return {**report, "preview": str(output_path)}
    return report


def _batch(args: argparse.Namespace) -> tuple[dict, int]:
    if not args.source.is_dir():
        raise ValueError("batch source must be a directory")
    root = args.source.resolve()
    output = args.output_dir.resolve()
    if output.is_relative_to(root):
        raise ValueError("batch output must be outside the source directory")
    approvals = args.decisions_dir.resolve()
    if not approvals.is_dir():
        raise ValueError("decisions directory does not exist")

    files = []
    for source in sorted(root.rglob("*")):
        if source.suffix.lower() != ".ass" or source.is_symlink() or not source.is_file():
            continue
        relative = source.relative_to(root)
        if any(component.startswith(".") for component in relative.parts):
            continue
        decision = approvals / relative.with_name(relative.name + ".json")
        destination = output / relative
        if not destination.resolve().is_relative_to(output):
            files.append({"file": str(relative), "status": "error", "reason": "preview path escapes output"})
        elif not decision.is_file():
            files.append({"file": str(relative), "status": "review", "reason": "decision file missing"})
        else:
            try:
                report = _render(source, decision, destination)
            except (OSError, ValueError) as exc:
                report = {"status": "error", "reason": str(exc)}
            files.append({"file": str(relative), **report})

    return {"files": files}, int(any(item["status"] == "error" for item in files))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for command, help_text in (
        ("inspect", "list eligible roles, events and diagnostics for an ASS"),
        ("propose", "ask a configured AI endpoint for reviewable classification decisions"),
    ):
        scan = sub.add_parser(command, help=help_text)
        scan.add_argument("source", type=Path)
        scan.add_argument("--layout", type=_layout, help="verified effective layout WIDTHxHEIGHT")
        scan.add_argument("--encoding", choices=("gb18030", "big5"), help="verified legacy source encoding")
        if command == "propose":
            scan.add_argument("--base-url", default=os.environ.get("TELEPIPLEX_SUBTITLE_AI_BASE_URL"))
            scan.add_argument("--model", default=os.environ.get("TELEPIPLEX_SUBTITLE_AI_MODEL"))
            scan.add_argument("--event", action="append", type=int, help="limit proposals to a candidate containing this event ID; repeatable")
            scan.add_argument("--timeout", type=float, default=120, help="total AI proposal timeout, in seconds")
    render = sub.add_parser("render", help="render an externally reviewed decision file to a separate ASS")
    render.add_argument("source", type=Path)
    render.add_argument("--decisions", required=True, type=Path)
    render.add_argument("--output", required=True, type=Path)
    batch = sub.add_parser("batch", help="render a directory of ASS files from reviewed decision files")
    batch.add_argument("source", type=Path)
    batch.add_argument("--decisions-dir", required=True, type=Path)
    batch.add_argument("--output-dir", required=True, type=Path)

    args = parser.parse_args(argv)
    try:
        if args.command == "render":
            result, status = _render(args.source, args.decisions, args.output), 0
        elif args.command == "batch":
            result, status = _batch(args)
        else:
            scanned = inspect_ass(
                args.source.read_bytes(), layout_res=args.layout, source_encoding=args.encoding,
            )
            result, status = scanned, 0
            if args.command == "propose":
                if not args.base_url or not args.model:
                    raise ValueError("propose requires an AI base URL and model")
                if args.event:
                    candidates = [
                        candidate for candidate in scanned["candidates"]
                        if set(candidate["event_ids"]).intersection(args.event)
                    ]
                    covered = {event_id for candidate in candidates for event_id in candidate["event_ids"]}
                    if not set(args.event).issubset(covered):
                        raise ValueError("requested event is outside the eligible candidate set")
                    scanned = {**scanned, "candidates": candidates}
                decisions = classify(
                    scanned,
                    base_url=args.base_url,
                    model=args.model,
                    api_key=os.environ.get("TELEPIPLEX_SUBTITLE_AI_API_KEY"),
                    timeout=args.timeout,
                )
                result = {
                    "source_sha256": scanned["source_sha256"],
                    "rules_version": scanned["rules_version"],
                    "template_sha256": scanned["template_sha256"],
                    "layout_res": args.layout,
                    "source_encoding": args.encoding,
                    "model": args.model,
                    "decisions": decisions,
                    "diagnostics": scanned.get("diagnostics", []),
                }
    except (OSError, ValueError) as exc:
        print(f"subtitle style: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return status
