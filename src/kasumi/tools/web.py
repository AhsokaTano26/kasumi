"""Read a URL present in the current question, with an exact operator-approved origin."""

import asyncio
import ipaddress
import re
import socket
from html.parser import HTMLParser
from urllib.parse import urlsplit

import httpx

from kasumi.config import Options

MAX_PAGE = 1_000_000
transport = httpx.AsyncHTTPTransport


class Query(Options):
    url: str


def extract(question: str, hosts: list[str]) -> list[str]:
    urls = []
    if not hosts:
        return urls
    for token in re.findall(r"""https://[^\s<>\[\]"'（）()，。！？《》]+""", question):
        raw = token.rstrip(".,!?;:")
        if len(raw) > 2048 or "\\" in raw or not raw.isprintable():
            continue
        try:
            url = urlsplit(raw)
            if url.hostname not in hosts or url.username is not None or url.port not in (None, 443):
                continue
            if (
                url.query
                or url.fragment
                or url.netloc.lower() not in (url.hostname, url.hostname + ":443")
            ):
                continue
            if httpx.URL(raw).host != url.hostname:
                continue
        except (ValueError, httpx.InvalidURL):
            continue
        if raw not in urls:
            urls.append(raw)
        if len(urls) >= 4:
            break
    return urls


class Page(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"style", "script", "noscript", "template", "svg"}:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in {"style", "script", "noscript", "template", "svg"}:
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(" ".join(data.split()))


async def addresses(host: str) -> list[str]:
    items = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(x[4][0] for x in items))


async def read(raw: str) -> str:
    url = httpx.URL(raw)
    locations = await addresses(url.host)
    if not locations:
        raise ValueError
    for address in locations:
        ip = ipaddress.ip_address(address)
        if (
            not ip.is_global
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_loopback
            or ip.is_link_local
        ):
            raise ValueError
    # Resolve only once. Verify the original TLS hostname on this connection.
    target = url.copy_with(host=locations[0])
    headers = {
        "Host": url.host,
        "Accept-Encoding": "identity",
        "Accept": "text/html,text/plain,application/xhtml+xml",
    }
    async with httpx.AsyncClient(
        transport=transport(), trust_env=False, follow_redirects=False, timeout=6
    ) as client:
        async with client.stream(
            "GET", target, headers=headers, extensions={"sni_hostname": url.host}
        ) as result:
            mime = result.headers.get("content-type", "").split(";")[0].lower()
            if (
                result.status_code != 200
                or mime not in {"text/html", "text/plain", "application/xhtml+xml", "text/markdown"}
                or result.headers.get("content-encoding", "identity").lower() != "identity"
            ):
                raise ValueError
            buf = bytearray()
            async for part in result.aiter_bytes(65536):
                if len(buf) + len(part) > MAX_PAGE:
                    raise ValueError
                buf.extend(part)
            charset = result.encoding or "utf-8"
    text = buf.decode(
        charset
        if charset.lower() in {"utf-8", "gbk", "gb2312", "gb18030", "big5", "iso-8859-1"}
        else "utf-8",
        errors="replace",
    )
    if mime in {"text/html", "application/xhtml+xml"}:
        parser = Page()
        parser.feed(text)
        text = "\n".join(filter(None, parser.parts))
    return f"[{url.host} · {mime}]\n" + text
