"""URL detection and URL-safety tests for app.media.downloader (offline)."""

from __future__ import annotations

import re

import pytest

from app.media import downloader as dl


@pytest.mark.parametrize(
    ("url", "key"),
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", "youtube"),
        ("https://youtu.be/dQw4w9WgXcQ", "youtube"),
        ("https://www.youtube-nocookie.com/embed/abc", "youtube"),
        ("https://instagram.com/reel/C_abc123/", "instagram"),
        ("https://www.instagr.am/p/abc/", "instagram"),
        ("https://www.tiktok.com/@user/video/1234567", "tiktok"),
        ("https://x.com/jack/status/20", "twitter"),
        ("https://twitter.com/jack/status/20", "twitter"),
        ("https://t.co/abc123", "twitter"),
        ("https://pin.it/7xTest", "pinterest"),
        ("https://www.pinterest.co.uk/pin/1/", "pinterest"),
        ("https://uk.pinterest.com/pin/1/", "pinterest"),
        ("https://soundcloud.com/artist/track", "soundcloud"),
        ("https://snd.sc/abc", "soundcloud"),
        ("https://open.spotify.com/track/123", "spotify"),
        ("https://spoti.fi/abc", "spotify"),
        ("https://spotify.link/abc", "spotify"),
        ("https://reddit.com/r/videos/comments/xyz", "reddit"),
        ("https://redd.it/abc", "reddit"),
        ("https://www.aparat.com/v/abcd", "aparat"),
        ("https://www.facebook.com/watch/?v=1", "facebook"),
        ("https://fb.watch/abc", "facebook"),
        ("https://fb.me/abc", "facebook"),
        ("https://example.com/video.mp4", "other"),
    ],
)
def test_detect_platform_full_provider_list(url: str, key: str) -> None:
    detected, name, icon = dl.detect_platform(url)
    assert detected == key
    assert name
    assert icon


@pytest.mark.parametrize(
    "url",
    [
        "https://notyoutube.com/watch?v=1",
        "https://youtube.com.evil.example/watch?v=1",
        "https://netflix.com/title/1",
        "https://t.me/channel/1",
        "https://x.com.evil.example/status/1",
    ],
)
def test_detect_platform_does_not_match_lookalike_domains(url: str) -> None:
    assert dl.detect_platform(url)[0] == "other"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=123",
        "https://youtu.be/123",
        "https://instagram.com/reel/abc/",
        "https://tiktok.com/@user/video/123",
        "https://twitter.com/user/status/123",
        "https://x.com/user/status/123",
        "https://t.co/abc1234",
        "https://open.spotify.com/track/123",
        "https://soundcloud.com/user/track",
        "https://pin.it/abc",
        "https://example.com/stream.mp4",
        "https://cdn.site/music.mp3?download=1",
        "https://cdn.site/clip.MOV",
    ],
)
def test_supported_media_url_modes(url: str) -> None:
    assert dl.is_supported_media_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "https://google.com",
        "https://t.me/channel/123",
        "https://zoomit.ir/tech/1234",
        "https://github.com/mhm/repo",
        "https://en.wikipedia.org/wiki/Python",
        "https://example.com/page.html",
        "http://127.0.0.1/stream.mp4",
        "https://localhost/music.mp3",
    ],
)
def test_unsupported_or_unsafe_media_urls(url: str) -> None:
    assert dl.is_supported_media_url(url) is False


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/watch?v=1",
        "http://example.com/path?q=1",
        "https://8.8.8.8/file.mp4",
        "https://sub.domain.example./x",
    ],
)
def test_safe_remote_url_accepts_public_hosts(url: str) -> None:
    assert dl.is_safe_remote_url(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "",
        "ftp://example.com/file.mp4",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "https://user:pass@example.com/file.mp4",
        "https://user@example.com/file.mp4",
        "http://localhost/",
        "http://localhost./",
        "http://api.localhost/",
        "http://printer.local/",
        "http://postgres:5432/",
        "http://redis/",
        "http://127.0.0.1/",
        "http://127.1/",
        "http://2130706433/",
        "http://10.0.0.5/",
        "http://192.168.1.10/",
        "http://169.254.1.1/",
        "http://[::1]/",
        "http://0.0.0.0/",
    ],
)
def test_safe_remote_url_rejects_internal_targets(url: str) -> None:
    assert dl.is_safe_remote_url(url) is False


def test_extract_first_url_and_no_url() -> None:
    assert (
        dl.extract_first_url("این رو ببین: https://youtu.be/xyz دمت گرم")
        == "https://youtu.be/xyz"
    )
    assert dl.extract_first_url("پیام بدون لینک سلام چطوری") is None
    assert dl.extract_first_url("") is None
    assert dl.extract_first_url("http://example.com/test") == "http://example.com/test"


