import io
import os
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


def entry(body, level="INFO", module="core.engine"):
    return f"2026-12-01 13:52:25,312 {level} kasumi.{module} {body}\n".encode()


def terminal(monkeypatch, width=80, height=24):
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(dashboard.shutil, "get_terminal_size", lambda: (width, height))
    monkeypatch.setattr(dashboard.time, "time", lambda: 10000)
    return Terminal()


def last_frame(out):
    return re.sub(r"\x1b\[[KJ]", "", out.getvalue().rsplit("\x1b[H", 1)[-1]).replace("\r", "")


def log_file(tmp_path):
    path = tmp_path / "kasumi.log"
    path.touch(mode=0o600)
    return path


def test_live_log_keeps_dashboard_and_footer_above_latest_complete_lines(monkeypatch, tmp_path):
    out = terminal(monkeypatch)
    path = log_file(tmp_path)
    path.write_bytes(entry("旧进程不重播"))
    with dashboard.Screen(out, log=path) as screen:
        screen.draw(SAMPLE, "one", "two", None)
        assert "旧进程" not in last_frame(out)
        with path.open("ab") as stream:
            stream.write(b"".join(entry(f"收到消息 #{n} 群聊 直接 @") for n in range(20)))
            stream.write(entry("读取图片", "WARNING")[:-2])
        screen.draw(SAMPLE, "one", "two", None)
        current = last_frame(out)
        assert "QQ WebSocket" in current and "Ctrl+C" in current
        assert current.index("Ctrl+C") < current.index("实时日志") < current.index("#19")
        assert "13:52:25" in current and "#0 " not in current
        assert "旧进程" not in current and "读取图" not in current
        assert len(current.splitlines()) <= 24
        with path.open("ab") as stream:
            stream.write(entry("读取图片", "WARNING")[-2:])
        screen.draw(SAMPLE, "one", "two", None)
        current = last_frame(out)
        assert "读取图片" in current and "WARN" in current and "�" not in current
        previous = out.tell()
        screen.draw(SAMPLE, "one", "two", None)
        assert out.tell() == previous


def test_log_survives_missing_replacement_and_copy_truncation(monkeypatch, tmp_path):
    out = terminal(monkeypatch)
    path = tmp_path / "kasumi.log"
    with dashboard.Screen(out, log=path) as screen:

        def draw():
            screen.draw(SAMPLE, "one", "two", None)
            return last_frame(out)

        assert "Ctrl+C" in draw()
        log_file(tmp_path).write_bytes(entry("第一条消息"))
        assert "第一条消息" in draw()
        path.write_bytes(entry("文件已截断重写，超过原长度"))
        assert "已截断" in draw() and "第一条" not in last_frame(out)
        path.rename(tmp_path / "old")
        log_file(tmp_path).write_bytes(entry("新进程连接"))
        assert "新进程连接" in draw() and "已截断" not in last_frame(out)
        path.chmod(0o644)
        assert "新进程连接" not in draw()
        path.unlink()
        path.symlink_to(tmp_path / "old")
        assert "已截断" not in draw()
        path.unlink()
        os.mkfifo(path, mode=0o600)
        assert "Ctrl+C" in draw()


def test_log_visibility_controls_and_bounded_model_summary(monkeypatch, tmp_path):
    out = terminal(monkeypatch, 95, 30)
    path = log_file(tmp_path)
    with dashboard.Screen(out, log=path) as screen:
        path.write_bytes(
            b"Traceback raw_secret\n"
            + b"2026-12-01 12:00:00,000 ERROR httpx raw_secret\n"
            + entry("授权 Authorization: Bearer raw_secret")
            + entry("重试 https://cdn.invalid/?sig=raw_secret")
            + entry("连接 \x1b[2J\x1b]52;c;raw_secret\x07")
            + entry("查询 " + "abcde123" * 4)
            + entry(
                "#7 生成完成 model=mini 模型耗时=3858ms 轮次=1 用量返回=1/1 input_tokens=4420 "
                "output_tokens=72 total_tokens=4492 cached_tokens=2310 web_search_calls=0",
                module="runtime.usage",
            )
        )
        screen.draw(SAMPLE, "one", "two", None)
        frame = last_frame(out)
        assert not any(key in frame for key in ("raw_secret", "abcde123", "cdn.invalid", "\x1b"))
        assert all(key in frame for key in ("#7 生成完成", "3858ms", "4420", "72", "2310"))


@pytest.mark.parametrize("size", [(84, 21), (80, 24), (57, 15), (36, 9), (16, 5), (12, 3)])
def test_log_frame_respects_actual_terminal_size(tmp_path, monkeypatch, size):
    width, height = size
    path = log_file(tmp_path)
    out = terminal(monkeypatch, *size)
    with dashboard.Screen(out, log=path) as screen:
        path.write_bytes(entry("模型输入 #3 " + "发言" * 512) * 500)
        screen.draw(SAMPLE, "one", "two", "verify")
        frame = last_frame(out)
        assert len(frame.splitlines()) <= height and "Ctrl+C" in frame and "QQ" in frame
        assert all(dashboard._width(line) < width for line in frame.splitlines())
        if width >= 36:
            assert "模型输入" in frame


def test_redirected_output_does_not_replay_private_log(tmp_path):
    out = io.StringIO()
    path = log_file(tmp_path)
    with dashboard.Screen(out, log=path) as screen:
        path.write_bytes(entry("不要重定向给外部工具"))
        screen.draw(SAMPLE, "one", "two", None)
    assert "实时日志" not in out.getvalue() and "不要重定向" not in out.getvalue()
