"""Provider mode classification tests: video, audio, gallery and playlists.

The network is replaced at the yt-dlp / gallery-dl boundary, so these tests
exercise the real normalization code in ``_probe_info_sync`` without HTTP.
"""

from __future__ import annotations

import sys
import types

import pytest

from app.media import downloader as dl


class _FakeYDL:
    def __init__(self, info: dict | None) -> None:
        self.info = info

    def __enter__(self) -> _FakeYDL:
        return self

    def __exit__(self, *exc: object) -> bool:
        return False

    def extract_info(self, url: str, download: bool = False) -> dict | None:
        return self.info

    def build_format_selector(self, spec):
        return dl.yt_dlp.YoutubeDL({"quiet": True}).build_format_selector(spec)


def _install_info(monkeypatch: pytest.MonkeyPatch, info: dict | None) -> None:
    monkeypatch.setattr(dl, "_make_ydl", lambda opts: _FakeYDL(info))


def _install_gallery(monkeypatch: pytest.MonkeyPatch, supported: bool = True) -> None:
    module = types.ModuleType("gallery_dl")
    module.extractor = types.SimpleNamespace(find=lambda url: object() if supported else None)
    monkeypatch.setitem(sys.modules, "gallery_dl", module)


def test_youtube_video_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_info(
        monkeypatch,
        {
            "title": "A video",
            "duration": 30,
            "uploader": "Creator",
            "thumbnail": "https://example.com/t.jpg",
            "formats": [{"vcodec": "avc1", "acodec": "aac", "ext": "mp4", "height": 720,
                         "protocol": "https", "format_id": "720", "filesize": 1200}],
        },
    )

    info = dl._probe_info_sync("https://www.youtube.com/watch?v=abc")

    assert info.platform_key == "youtube"
    assert info.is_video is True
    assert info.is_audio_only is False
    assert info.is_gallery is False
    assert info.is_playlist is False
    assert info.title == "A video"
    assert info.duration_seconds == 30
    assert info.video_qualities == ((720, 1200),)


def test_youtube_playlist_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_info(
        monkeypatch,
        {
            "_type": "playlist",
            "title": "A playlist",
            "entries": [
                {"title": "One", "url": "https://example.com/1", "duration": 10},
                {"title": "Two", "webpage_url": "https://example.com/2"},
            ],
        },
    )

    info = dl._probe_info_sync("https://www.youtube.com/playlist?list=abc")

    assert info.is_playlist is True
    assert info.playlist_count == 2
    assert [item["title"] for item in info.playlist_items] == ["One", "Two"]
    assert info.playlist_items[1]["url"] == "https://example.com/2"


def test_soundcloud_audio_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_info(
        monkeypatch,
        {
            "title": "A track",
            "duration": 180,
            "uploader": "Artist",
            "formats": [{"vcodec": "none", "acodec": "mp3", "ext": "mp3"}],
        },
    )

    info = dl._probe_info_sync("https://soundcloud.com/artist/track")

    assert info.platform_key == "soundcloud"
    assert info.is_audio_only is True
    assert info.is_video is False
    assert info.is_gallery is False
    assert info.is_playlist is False


def test_instagram_gallery_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_info(monkeypatch, {"_type": "playlist", "entries": []})
    _install_gallery(monkeypatch)

    info = dl._probe_info_sync("https://www.instagram.com/p/photo-only/")

    assert info.platform_key == "instagram"
    assert info.is_gallery is True
    assert info.is_video is False


def test_instagram_reel_is_video_not_gallery(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_info(
        monkeypatch,
        {"title": "Reel", "formats": [{"vcodec": "h264", "acodec": "aac", "ext": "mp4"}]},
    )
    _install_gallery(monkeypatch)

    info = dl._probe_info_sync("https://www.instagram.com/reel/abc/?tracking=1")

    assert info.is_video is True
    assert info.is_gallery is False
    assert info.url == "https://www.instagram.com/reel/abc/"


def test_spotify_track_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        dl,
        "extract_spotify_metadata_sync",
        lambda url: {
            "kind": "track",
            "title": "Song",
            "artist": "Artist",
            "thumbnail": "https://example.com/c.jpg",
            "duration_seconds": 200,
            "tracks": [{"title": "Song", "artist": "Artist", "duration_seconds": 200}],
        },
    )

    info = dl._probe_info_sync("https://open.spotify.com/track/abc")

    assert info.platform_key == "spotify"
    assert info.is_audio_only is True
    assert info.is_playlist is False
    assert info.duration_seconds == 200


