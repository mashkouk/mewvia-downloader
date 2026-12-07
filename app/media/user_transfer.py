"""Size-aware admission across downloader entry points and worker threads."""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from secrets import token_urlsafe
from threading import Lock

from aiogram.enums import ChatType
from aiogram.types import CallbackQuery

from app.core.errors import ConversionError
from app.core.units import human_bytes

SMALL_FILE_LIMIT = 50 * 1024 * 1024
BUSY_TEXT = "یک فایل بالای ۵۰ مگابایت در حال انتقال داری. اول اون رو تموم یا متوقف کن."
GROUP_LIMIT_TEXT = "⚠️ این فایل بیشتر از ۵۰ مگابایته و ربات توی گروه دانلودش نمی‌کنه. لینک رو در پی‌وی ربات بفرست."


class GroupFileSizeError(ConversionError):
    def __init__(self) -> None:
        job = _current.get()
        limit = job.group_limit if job is not None else SMALL_FILE_LIMIT
        super().__init__(GROUP_LIMIT_TEXT if limit == SMALL_FILE_LIMIT else
                         f"⚠️ حجم فایل بیشتر از سقف گروه ({limit // 1_000_000} MB) است. لینک رو در پی‌وی بفرست.")


def group_size_limited() -> bool:
    job = _current.get()
    return job is not None and job.group
_lock = Lock()
_heavy: dict[int, 'Transfer'] = {}


@dataclass(eq=False)
class Transfer:
    user_id: int
    group: bool
    group_limit: int = SMALL_FILE_LIMIT
    closed: bool = False
    loop: asyncio.AbstractEventLoop | None = None
    ticket: asyncio.Future | None = None
    on_wait: Callable[[int], Awaitable[None]] | None = None
    task: asyncio.Task | None = None
    chat_id: int | None = None
    label: str = ""
    phase: str = "در حال دریافت"


_current: ContextVar[Transfer | None] = ContextVar("media_transfer", default=None)
_active: set[Transfer] = set()
_waiting: deque[Transfer] = deque()
transfers: dict[str, Transfer] = {}
ACTIVE_LIMIT = 3
QUEUE_LIMIT = 20


def _admit() -> None:
    while _waiting and len(_active) < ACTIVE_LIMIT:
        job = _waiting.popleft()
        if not job.closed and job.ticket is not None:
            _active.add(job)
            job.ticket.set_result(None)


def notify_queue(callback: Callable[[int], Awaitable[None]]) -> None:
    if (job := _current.get()) is not None:
        job.on_wait = callback


def track_transfer(label: str) -> None:
    if (job := _current.get()) is not None and not job.label:
        job.label = label
        transfers[token_urlsafe(9)] = job


def transfer_phase(phase: str) -> None:
    if (job := _current.get()) is not None:
        job.phase = phase


def transfer_status(job: Transfer) -> str:
    if job in _waiting:
        return f"توی صف · نفر {_waiting.index(job) + 1}"
    return job.phase


def queue_counts() -> tuple[int, int]:
    return len(_active), len(_waiting)


async def admit_transfer(size: int) -> None:
    check_transfer_size(size)
    job = _current.get()
    if job is None or job.group or size <= SMALL_FILE_LIMIT:
        return
    if job.ticket is None:
        if len(_waiting) >= QUEUE_LIMIT:
            raise ConversionError("صف فایل‌های حجیم پره. یه کم بعد دوباره امتحان کن.")
        job.ticket = asyncio.get_running_loop().create_future()
        _waiting.append(job)
        _admit()
        if not job.ticket.done() and job.on_wait is not None:
            await job.on_wait(len(_waiting))
    await asyncio.shield(job.ticket)


def admit_transfer_from_worker(size: int) -> None:
    """Pause a synchronous downloader before its next chunk when it needs a slot."""
    check_transfer_size(size)
    job = _current.get()
    if job is not None and not job.group and size > SMALL_FILE_LIMIT and job.loop is not None and job not in _active:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            asyncio.run_coroutine_threadsafe(admit_transfer(size), job.loop).result()


def check_transfer_size(size: int) -> None:
    job = _current.get()
    if job is not None and job.closed:
        raise ConversionError("انتقال دیگه فعال نیست.")
    if job is None or size <= (job.group_limit if job.group else SMALL_FILE_LIMIT):
        return
    if job.group:
        raise GroupFileSizeError()
    with _lock:
        if job.closed:
            raise ConversionError("انتقال دیگه فعال نیست.")
        if _heavy.setdefault(job.user_id, job) is not job:
            raise ConversionError(BUSY_TEXT)


def upload_limit(settings, chat_id: int) -> int:
    if chat_id < 0:
        group_limit = settings.max_group_mb * 1_000_000 if settings.max_group_mb else settings.api_upload_limit
        return min(settings.api_upload_limit, group_limit)
    return settings.upload_limit


def size_caption(size: int) -> str:
    return f"حجم کل: <code>{human_bytes(size) if size > 0 else 'نامشخص'}</code>"


def transfer_scope(handler):
    @wraps(handler)
    async def wrapped(*args, **kwargs):
        event = args[0] if args else kwargs.get("message", kwargs.get("query"))
        if event is None or _current.get() is not None:
            return await handler(*args, **kwargs)
        message = event.message if isinstance(event, CallbackQuery) else event
        user_id = getattr(getattr(event, "from_user", None), "id", None)
        if user_id is None and getattr(getattr(message, "chat", None), "type", None) == ChatType.PRIVATE:
            user_id = message.chat.id
        if user_id is None:
            return await handler(*args, **kwargs)
        group = getattr(getattr(message, "chat", None), "type", None) in (ChatType.GROUP, ChatType.SUPERGROUP)
        settings = kwargs.get("settings") or (args[-1] if args and hasattr(args[-1], "max_group_mb") else None)
        limit = upload_limit(settings, -1) if group and settings is not None else SMALL_FILE_LIMIT
        job = Transfer(user_id, group, group_limit=limit, loop=asyncio.get_running_loop(),
                       task=asyncio.current_task(), chat_id=getattr(getattr(message, "chat", None), "id", None))
        token = _current.set(job)
        try:
            return await handler(*args, **kwargs)
        finally:
            with _lock:
                job.closed = True
                if _heavy.get(job.user_id) is job:
                    del _heavy[job.user_id]
            if job in _waiting:
                _waiting.remove(job)
            _active.discard(job)
            if job.ticket is not None and not job.ticket.done():
                job.ticket.cancel()
            _admit()
            for key, tracked in list(transfers.items()):
                if tracked is job:
                    del transfers[key]
            _current.reset(token)

    return wrapped
