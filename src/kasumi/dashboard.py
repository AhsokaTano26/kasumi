"""Fixed terminal status with a bounded live log below the controls."""

import os
import shutil
import time
import unicodedata
from pathlib import Path
from typing import TextIO

from kasumi.metrics import cache_cost_label, cache_label
from kasumi.panel_log import LogFeed

LOGO = (
    r" _  __    _    ____  _   _ __  __ ___      .       + ",
    r"| |/ /   / \  / ___|| | | |  \/  |_ _|         /\_/\ ",
    r"| ' /   / _ \ \___ \| | | | |\/| || |     *   ( o.o )",
    r"| . \  / ___ \ ___) | |_| | |  | || |          > ^ < ",
    r"|_|\_\/_/   \_\____/ \___/|_|  |_|___|     +        .",
)

PHASES = {
    "prepare": "准备启动",
    "source": "检查源码与远端更新",
    "edit": "根据已批准的需求改码",
    "test": "在副本中检查改动",
    "build": "构建独立版本",
    "check": "检查配置",
    "drain": "等待当前任务完成",
    "backup": "备份状态库",
    "switch": "切换实例",
    "verify": "确认连接稳定",
    "cleanup": "整理旧版本和自动备份",
    "recover": "正在回滚",
    "stop": "正在停止",
}
STATES = {"ready": "在线", "connecting": "连接中", "stopping": "收尾中"}


def _width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in s)


def _clip(s: str, columns: int) -> str:
    if _width(s) <= columns:
        return s
    for index, char in enumerate(s):
        columns -= _width(char)
        if columns < 1:
            return s[:index] + "…"
    return s