def test_spotify_album_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        dl,
        "extract_spotify_metadata_sync",
        lambda url: {
            "kind": "album",
            "title": "Album",
            "artist": "Various",
            "thumbnail": None,
            "duration_seconds": None,
            "tracks": [
                {"title": "One", "artist": "A", "duration_seconds": 1},
                {"title": "Two", "artist": "B", "duration_seconds": 2},
            ],
        },
    )

    info = dl._probe_info_sync("https://open.spotify.com/album/abc")

    assert info.is_audio_only is True
    assert info.is_playlist is True
    assert info.playlist_count == 2
    assert info.playlist_items[0]["title"] == "One"


def test_probe_media_url_uses_thread_wrapper(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = dl.DownloadInfo(
        url="https://youtu.be/abc",
        platform_key="youtube",
        platform_name="YouTube",
        platform_icon="🎬",
        title="t",
        duration_seconds=None,
        duration_str="—",
        uploader=None,
        thumbnail_url=None,
        is_video=True,
        is_audio_only=False,
        is_gallery=False,
    )

    monkeypatch.setattr(dl, "_probe_info_sync", lambda url, cookie_file=None: expected)

    import asyncio

    assert asyncio.run(dl.probe_media_url("https://youtu.be/abc")) is expected


def test_downloadinfo_defaults_for_playlist() -> None:
    info = dl.DownloadInfo(
        url="u",
        platform_key="youtube",
        platform_name="YouTube",
        platform_icon="🎬",
        title="t",
        duration_seconds=None,
        duration_str="—",
        uploader=None,
        thumbnail_url=None,
        is_video=False,
        is_audio_only=False,
        is_gallery=False,
    )
    assert info.is_playlist is False
    assert info.playlist_count == 0
    assert info.playlist_items == ()


def test_probe_keeps_source_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_info(
        monkeypatch,
        {
            "title": "A clip",
            "uploader": "Nat Geo",
            "uploader_id": "natgeo",
            "uploader_url": "https://www.instagram.com/natgeo/",
            "formats": [{"vcodec": "h264", "acodec": "aac", "ext": "mp4"}],
        },
    )

    info = dl._probe_info_sync("https://www.instagram.com/reel/abc/")

    assert info.uploader_id == "natgeo"
    assert info.uploader_url == "https://www.instagram.com/natgeo/"


def test_ytdlp_opts_use_registered_youtube_cookie(monkeypatch, tmp_path) -> None:
    cookie = tmp_path / "youtube.txt"
    cookie.write_text("# Netscape HTTP Cookie File\n")
    monkeypatch.setattr(
        dl, "get_settings",
        lambda: types.SimpleNamespace(cookie_dir=tmp_path, media_proxy=""),
    )

    opts = dl._build_ytdlp_opts(platform_key="youtube")

    assert opts["cookiefile"] == str(cookie)


def test_video_download_requests_platform_cookie_file(monkeypatch, tmp_path) -> None:
    seen: dict = {}

    def fake_build(**kwargs):
        seen.update(kwargs)
        raise RuntimeError("stop before network")

    monkeypatch.setattr(dl, "_build_ytdlp_opts", fake_build)

    with pytest.raises(RuntimeError):
        dl._download_video_sync("https://youtu.be/abc", tmp_path)

    assert seen["platform_key"] == "youtube"


def test_instagram_uses_public_username_instead_of_numeric_id(monkeypatch) -> None:
    _install_info(
        monkeypatch,
        {
            "title": "A reel",
            "uploader": "Nat Geo",
            "uploader_id": "2815873",
            "channel": "natgeo",
            "formats": [{"vcodec": "h264", "acodec": "aac", "ext": "mp4"}],
        },
    )

    info = dl._probe_info_sync("https://www.instagram.com/reel/abc/")

    assert info.uploader_id == "natgeo"
    assert info.uploader_url == "https://www.instagram.com/natgeo/"


def test_instagram_reads_username_from_url_when_metadata_lacks_it(monkeypatch) -> None:
    _install_info(
        monkeypatch,
        {
            "title": "A reel",
            "uploader": "Nat Geo",
            "formats": [{"vcodec": "h264", "acodec": "aac", "ext": "mp4"}],
        },
    )

    info = dl._probe_info_sync("https://www.instagram.com/natgeo/p/abc/")

    assert info.uploader_id == "natgeo"
    assert info.uploader_url == "https://www.instagram.com/natgeo/"
