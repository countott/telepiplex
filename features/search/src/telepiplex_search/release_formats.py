"""Search keeps its original imports while sharing the parser with Download."""

from telepiplex_plugin_sdk.release_formats import (
    AUDIO_CODEC_PARENTS,
    FORMAT_RULES,
    FORMAT_TOPOLOGY,
    FormatRule,
    SOURCE_LABELS,
    ReleaseSpecs,
    merge_release_specs,
    normalize_release_text,
    parse_release_specs,
    release_source_profile,
)

__all__ = (
    "AUDIO_CODEC_PARENTS", "FORMAT_RULES", "FORMAT_TOPOLOGY", "FormatRule",
    "ReleaseSpecs", "SOURCE_LABELS", "merge_release_specs", "normalize_release_text",
    "parse_release_specs", "release_source_profile",
)