def _uptime(seconds: int) -> str:
    hours, seconds = divmod(max(0, seconds), 3600)
    minutes, seconds = divmod(seconds, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"


def render(
    data: dict,
    *,
    current: str,
    previous: str,
    phase: str | None,
    width: int,
    height: int,
    now: int,
    color: bool,
) -> str:
    columns = max(1, min(width - 1, 84))
    inset = "  " if columns >= 50 else ""
    room = columns - len(inset) * 2
    stats = data.get("stats", {})
    state = data.get("status")
    label = STATES.get(state, "等待就绪" if phase else "状态未知")
    activity = PHASES.get(phase, "发布中") if phase is not None else ""
    rows = []

    def line(left: str, right: str = "", tone: int = 0):
        gap = room - _width(left) - _width(right)
        if right and gap >= 2:
            left += " " * gap + right
        text = inset + _clip(left, room)
        if color and tone:
            text = f"\x1b[1;38;5;{tone}m{text}\x1b[0m"
        return text

    def number(key: str):
        value = stats.get(key)
        return f"{value:,}" if value is not None else "–"

    uptime = _uptime(now - stats["started"]) if stats.get("started") else "--:--:--"
    clock = time.strftime("%H:%M:%S", time.localtime(now))
    status = "QQ WebSocket" if room >= 28 else "QQ"
    head = line(f"{status}  {label}", f"运行 {uptime}", 84 if state == "ready" else 221)
    foot = line("Ctrl+C  停止 Kasumi 并退出", clock, 218)
    if height <= 2:
        return "\n".join([head, foot][-max(1, height) :])
    large = height >= 19 and room >= 54
    if large:
        for art, tone in zip(LOGO, (225, 218, 212, 211, 210), strict=True):
            rows.append(line(art.rstrip(), tone=tone))
        rows.append("")
    elif height >= 8:
        rows.append(line("*  K A S U M I  *", "QQ Bot", 212))
    rows.append(head)
    if activity:
        rows.append(line(f"> {activity}", tone=221))
    if height >= 11:
        rows.append(line("─" * room, tone=244))
    ack = stats.get("ack")
    beat = f"{max(0, now - ack)} 秒前" if ack else "待确认"
    freshness = f"{max(0, now - data['time'])} 秒前" if data.get("time") else "–"
    peak = f"{number('peak_mib')} MiB" if stats.get("peak_mib") else "–"
    last = f"{number('last_ms')} ms" if stats.get("calls") else "–"
    tokens = number("tokens") if stats.get("measured") else "–"
    rows.extend(
        (
            line(f"版本   {current or '–'}", f"上版 {previous or '–'}"),
            line(f"心跳   QQ 确认 {beat}", f"状态更新 {freshness}"),
            line(
                f"任务   前台 {data.get('foreground', '–')}    后台 {data.get('background', '–')}",
                f"进程峰值 {peak}",
            ),
            line(f"消息   收到 {number('received')}    发出 {number('sent')}", "本次运行"),
            line(f"模型   调用 {number('calls')}    失败 {number('failed')}", f"最近耗时 {last}"),
            line(f"Token  {tokens}", f"输入 {number('input')}   输出 {number('output')}"),
            line(f"搜索   {number('searches')} 次", cache_label(stats)),
        )
    )
    if len(rows) + 2 <= height and (cost := cache_cost_label(stats)):
        rows.append(line(cost))
    if len(rows) + 2 <= height:
        rows.append(line("─" * room, tone=244))
    return "\n".join([*rows[: height - 1], foot])


def _log_rows(
    records: tuple[tuple[str, str, str], ...], width: int, space: int, color: bool
) -> list[str]:
    columns = max(1, min(width - 1, 144))
    inset = "  " if columns >= 50 else ""
    room = columns - 2 * len(inset)
    rows = []
    if space >= 2:
        title = "实时日志 "
        rows.append(inset + _clip(title + "─" * max(0, min(room, 80) - _width(title)), room))
    if not records:
        rows.append(inset + _clip("等待本次运行的日志…", room))
        return rows
    for stamp, level, body in records[-(space - len(rows)) :]:
        tag = {"DEBUG": "DBG", "WARNING": "WARN", "ERROR": "ERR", "CRITICAL": "CRIT"}.get(
            level, level
        ).ljust(4)
        prefix = f"{stamp} {tag}  " if room >= 32 else (f"{tag} " if room >= 18 else "")
        text = _clip(prefix + body, room)
        if color:
            tone = {"DEBUG": 244, "INFO": 252, "WARNING": 221, "ERROR": 203, "CRITICAL": 196}[level]
            text = f"\x1b[38;5;{tone}m{text}\x1b[0m"
        rows.append(inset + text)
    return rows


class Screen:
    def __init__(self, stream: TextIO, *, log: Path | None = None):
        self.stream = stream
        self.tty = stream.isatty() and os.environ.get("TERM") != "dumb"
        self.color = self.tty and "NO_COLOR" not in os.environ
        self.feed = LogFeed(log) if self.tty and log is not None else None
        self.last = None

    def _write(self, text: str):
        self.stream.write(text)
        self.stream.flush()

    def __enter__(self):
        if self.tty:
            self._write("\x1b[?1049h\x1b[?25l\x1b[2J")
        return self

    def __exit__(self, *_):
        if self.tty:
            self._write("\x1b[0m\x1b[?25h\x1b[?1049l")

    def draw(self, data: dict, current: str, previous: str, phase: str | None):
        now = int(time.time())
        width, height = shutil.get_terminal_size() if self.tty else (80, 24)
        state = (current, previous, phase, data.get("status"))
        records = self.feed.latest() if self.feed else ()
        signature = (state, width, height, now, records) if self.tty else state
        if signature == self.last:
            return
        plain_update = self.last is not None and not self.tty
        self.last = signature
        if plain_update:
            status = STATES.get(data.get("status"), "等待就绪")
            self._write(
                f"Kasumi · QQ {status} · {current or '–'} · {PHASES.get(phase, '运行中')}\n"
            )
            return
        # Keep the status and stop hint pinned above a scrolling log window.
        logs = self.feed is not None and height >= 5
        panel_height = height
        if logs and height < 20:
            panel_height = height - (3 if height >= 8 else 2)
        content = render(
            data,
            current=current,
            previous=previous,
            phase=phase,
            width=width,
            height=panel_height,
            now=now,
            color=self.color,
        )
        if logs:
            space = height - content.count("\n") - 1
            content += "\n" + "\n".join(_log_rows(records, width, space, self.color))
        if self.tty:
            self._write("\x1b[H" + content.replace("\n", "\x1b[K\r\n") + "\x1b[J")
        else:
            self._write(content + "\n")
