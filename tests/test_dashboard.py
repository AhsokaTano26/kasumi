import io
import re
import unicodedata

import pytest

from kasumi import dashboard

SAMPLE = {
    "time": 9999,
    "status": "ready",
    "foreground": 2,
    "background": 1,
    "stats": {
        "started": 6028,
        "ack": 9979,
        "received": 287,
        "sent": 89,
        "calls": 82,
        "failed": 1,
        "last_ms": 3208,
        "measured": 85,
        "input": 118600,
        "output": 4800,
        "tokens": 123400,
        "peak_mib": 129,
        "searches": 7,
    },
}


def frame(width=80, height=24, *, data=SAMPLE, phase=None, color=False):
    return dashboard.render(
        data,
        current="20261215-013105-01234567",
        previous="20261215-010000-11111111",
        phase=phase,
        width=width,
        height=height,
        now=10000,
        color=color,
    )


def test_dashboard_summarizes_current_instance_and_heartbeat():
    panel = frame()
    assert "Kasumi" in panel and "Ctrl+C" in panel
    assert "QQ WebSocket" in panel and "在线" in panel and "21 秒" in panel
    for text in (
        "01:06:12",
        "287",
        "89",
        "3,208 ms",
        "123,400",
        "129 MiB",
        "前台 2",
        "后台 1",
        "20261215-013105-01234567",
        "20261215-010000-11111111",
    ):
        assert text in panel
    assert "\x1b" not in panel and "\x1b[" in frame(color=True)
    assert "检查源码" in frame(phase="source")
    assert "回滚" in frame(data={}, phase="recover")
    assert "在线" not in frame(data={})
    assert "确认" in frame(data={"status": "ready", "stats": {}})


def test_dashboard_reports_numeric_cached_read_ratio_for_current_gateway():
    stats = SAMPLE["stats"] | {"cache_input": 20_000, "cached": 12_345}
    assert "缓存命中 61.7%  读取 12,345 / 20,000" in frame(data=SAMPLE | {"stats": stats})
    assert "缓存命中 –" in frame()


@pytest.mark.parametrize("size", [(130, 50), (80, 24), (64, 18), (45, 12), (26, 7), (15, 3)])
def test_resizing_keeps_control_visible_without_scroll_or_wrapping(size):
    width, height = size
    text = re.sub(r"\x1b\[[0-9;]*m", "", frame(width, height, color=True))
    assert "Ctrl+C" in text and "QQ" in text
    assert len(text.splitlines()) <= height
    for line in text.splitlines():
        assert sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in line) < width


class Terminal(io.StringIO):
    def isatty(self):
        return True


def test_screen_restores_cursor_on_error_and_honors_no_color(monkeypatch):
    out = Terminal()
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("NO_COLOR", "1")
    with pytest.raises(KeyboardInterrupt), dashboard.Screen(out) as screen:
        screen.draw(SAMPLE, "one", "two", None)
        raise KeyboardInterrupt
    text = out.getvalue()
    assert "\x1b[?25l" in text and "\x1b[?25h" in text
    assert "\x1b[?1049h" in text and "\x1b[?1049l" in text
    assert "38;5;" not in text


def test_noninteractive_stream_is_plain_and_does_not_spam():
    out = io.StringIO()
    with dashboard.Screen(out) as screen:
        for _ in range(20):
            screen.draw(SAMPLE, "one", "two", None)
    assert "\x1b" not in out.getvalue()
    assert out.getvalue().count("Ctrl+C") == 1 and "QQ" in out.getvalue()