def test_instagram_url_cleanup_and_video_detection() -> None:
    reel = "https://www.instagram.com/reel/DeO_JgKIVYt/?obrf=tracking"
    assert dl.clean_instagram_url(reel) == "https://www.instagram.com/reel/DeO_JgKIVYt/"
    assert dl.is_instagram_video_url(reel) is True

    post = "https://www.instagram.com/p/DdebKXyxsmG/?exln=tracking"
    assert dl.clean_instagram_url(post) == "https://www.instagram.com/p/DdebKXyxsmG/"
    assert dl.is_instagram_video_url(post) is False

    reels = "https://www.instagram.com/reels/ABCxyz123/?igsh=test"
    assert dl.clean_instagram_url(reels) == "https://www.instagram.com/reel/ABCxyz123/"
    assert dl.is_instagram_video_url(reels) is True

    extracted = dl.extract_first_url(
        "ببین این ریلز رو: https://www.instagram.com/reel/DeO_JgKIVYt/?stkn=xyz خیلی باحاله"
    )
    assert extracted == "https://www.instagram.com/reel/DeO_JgKIVYt/"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://cdn.site/file.mp4", True),
        ("https://cdn.site/file.MP3?x=1", True),
        ("https://cdn.site/file.webm", True),
        ("https://cdn.site/file.jpg", False),
        ("https://cdn.site/download", False),
        ("", False),
    ],
)
def test_direct_media_extension_detection(url: str, expected: bool) -> None:
    assert dl.is_direct_media_url(url) is expected


def test_twitter_status_id_and_fxtwitter_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "https://x.com/AmirMojiry/status/1794285709714763793"
    assert dl._twitter_status_id(url) == "1794285709714763793"
    assert dl._twitter_status_id("https://twitter.com/a/status/123?s=20") == "123"
    assert dl._twitter_status_id("https://x.com/i/web/status/456") == "456"
    assert dl._twitter_status_id("https://x.com/home") is None

    class _Resp:
        status_code = 200

        def json(self):
            return {
                "code": 200,
                "tweet": {
                    "text": "متن کامل توییت\nخط دوم",
                    "author": {
                        "screen_name": "AmirMojiry",
                        "name": "Amir",
                        "url": "https://x.com/AmirMojiry",
                    },
                    "media": {"photos": [{"url": "https://pbs.twimg.com/a.jpg"}]},
                },
            }

    captured = {}

    def fake_get(api_url, **kwargs):
        captured["url"] = api_url
        return _Resp()

    monkeypatch.setattr("requests.get", fake_get)
    data = dl._probe_twitter_via_fxtwitter(url)

    assert captured["url"] == "https://api.fxtwitter.com/status/1794285709714763793"
    assert data["description"] == "متن کامل توییت\nخط دوم"
    assert data["uploader"] == "Amir"
    assert data["uploader_id"] == "AmirMojiry"
    assert data["uploader_url"] == "https://x.com/AmirMojiry"
    assert data["thumbnail"] == "https://pbs.twimg.com/a.jpg"


def test_vxtwitter_fallback_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Resp:
        status_code = 200

        def json(self):
            return {
                "text": "متن جایگزین توییت",
                "user_name": "Amir",
                "user_screen_name": "AmirMojiry",
                "media_extended": [{"url": "https://pbs.twimg.com/a.jpg"}],
            }

    monkeypatch.setattr("requests.get", lambda *a, **k: _Resp())
    data = dl._probe_twitter_via_vxtwitter(
        "https://x.com/AmirMojiry/status/1794285709714763793"
    )
    assert data["description"] == "متن جایگزین توییت"
    assert data["uploader"] == "Amir"
    assert data["uploader_id"] == "AmirMojiry"
    assert data["uploader_url"] == "https://x.com/AmirMojiry"
    assert data["thumbnail"] == "https://pbs.twimg.com/a.jpg"


def test_download_token_is_hex_and_unique() -> None:
    tokens = {dl.create_token() for _ in range(20)}
    assert len(tokens) == 20
    assert all(re.fullmatch(r"[0-9a-f]{8}", token) for token in tokens)


@pytest.mark.asyncio
async def test_download_token_storage_falls_back_to_memory(monkeypatch) -> None:
    def _no_redis():
        raise RuntimeError("redis unavailable in offline tests")

    monkeypatch.setattr(dl, "get_redis", _no_redis, raising=False)
    token = dl.create_token()
    payload = {"url": "https://example.com/video.mp4", "title": "Offline"}
    await dl.store_download_context(token, payload)
    assert await dl.get_download_context(token) == payload
    assert await dl.get_download_context("does-not-exist") is None
