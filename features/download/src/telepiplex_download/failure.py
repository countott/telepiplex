from __future__ import annotations

from dataclasses import dataclass

from telepiplex_plugin_sdk.log_sanitizer import sanitize_log_text

from .client import Open115Error
from .cleanup import DownloadCleanupError
from .bundled import SubtitleInspectionError
from .transport_capacity import TreeCapacityError
from telepiplex_plugin_sdk.storage_snapshot import SnapshotError


_AUTH_CODES = {"401", "40140125", "40140126"}
_AUTH_MARKERS = (
    "access_token",
    "refresh_token",
    "token refresh",
    "authorization",
    "auth",
    "登录",
    "授权",
)


@dataclass(frozen=True)
class DownloadFailure:
    code: str
    summary: str
    detail: str
    remedy: str
    stage: str
    provider_code: str = ""
    provider_operation: str = ""

    def user_text(self, *, deleted_count: int = 0) -> str:
        # Provider responses may contain private URLs. The operation retains the diagnostics.
        text = self.summary + self.remedy
        if deleted_count:
            text += f"\n已删除 {deleted_count} 个文件。"
        return text

    def details(self) -> dict:
        result = {
            "error_code": self.code,
            "error_message": self.detail,
            "remedy": self.remedy,
            "stopped_at": self.stage,
        }
        if self.provider_code:
            result["provider_code"] = self.provider_code
        if self.provider_operation:
            result["provider_operation"] = self.provider_operation
        return result


def classify_download_failure(exc: Exception, *, stage: str) -> DownloadFailure:
    safe_stage = str(stage or "download")
    detail = sanitize_log_text(str(exc), max_chars=500).strip()
    if not detail:
        detail = type(exc).__name__

    provider_code = ""
    provider_operation = ""
    if isinstance(exc, Open115Error):
        provider_code = sanitize_log_text(exc.code, max_chars=80).strip()
        provider_operation = sanitize_log_text(
            exc.operation, max_chars=120
        ).strip()

    if isinstance(exc, (TreeCapacityError, SnapshotError)) or provider_code == "file_tree_incomplete":
        return DownloadFailure(
            code="download_tree_capacity_exceeded" if isinstance(exc, TreeCapacityError) else "download_tree_incomplete",
            summary="文件过多，未能整理。" if isinstance(exc, TreeCapacityError) else "文件列表不完整，未能整理。",
            detail=detail,
            remedy="请分目录整理。" if isinstance(exc, TreeCapacityError) else "请在 115 核对文件后用 /rename 重扫。",
            stage=safe_stage, provider_code=provider_code,
            provider_operation=provider_operation,
        )

    normalized = f"{provider_operation} {detail}".lower()
    if isinstance(exc, SubtitleInspectionError):
        return DownloadFailure(
            code="subtitle_inspection_failed",
            summary="字幕检查失败，文件已保留。",
            detail=detail,
            remedy="请检查字幕读取权限。",
            stage=safe_stage,
        )
    if isinstance(exc, DownloadCleanupError):
        summary, remedy = {
            "no_video": ("没有符合要求的视频。", "请核对 /config 中的最小视频体积。"),
            "ambiguous": ("无法确定要保留哪个视频。", "文件已保留，请在 115 核对。"),
            "library_overlap": ("下载位置与作品目录重叠，已停止清理。", "请在 115 核对新旧文件。"),
            "changed": ("文件已变化，未删除。", "请在 115 重新核对。"),
        }.get(exc.reason, ("文件清理未完成。", "请先在 115 核对剩余文件。"))
        return DownloadFailure(
            code="download_cleanup_failed", summary=summary, detail=detail,
            remedy=remedy, stage=safe_stage,
        )

    if provider_code in _AUTH_CODES or any(
        marker in normalized for marker in _AUTH_MARKERS
    ):
        return DownloadFailure(
            code="open115_auth_failed",
            summary="115 授权已失效。",
            detail=detail,
            remedy="请用 /auth 重新授权。",
            stage=safe_stage,
            provider_code=provider_code,
            provider_operation=provider_operation,
        )

    if isinstance(exc, Open115Error) and (
        provider_operation == "create_directory"
        or "directory" in normalized
        or "folder" in normalized
        or "目录" in normalized
    ):
        return DownloadFailure(
            code="open115_directory_failed",
            summary="115 保存目录不可用。",
            detail=detail,
            remedy=(
                "请在 /config 核对目录和"
                "写入权限。"
            ),
            stage=safe_stage,
            provider_code=provider_code,
            provider_operation=provider_operation,
        )

    if isinstance(exc, Open115Error) and provider_operation == "add_offline_task":
        return DownloadFailure(
            code="open115_submit_rejected",
            summary="115 已有这项下载。" if provider_code == "10008" else "115 未接受这项离线下载。",
            detail=detail,
            remedy=(
                "请查看原任务进度。"
                if provider_code == "10008" else
                "请检查链接或更换片源。"
            ),
            stage=safe_stage,
            provider_code=provider_code,
            provider_operation=provider_operation,
        )

    if isinstance(exc, Open115Error):
        return DownloadFailure(
            code="open115_request_failed",
            summary="未能确认 115 下载状态。",
            detail=detail,
            remedy="重试前请先查看离线任务。",
            stage=safe_stage,
            provider_code=provider_code,
            provider_operation=provider_operation,
        )

    return DownloadFailure(
        code="download_failed",
        summary="下载未完成。",
        detail=detail,
        remedy="重试前请先查看 115 离线任务。",
        stage=safe_stage,
    )
