"""Media formats recognized across file inventory, cleanup and captions."""

VIDEO_EXTENSIONS = frozenset({
    ".avi", ".flv", ".m2ts", ".m4v", ".mkv", ".mov", ".mp4", ".ts", ".webm", ".wmv",
})
TEXT_SUBTITLES = frozenset({".srt", ".ass", ".ssa"})
SUBTITLE_EXTENSIONS = TEXT_SUBTITLES | {".sup", ".vtt"}
