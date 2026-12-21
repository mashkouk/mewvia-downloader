"""Navigation keyboards attached to downloaded media.

The standalone downloader does not ship the conversion/editor tool chain, so the
old next-step action buttons (video tools, filters, sticker packs, …) would be
dead ends. In private chats every downloaded item instead gets a single,
always-valid home button that returns the user to the main menu; in groups
the (private-only) menu button is omitted entirely.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.callbacks.nav import MenuCB
from app.ui.kb import KB, inline_button
from app.ui.styles import Style
from app.ui.texts import t

if TYPE_CHECKING:
    from app.ui.emoji import EmojiRegistry


def _build_home_kb(registry: EmojiRegistry, chat_id: int | None = None) -> KB | None:
    # The main menu is private-only, so a back button on group media is dead.
    if chat_id is not None and chat_id < 0:
        return None
    kb = KB(registry)
    kb.row(
        inline_button(
            t("common.back"),
            callback_data=MenuCB(target="root").pack(),
            style=Style.PRIMARY,
            emoji_slot="back",
            registry=registry,
        )
    )
    return kb


def build_video_actions_kb(registry: EmojiRegistry, chat_id: int | None = None) -> KB | None:
    """Home navigation for a delivered video (omitted in groups)."""
    return _build_home_kb(registry, chat_id)


def build_audio_actions_kb(registry: EmojiRegistry, chat_id: int | None = None) -> KB | None:
    """Home navigation for a delivered audio track (omitted in groups)."""
    return _build_home_kb(registry, chat_id)


def build_photo_actions_kb(registry: EmojiRegistry, chat_id: int | None = None) -> KB | None:
    """Home navigation for a delivered photo/gallery item (omitted in groups)."""
    return _build_home_kb(registry, chat_id)
