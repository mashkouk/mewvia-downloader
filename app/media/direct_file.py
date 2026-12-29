"""Stream one public HTTP(S) response to an anonymous local file."""

from __future__ import annotations

import asyncio
import ipaddress
import re
import shutil
import socket
import unicodedata
from collections.abc import Awaitable, Callable, Collection, Mapping
from pathlib import Path
from typing import BinaryIO

import aiohttp
from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.multipart import content_disposition_filename, parse_content_disposition
from yarl import URL

CHUNK_SIZE = 256 * 1024
DISK_RESERVE = 512 * 1024 * 1024
MAX_REDIRECTS = 5
REDIRECTS = {301, 302, 303, 307, 308}


class DirectFileError(Exception):
    """A problem that can be shown to the user without exposing URLs."""


_GOFILE_HOSTS = ("gofile.io", "gofile.com")
_GOFILE_PATH_RE = re.compile(r"^/d/([A-Za-z0-9_-]+)/?$")


def gofile_code(url: str) -> str | None:
    """Return the share code for a gofile.io/d/<code> link, else None."""
    try:
        parsed = URL(url)
    except (ValueError, TypeError):
        return None
    host = (parsed.raw_host or "").rstrip(".").lower()
    if host.startswith("www."):
        host = host[4:]
    if host not in _GOFILE_HOSTS:
        return None
    m = _GOFILE_PATH_RE.match(parsed.path or "")
    return m.group(1) if m else None


async def resolve_gofile_url(url: str) -> tuple[str, dict[str, str]]:
    """Resolve a gofile.io/d/<code> share link to (download URL, headers).

    Reuses gallery-dl's gofile extractor (yt-dlp no longer supports GoFile).
    The store download URL is bound to the temporary account session the
    extractor creates: without its accountToken cookie and User-Agent the
    store answers 302 back to the share page instead of the file. Single-
    file shares return the file URL; a folder share with exactly one file
    returns that file. Non-GoFile URLs pass through with no extra headers.
    """
    code = gofile_code(url)
    if code is None:
        return url, {}
    try:
        link, headers = await asyncio.to_thread(_gofile_resolve_sync, url)
    except DirectFileError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise DirectFileError(
            "لینک GoFile رو نتونستم باز کنم؛ مطمئن شو لینک سالمه و چیزی ازش کم نشده."
        ) from exc
    if not link.startswith(("https://", "http://")):
        raise DirectFileError("لینک دانلود GoFile معتبر نبود.")
    return link, headers


def _gofile_resolve_sync(url: str) -> tuple[str, dict[str, str]]:
    """gallery_dl gofile extractor: folder yields (2, '', folder_dict).

    Single-file shares are just a folder with one child, so one extractor
    covers both cases.
    """
    from gallery_dl.extractor.gofile import GofileFolderExtractor

    extractor = GofileFolderExtractor.from_url(url)
    if extractor is None:
        raise DirectFileError("لینک GoFile رو نتونستم باز کنم.")
    messages = list(extractor)
    files = [m[2] for m in messages if isinstance(m, tuple) and len(m) > 2
             and isinstance(m[2], dict) and m[2].get("link")]
    if not files:
        raise DirectFileError("توی این لینک GoFile فایلی پیدا نکردم؛ لینک رو چک کن.")
    if len(files) > 1:
        raise DirectFileError(
            f"این لینک GoFile چند تا فایل داره ({len(files)} تا)؛ بات فقط تک‌فایلی رو میاره. "
            "لینک مستقیم تک‌فایل رو بفرست."
        )
    link = str(files[0]["link"]).strip()
    cookies = extractor.cookies.get_dict()
    headers: dict[str, str] = {}
    ua = extractor.session.headers.get("User-Agent")
    if ua:
        headers["User-Agent"] = ua
    if cookies:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    return link, headers


def _check_ip(value: str, blocked_ips: Collection[str]) -> None:
    address = ipaddress.ip_address(value)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    if (
        not address.is_global or address.is_multicast or address.is_reserved
        or str(address) in blocked_ips
        or (isinstance(address, ipaddress.IPv6Address) and address.sixtofour is not None)
    ):
        raise DirectFileError("فقط لینک عمومی اینترنت قابل دانلود است.")


def _public_url(value: str, blocked_ips: Collection[str]) -> URL:
    try:
        if not value or len(value) > 8192 or any(ch.isspace() or ord(ch) < 32 for ch in value):
            raise ValueError
        parsed = URL(value)
        if (
            parsed.scheme not in ("http", "https") or not parsed.raw_host
            or parsed.raw_user is not None or parsed.raw_password is not None
            or parsed.port != (443 if parsed.scheme == "https" else 80)
            or "%" in parsed.raw_host or "\\" in value
        ):
            raise ValueError
        host = parsed.raw_host.rstrip(".")
        if "." not in host and ":" not in host:
            raise ValueError
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            _check_ip(str(ip), blocked_ips)
    except (ValueError, UnicodeError) as exc:
        raise DirectFileError("یک لینک مستقیم و عمومی با http یا https بفرست.") from exc
    return parsed.with_fragment(None)


