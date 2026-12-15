"""Translate the QQ downloader's fixed failure labels without forwarding a URL or exception."""

import re
from dataclasses import dataclass

_SIZE = re.compile(
    r"超过大小上限 上限=([0-9]{1,8})B"
    r"(?: 已读=([0-9]{1,9})B(?: 声明=([0-9]{1,12})B)?)?"
)
_TIMEOUTS = {"连接超时", "读取超时", "写入超时", "连接池等待超时", "请求超时", "下载超时"}
_LABELS = {
    "地址无效": "address",
    "地址未获允许": "address",
    "响应为空": "empty",
    "同群原图校验失败": "integrity",
    "格式不支持": "format",
    "连接失败": "network",
    "读取中断": "network",
    "写入中断": "network",
    "远端协议错误": "network",
    "请求异常": "network",
}


@dataclass(frozen=True)
class ImageFailure:
    kind: str
    limit_bytes: int = 0
    read_bytes: int = 0  # Only a lower bound, since the download stopped immediately.
    declared_bytes: int = 0
    http_status: int = 0

    @classmethod
    def parse(cls, label: str):
        if m := _SIZE.fullmatch(label):
            return cls("size", int(m[1]), int(m[2] or 0), int(m[3] or 0))
        if m := re.fullmatch(r"HTTP=([1-5][0-9]{2})", label):
            return cls("http", http_status=int(m[1]))
        if label in _TIMEOUTS:
            return cls("timeout")
        return cls(_LABELS.get(label, "unknown"))


def image_notice(failures: list[ImageFailure], *, partial: bool) -> str:
    intro = "部分图片没能读取。" if partial else "这次没能读取图片。"
    for failure in failures:
        if failure.kind == "size":
            n = failure.limit_bytes
            size = f"{n // 1_000_000} MB" if n and not n % 1_000_000 else f"{n:,} 字节"
            return intro + f"有图片超过单张 {size} 的大小限制，请压缩后再发。"
    if failures and all(f.kind == "format" for f in failures):
        return intro + "无法识别图片格式，请转成 PNG、JPEG 或 WebP 再发。"
    if failures and all(f.kind == "timeout" for f in failures):
        return intro + "图片下载重试后仍然超时，请稍后再试。"
    if failures and all(f.http_status in (403, 404, 410) for f in failures):
        return intro + "图片链接无法访问，请直接发送图片。"
    return intro + "请稍后再试。"
