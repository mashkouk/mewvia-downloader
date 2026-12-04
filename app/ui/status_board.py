"""Live task registry and server stats for the /status panel."""

from __future__ import annotations

import asyncio
import shutil
import time
from dataclasses import dataclass
from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.core.units import fa_digits, human_bytes, human_duration
from app.ui.progress import render_activity_bar, render_progress_bar

PAGE_SIZE = 4


@dataclass(slots=True)
class Task:
    key: str
    name: str
    title: str
    upload: bool
    started: float = 0.0
    done: int = 0
    total: int | None = None

    def elapsed(self, now: float) -> float:
        return max(0.0, now - self.started)

    def speed(self, now: float) -> float:
        if self.upload and self.total is not None and self.done >= self.total:
            return 0.0
        elapsed = self.elapsed(now)
        return self.done / elapsed if elapsed > 0 else 0.0

    def eta(self, now: float) -> float | None:
        if not self.total or self.done >= self.total:
            return None
        speed = self.speed(now)
        return (self.total - self.done) / speed if speed > 0 else None


@dataclass(slots=True)
class Stats:
    cpu: float
    ram: float
    disk_free: int
    dl_speed: float
    ul_speed: float
    uptime: float


_tasks: dict[str, Task] = {}


def add(task: Task) -> None:
    task.started = time.monotonic()
    _tasks[task.key] = task


def remove(key: str) -> None:
    _tasks.pop(key, None)


def update(key: str, done: int, total: int | None) -> None:
    task = _tasks.get(key)
    if task is not None:
        task.done = done
        task.total = total


def snapshot() -> list[Task]:
    return list(_tasks.values())


def clear() -> None:
    """Test helper."""
    _tasks.clear()


def _tree(body: list[tuple[str, str]]) -> list[str]:
    if not body:
        return []
    last = len(body) - 1
    if body[last][0] != "┃":
        body[last] = ("┖", body[last][1])
    return [f"{gutter} {line}" for gutter, line in body]


def render_task(task: Task, now: float | None = None) -> str:
    now = time.monotonic() if now is None else now
    elapsed = task.elapsed(now)
    head = [f"📄 <b>{escape(task.name)}</b>"]
    body: list[tuple[str, str]] = []
    waiting = bool(task.upload and task.total and task.done >= task.total)
    if waiting:
        body.append(("┃", f"<code>{render_activity_bar(int(elapsed // 3))}</code>"))
        body.append(("┠", f"حجم: <code>{human_bytes(task.total)}</code>"))
    elif task.total:
        body.append(("┃", f"<code>{render_progress_bar(task.done * 100 // task.total)}</code>"))
        body.append(("┠", f"حجم: <code>{human_bytes(task.done)} از {human_bytes(task.total)}</code>"))
    else:
        body.append(("┃", f"<code>{render_activity_bar(int(elapsed // 3))}</code>"))
        body.append(("┠", f"حجم: <code>{human_bytes(task.done)}</code>"))
    if task.upload:
        phase = "در انتظار تأیید تلگرام" if waiting else "آپلود به تلگرام"
    else:
        phase = "دانلود"
    body.append(("┠", f"وضعیت: <b>{phase}</b>"))
    timing = f"زمان: <code>{fa_digits(human_duration(elapsed))}</code>"
    speed = task.speed(now)
    if speed:
        body.append(("┠", f"سرعت: <code>{human_bytes(speed)}/s</code> | {timing}"))
    else:
        body.append(("┠", timing))
    eta = task.eta(now)
    if eta is not None:
        body.append(("┠", f"باقی‌مانده: <code>{fa_digits(human_duration(eta))}</code>"))
    return "\n".join(head + _tree(body))


def _cpu_percent(sample_seconds: float = 0.12) -> float:
    def read() -> tuple[int, int]:
        with open("/proc/stat", encoding="ascii") as handle:
            values = [int(value) for value in handle.readline().split()[1:]]
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        return idle, sum(values)

    idle_a, total_a = read()
    time.sleep(sample_seconds)
    idle_b, total_b = read()
    total = total_b - total_a
    return max(0.0, min(100.0, 100.0 * (1 - (idle_b - idle_a) / total))) if total > 0 else 0.0


def _ram_percent() -> float:
    values: dict[str, int] = {}
    with open("/proc/meminfo", encoding="ascii") as handle:
        for line in handle:
            key, _, rest = line.partition(":")
            if key in ("MemTotal", "MemAvailable"):
                values[key] = int(rest.split()[0])
    total = values.get("MemTotal", 0)
    available = values.get("MemAvailable", 0)
    return 100.0 * (total - available) / total if total else 0.0


def _uptime() -> float:
    with open("/proc/uptime", encoding="ascii") as handle:
        return float(handle.readline().split()[0])


def _uptime_text(seconds: float) -> str:
    days, rest = divmod(int(seconds), 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    parts = []
    if days:
        parts.append(f"{fa_digits(str(days))} روز")
    if hours:
        parts.append(f"{fa_digits(str(hours))} ساعت")
    if minutes and not days:
        parts.append(f"{fa_digits(str(minutes))} دقیقه")
    return " و ".join(parts) or "کمتر از یک دقیقه"


async def collect_stats() -> Stats:
    now = time.monotonic()
    tasks = snapshot()
    return Stats(
        cpu=await asyncio.to_thread(_cpu_percent),
        ram=_ram_percent(),
        disk_free=shutil.disk_usage("/").free,
        dl_speed=sum(task.speed(now) for task in tasks if not task.upload),
        ul_speed=sum(task.speed(now) for task in tasks if task.upload),
        uptime=_uptime(),
    )


def render_status(
    tasks: list[Task], stats: Stats, page: int = 1,
) -> tuple[str, InlineKeyboardMarkup | None]:
    pages = max(1, (len(tasks) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(1, page), pages)
    visible = tasks[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
    lines = ["⌬ <b>وضعیت ربات</b>"]
    if visible:
        for task in visible:
            lines.append("")
            lines.append(render_task(task))
    else:
        lines.extend(["", "تسک فعالی وجود ندارد."])
    lines.extend([
        "",
        "⌬ <b>آمار سرور</b>",
        f"┠ تسک‌ها: <code>{fa_digits(str(len(tasks)))}</code>",
        f"┠ CPU: <code>{fa_digits(f'{stats.cpu:.1f}')}٪</code> | RAM: <code>{fa_digits(f'{stats.ram:.1f}')}٪</code>",
        f"┠ دیسک آزاد: <code>{human_bytes(stats.disk_free)}</code>",
        f"┠ DL: <code>{human_bytes(stats.dl_speed)}/s</code> | UL: <code>{human_bytes(stats.ul_speed)}/s</code>",
        f"┖ آپتایم: <code>{_uptime_text(stats.uptime)}</code>",
    ])
    if not tasks and pages == 1:
        return "\n".join(lines), None
    buttons = []
    if pages > 1:
        buttons.extend([
            InlineKeyboardButton(text="⫷", callback_data=f"status:page:{(page - 2) % pages + 1}"),
            InlineKeyboardButton(
                text=f"{fa_digits(str(page))}/{fa_digits(str(pages))}", callback_data="status:refresh",
            ),
            InlineKeyboardButton(text="⫸", callback_data=f"status:page:{page % pages + 1}"),
        ])
    else:
        buttons.append(InlineKeyboardButton(text="🔄 به‌روزرسانی", callback_data="status:refresh"))
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=[buttons])
