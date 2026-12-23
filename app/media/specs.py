"""Conversion target specifications ported from upstream mewvia-downloader.

Only the GIF / sticker targets are ported to the standalone leecher bot.
Telegram limits: static WEBP sticker <=512KB at 512px; video WEBM sticker
VP9 <=256KB, <=3s, <=30fps at 512px box.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.media.kinds import MediaKind
from app.ui.styles import Style


@dataclass(frozen=True, slots=True)
class TargetLimits:
    max_bytes: int | None = None
    max_duration: float | None = None
    max_fps: float | None = None
    exact_dimension: int | None = None
    max_dimension: int | None = None
    no_audio: bool = False
    format_type: Literal["static", "video", "gif", "image", "audio"] = "static"


@dataclass(frozen=True, slots=True)
class TargetSpec:
    id: str
    label_key: str
    icon: str
    emoji_slot: str
    style: Style
    extension: str
    mime_type: str
    accepts: frozenset[MediaKind]
    limits: TargetLimits | None = None


LIMITS_STATIC_STICKER = TargetLimits(
    max_bytes=512 * 1024,
    exact_dimension=512,
    format_type="static",
)

LIMITS_VIDEO_STICKER = TargetLimits(
    max_bytes=256 * 1024,
    max_duration=3.0,
    max_fps=30.0,
    exact_dimension=512,
    no_audio=True,
    format_type="video",
)

# Animated (TGS) input is excluded: the standalone bot has no Lottie renderer.
_CONVERTIBLE = frozenset(
    {
        MediaKind.PHOTO,
        MediaKind.DOCUMENT_IMAGE,
        MediaKind.STICKER_STATIC,
        MediaKind.STICKER_VIDEO,
        MediaKind.ANIMATION,
        MediaKind.VIDEO,
        MediaKind.VIDEO_NOTE,
        MediaKind.DOCUMENT_VIDEO,
    }
)

TARGET_WEBP = TargetSpec(
    id="webp",
    label_key="target.webp",
    icon="🏷️",
    emoji_slot="sticker",
    style=Style.PRIMARY,
    extension="webp",
    mime_type="image/webp",
    accepts=_CONVERTIBLE,
    limits=LIMITS_STATIC_STICKER,
)

TARGET_WEBM_STICKER = TargetSpec(
    id="webm_sticker",
    label_key="target.webm_sticker",
    icon="🎞️",
    emoji_slot="sticker",
    style=Style.CONFIRM,
    extension="webm",
    mime_type="video/webm",
    accepts=_CONVERTIBLE,
    limits=LIMITS_VIDEO_STICKER,
)

TARGET_GIF = TargetSpec(
    id="gif",
    label_key="target.gif",
    icon="🎬",
    emoji_slot="gif",
    style=Style.CONFIRM,
    extension="mp4",  # Telegram treats looping silent MP4 as animation/GIF
    mime_type="video/mp4",
    accepts=_CONVERTIBLE,
    limits=None,
)

TARGETS: list[TargetSpec] = [
    TARGET_WEBP,
    TARGET_WEBM_STICKER,
    TARGET_GIF,
]

_TARGET_MAP = {t.id: t for t in TARGETS}


def get_target(target_id: str) -> TargetSpec | None:
    return _TARGET_MAP.get(target_id)


def allowed_targets_for(kind: MediaKind) -> list[TargetSpec]:
    """Return all target formats compatible with the given input media kind."""
    return [t for t in TARGETS if kind in t.accepts]
