"""Media conversion pipeline (GIF / stickers), ported from upstream.

Trimmed for the standalone leecher bot: WEBP static sticker, WEBM video
sticker and MP4-as-GIF only. No TGS/Lottie input and no watermark step.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.core.errors import ConversionError, UnsupportedMediaError
from app.core.logging import get_logger
from app.media.ffmpeg import run_ffmpeg
from app.media.fit import fit_static_webp, fit_video_sticker
from app.media.kinds import MediaKind
from app.media.probe import MediaInfo, probe
from app.media.specs import TARGET_GIF, TARGET_WEBM_STICKER, TARGET_WEBP, TargetSpec

log = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class OutputFile:
    path: Path
    target: TargetSpec
    info: MediaInfo


async def convert(
    src_path: Path,
    src_kind: MediaKind,
    target: TargetSpec,
    work_dir: Path,
) -> OutputFile:
    """Convert input media to target spec inside the job's temp directory."""
    if src_kind == MediaKind.STICKER_ANIMATED:
        raise ConversionError("تبدیل استیکر متحرک (TGS) فعلاً پشتیبانی نمی‌شود.")
    if src_kind not in target.accepts:
        raise UnsupportedMediaError(f"cannot convert {src_kind.value} to target format {target.id}")

    out_file = work_dir / f"output.{target.extension}"
    info = await probe(src_path)

    if target.id == TARGET_WEBM_STICKER.id:
        await fit_video_sticker(src_path, out_file, info)
    elif target.id == TARGET_WEBP.id:
        await fit_static_webp(src_path, out_file, info)
    elif target.id == TARGET_GIF.id:
        if src_kind in (MediaKind.PHOTO, MediaKind.DOCUMENT_IMAGE, MediaKind.STICKER_STATIC):
            args = [
                "-loop",
                "1",
                "-i",
                str(src_path),
                "-t",
                "1.0",
                "-an",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-vf",
                "scale=trunc(iw/2)*2:trunc(ih/2)*2",
                "-movflags",
                "+faststart",
                str(out_file),
            ]
        elif src_kind == MediaKind.STICKER_VIDEO:
            # Already a <=3s silent VP9 loop; just remux to MP4 animation.
            args = [
                "-i",
                str(src_path),
                "-an",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(out_file),
            ]
        else:
            args = [
                "-i",
                str(src_path),
                "-an",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(out_file),
            ]
        await run_ffmpeg(args)
    else:
        raise ConversionError(f"unhandled target format: {target.id}")

    out_info = await probe(out_file)
    return OutputFile(path=out_file, target=target, info=out_info)