class PublicResolver(AbstractResolver):
    """Validate the same DNS addresses the HTTP connector actually uses."""

    def __init__(self, blocked_ips: Collection[str]) -> None:
        self.blocked_ips = blocked_ips

    async def resolve(self, host: str, port: int = 0, family: int = socket.AF_UNSPEC) -> list[ResolveResult]:
        addresses = await asyncio.get_running_loop().getaddrinfo(
            host, port, family=family, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP,
        )
        result: list[ResolveResult] = []
        for resolved_family, _, protocol, _, target in addresses:
            _check_ip(target[0], self.blocked_ips)
            result.append(ResolveResult(
                hostname=host, host=target[0], port=target[1], family=resolved_family,
                proto=protocol, flags=socket.AI_NUMERICHOST,
            ))
        if not result:
            raise DirectFileError("آدرس لینک پیدا نشد.")
        return result

    async def close(self) -> None:
        pass


def _filename(url: URL, headers: Mapping[str, str]) -> str:
    disposition = parse_content_disposition(headers.get("Content-Disposition"))[1]
    name = content_disposition_filename(disposition) or url.name or "download"
    name = re.split(r"[/\\]", name)[-1]
    name = "".join(ch for ch in name if not unicodedata.category(ch).startswith("C"))
    name = name.strip(". ") or "download"
    if len(name) > 120:
        stem, dot, ext = name.rpartition(".")
        name = stem[:119 - len(ext)] + dot + ext if dot and 0 < len(ext) <= 20 else name[:120]
    return name


async def _save_response(
    response: aiohttp.ClientResponse, target: BinaryIO, directory: Path, limit: int,
    progress: Callable[[int, int | None], None] | None = None,
    admit: Callable[[int], Awaitable[None]] | None = None,
) -> int:
    length = response.content_length
    if progress:
        progress(0, length)
    if length is not None and length > limit:
        raise DirectFileError("حجم فایل بیشتر از سقف فعلی ربات است.")
    if length == 0:
        raise DirectFileError("فایل خالی است.")
    if response.headers.get("Content-Encoding", "identity").lower().strip() not in ("", "identity"):
        raise DirectFileError("سرور لینک فایل را با قالب انتقال پشتیبانی‌نشده فرستاد.")
    # Without Content-Length, free space is enforced per chunk below;
    # using `limit` here would reject unlimited mirrors upfront.
    if shutil.disk_usage(directory).free < DISK_RESERVE + (length or 0):
        raise DirectFileError("فضای موقت سرور برای این فایل کافی نیست.")
    if admit is not None and length is not None:
        await admit(length)

    written = 0
    next_check = 0
    async for chunk in response.content.iter_chunked(CHUNK_SIZE):
        written += len(chunk)
        if progress:
            progress(written, length)
        if written > limit:
            raise DirectFileError("حجم فایل بیشتر از سقف فعلی ربات است.")
        if admit is not None and length is None:
            await admit(written)
        if written > next_check:
            if shutil.disk_usage(directory).free < DISK_RESERVE + len(chunk):
                raise DirectFileError("فضای موقت سرور برای ادامهٔ دانلود کافی نیست.")
            next_check = written + 16 * 1024 * 1024
        target.write(chunk)
    if written == 0 or (length is not None and length != written):
        raise DirectFileError("فایل خالی است یا کامل دانلود نشد.")
    target.flush()
    target.seek(0)
    return written


async def download_direct_file(
    url: str, target: BinaryIO, directory: Path, limit: int, *,
    blocked_ips: Collection[str] = (), timeout: float = 1200,
    progress: Callable[[int, int | None], None] | None = None,
    admit: Callable[[int], Awaitable[None]] | None = None,
    headers: Mapping[str, str] | None = None,
) -> tuple[str, int]:
    current = _public_url(url, blocked_ips)
    connector = aiohttp.TCPConnector(resolver=PublicResolver(blocked_ips), use_dns_cache=False)
    merged = {"Accept-Encoding": "identity", "User-Agent": "TelegramDownloader/1.0"}
    if headers:
        merged.update(headers)
    async with aiohttp.ClientSession(
        connector=connector,
        timeout=aiohttp.ClientTimeout(total=timeout, sock_connect=15, sock_read=60),
        auto_decompress=False, trust_env=False, cookie_jar=aiohttp.DummyCookieJar(),
        headers=merged,
    ) as client:
        async with asyncio.timeout(timeout):
            for hop in range(MAX_REDIRECTS + 1):
                async with client.get(current, allow_redirects=False) as response:
                    if response.status in REDIRECTS:
                        location = response.headers.get("Location")
                        if hop >= MAX_REDIRECTS or not location:
                            raise DirectFileError("لینک تغییر مسیر نامعتبر یا زیادی دارد.")
                        current = _public_url(str(current.join(URL(location))), blocked_ips)
                        continue
                    if response.status != 200:
                        raise DirectFileError(f"سرور دانلود فایل را برنگرداند (HTTP {response.status}).")
                    size = await _save_response(response, target, directory, limit, progress, admit)
                    return _filename(current, response.headers), size
    raise DirectFileError("فایل از این لینک دریافت نشد.")
