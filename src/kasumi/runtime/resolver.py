"""Optional DNS for Kasumi's asyncio clients, scoped to the worker's event loop."""

import asyncio
import logging
import socket
from contextlib import contextmanager
from ipaddress import ip_address

log = logging.getLogger(__name__)


async def _addresses(resolver, name: str, family: int) -> list[str]:
    import dns.exception
    import dns.resolver

    kinds = {
        socket.AF_INET: ("A",),
        socket.AF_INET6: ("AAAA",),
        socket.AF_UNSPEC: ("A", "AAAA"),
    }.get(family)
    if not kinds:
        raise socket.gaierror(socket.EAI_FAMILY, "Unsupported address family")
    if name.rstrip(".").lower() == "localhost":
        return ["127.0.0.1" if kind == "A" else "::1" for kind in kinds]

    async def lookup(kind):
        try:
            return await resolver.resolve(name, kind, search=False, lifetime=1.5)
        except (dns.exception.Timeout, dns.resolver.NoNameservers, OSError):
            # Stay on the same server even if the UDP path is unavailable.
            log.debug("Kasumi DNS · %s 查询暂时失败，向同一服务器改用 TCP", kind)
            return await resolver.resolve(name, kind, search=False, tcp=True, lifetime=1.5)

    # An unavailable AAAA lookup must not discard a working IPv4 answer (or vice versa).
    answers = await asyncio.gather(*(lookup(kind) for kind in kinds), return_exceptions=True)
    addresses = []
    temporary = False
    for answer in answers:
        if isinstance(answer, (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer)):
            continue
        if isinstance(answer, (dns.exception.DNSException, OSError)):
            temporary = True
        elif isinstance(answer, BaseException):
            raise answer
        else:
            addresses.extend(record.address for record in answer)
    if addresses:
        return addresses
    if temporary:
        log.warning("Kasumi DNS 解析暂时失败，未回退系统解析")
        raise socket.gaierror(socket.EAI_AGAIN, "DNS lookup failed")
    raise socket.gaierror(socket.EAI_NONAME, "No address for host")


@contextmanager
def worker_dns(server: str | None):
    if not server:
        yield
        return

    import dns.asyncresolver
    import dns.resolver

    resolver = dns.asyncresolver.Resolver(configure=False)
    resolver.nameservers = [server]
    resolver.timeout = 1.0
    resolver.cache = dns.resolver.LRUCache(max_size=256)
    loop = asyncio.get_running_loop()
    original = loop.getaddrinfo

    async def getaddrinfo(host, port, *, family=0, type=0, proto=0, flags=0):
        options = dict(family=family, type=type, proto=proto, flags=flags)
        if host is None or flags & socket.AI_NUMERICHOST:
            return await original(host, port, **options)
        name = host.decode("ascii") if isinstance(host, bytes) else host
        try:
            ip_address(name)
        except ValueError:
            addresses = await _addresses(resolver, name, family)
        else:
            addresses = [name]

        # Keep service/port and sockaddr handling native, without a second DNS lookup.
        options["flags"] |= socket.AI_NUMERICHOST
        results = []
        for address in addresses:
            results.extend(await original(address, port, **options))
        return results

    # HTTPX/AnyIO and websockets use this loop. Leave socket and other loops alone.
    loop.getaddrinfo = getaddrinfo
    try:
        log.info("Kasumi DNS · %s · 不回退系统解析", server)
        yield
    finally:
        loop.getaddrinfo = original
