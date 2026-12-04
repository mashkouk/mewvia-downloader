import time

import pytest

from app.ui import status_board
from app.ui.progress import render_activity_bar, render_progress_bar


@pytest.fixture(autouse=True)
def _clean_registry():
    status_board.clear()
    yield
    status_board.clear()


def _stats(**overrides):
    values = dict(
        cpu=12.5, ram=38.2, disk_free=24 * 1024 ** 3,
        dl_speed=0.0, ul_speed=13.9 * 1024 ** 2, uptime=2 * 86400 + 3600,
    )
    values.update(overrides)
    return status_board.Stats(**values)


def _task(**overrides):
    values = dict(
        key="t1", name="movie-2026-1080p.mkv", title="⬆️ ارسال فایل", upload=True,
        started=time.monotonic() - 64, done=890 * 1024 ** 2, total=1434 * 1024 ** 2,
    )
    values.update(overrides)
    return status_board.Task(**values)


def test_progress_bar_uses_twelve_cells_and_partial_blocks():
    bar = render_progress_bar(62)
    assert bar.startswith("[") and bar.endswith("۶۲٪")
    assert "■" in bar and "□" in bar
    assert any(block in bar for block in "▤▥▦▧▨▩")


def test_progress_bar_edges_are_exact():
    assert render_progress_bar(0) == "[□□□□□□□□□□□□]  ۰٪"
    assert render_progress_bar(100) == "[■■■■■■■■■■■■]  ۱۰۰٪"


def test_activity_bar_stays_twelve_cells():
    for step in range(15):
        assert len(render_activity_bar(step)) == 12


def test_task_card_shows_progress_speed_and_eta():
    text = status_board.render_task(_task())
    assert "movie-2026-1080p.mkv" in text
    assert "۶۲٪" in text
    assert "آپلود به تلگرام" in text
    assert "سرعت" in text
    assert "باقی‌مانده" in text
    assert "┖" in text


def test_waiting_card_has_no_fake_progress():
    text = status_board.render_task(_task(done=1434 * 1024 ** 2))
    assert "در انتظار تأیید تلگرام" in text
    assert "٪" not in text
    assert "سرعت" not in text


def test_status_lists_tasks_and_server_stats():
    tasks = [_task(key=f"t{i}", name=f"file-{i}.mkv") for i in range(5)]
    text, keyboard = status_board.render_status(tasks, _stats())
    assert "وضعیت ربات" in text and "آمار سرور" in text
    assert "تسک‌ها" in text and "آپتایم" in text
    assert keyboard is not None
    assert len(keyboard.inline_keyboard[0]) == 3
    assert "۱/۲" in keyboard.inline_keyboard[0][1].text


def test_status_without_tasks_has_no_keyboard():
    text, keyboard = status_board.render_status([], _stats())
    assert "تسک فعالی وجود ندارد" in text
    assert keyboard is None


def test_registry_lifecycle():
    task = _task(key="job")
    status_board.add(task)
    status_board.update("job", 1234, 4096)
    current = status_board.snapshot()
    assert current and current[0].done == 1234 and current[0].total == 4096
    status_board.remove("job")
    assert status_board.snapshot() == []
