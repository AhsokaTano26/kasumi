import asyncio
import socket

import anyio
import dns.asyncquery
import dns.asyncresolver
import dns.message
import dns.rcode
import dns.rdatatype
import dns.rrset
import pytest
from websockets.asyncio.client import connect
from websockets.asyncio.server import serve

from kasumi.runtime.resolver import worker_dns


@pytest.fixture
async def only_numeric(monkeypatch):
    """Fail the test if a client's hostname reaches the OS resolver."""
    loop = asyncio.get_running_loop()
    original = loop.getaddrinfo

    async def guarded(host, port, **options):
        assert host is None or options["flags"] & socket.AI_NUMERICHOST
        return await original(host, port, **options)

    monkeypatch.setattr(loop, "getaddrinfo", guarded)
    return guarded


@pytest.fixture
def queries(monkeypatch):
    sent = []

    async def reply(q, where, **kwargs):
        question = q.question[0]
        kind = dns.rdatatype.to_text(question.rdtype)
        name = str(question.name)
        sent.append((where, name, kind))
        response = dns.message.make_response(q)
        if name == "missing.test.":
            response.set_rcode(dns.rcode.NXDOMAIN)
        elif name == "broken.test." or (name == "v4.test." and kind == "AAAA"):
            raise OSError("network unavailable")
        else:
            address = "192.0.2.9" if kind == "A" else "2001:db8::9"
            response.answer.append(dns.rrset.from_text(name, 60, "IN", kind, address))
        return dns.message.from_wire(response.to_wire())

    monkeypatch.setattr(dns.asyncquery, "udp", reply)
    monkeypatch.setattr(dns.asyncquery, "tcp", reply)
    return sent


async def test_worker_dns_scoped_to_this_loop_and_cached(queries, only_numeric):
    loop = asyncio.get_running_loop()
    original = socket.getaddrinfo
    with worker_dns(None):
        assert loop.getaddrinfo is only_numeric
    with worker_dns("192.0.2.53"):
        assert socket.getaddrinfo is original
        # HTTPX uses AnyIO. WebSocket connection setup uses the event loop directly.
        via_http = await anyio.getaddrinfo("api.test", 443, type=socket.SOCK_STREAM)
        via_loop = await loop.getaddrinfo(b"api.test", 8443, type=socket.SOCK_STREAM)
        assert {r[4][:2] for r in via_http} == {("192.0.2.9", 443), ("2001:db8::9", 443)}
        assert {r[4][:2] for r in via_loop} == {("192.0.2.9", 8443), ("2001:db8::9", 8443)}
        assert sorted(queries) == [
            ("192.0.2.53", "api.test.", "A"),
            ("192.0.2.53", "api.test.", "AAAA"),
        ]
    assert loop.getaddrinfo is only_numeric


async def test_worker_dns_numeric_localhost_and_family(queries, only_numeric):
    loop = asyncio.get_running_loop()
    with worker_dns("2001:db8::53"):
        for host in ("127.0.0.1", "::1", b"127.0.0.1", "localhost"):
            result = await loop.getaddrinfo(host, 80, type=socket.SOCK_STREAM)
            assert result and all(row[4][0] in ("127.0.0.1", "::1") for row in result)
        with pytest.raises(socket.gaierror):
            await loop.getaddrinfo("numeric.test", 80, flags=socket.AI_NUMERICHOST)
        result = await loop.getaddrinfo("api.test", 80, family=socket.AF_INET)
        assert {row[4][0] for row in result} == {"192.0.2.9"}
        assert queries == [("2001:db8::53", "api.test.", "A")]


@pytest.mark.parametrize(
    "host,code", [("missing.test", socket.EAI_NONAME), ("broken.test", socket.EAI_AGAIN)]
)
async def test_dns_failure_never_falls_back_and_restores_loop(queries, only_numeric, host, code):
    loop = asyncio.get_running_loop()
    with pytest.raises(socket.gaierror) as caught, worker_dns("192.0.2.53"):
        await loop.getaddrinfo(host, 443)
    assert caught.value.errno == code
    assert {q[0] for q in queries} == {"192.0.2.53"}
    assert loop.getaddrinfo is only_numeric


async def test_one_failed_family_does_not_lose_other_answer(queries, only_numeric):
    with worker_dns("192.0.2.53"):
        rows = await asyncio.get_running_loop().getaddrinfo("v4.test", 443)
        assert {row[4][0] for row in rows} == {"192.0.2.9"}


async def test_udp_failure_retries_tcp_on_same_dns_only(queries, only_numeric, monkeypatch):
    udp = []

    async def failed(q, where, **kwargs):
        udp.append(where)
        raise OSError("UDP unavailable")

    monkeypatch.setattr(dns.asyncquery, "udp", failed)
    with worker_dns("192.0.2.53"):
        result = await asyncio.get_running_loop().getaddrinfo(
            "api.test", 443, family=socket.AF_INET
        )
        assert {r[4][0] for r in result} == {"192.0.2.9"}
    assert udp == ["192.0.2.53"]
    assert queries == [("192.0.2.53", "api.test.", "A")]


async def test_websocket_uses_only_explicit_udp_resolver(monkeypatch, only_numeric):
    # A real DNS exchange and WebSocket handshake, confined to two loopback ports.
    names = []

    class LocalDNS(asyncio.DatagramProtocol):
        def datagram_received(self, data, addr):
            query = dns.message.from_wire(data)
            name = str(query.question[0].name)
            names.append(name)
            response = dns.message.make_response(query)
            if query.question[0].rdtype == dns.rdatatype.A:
                response.answer.append(dns.rrset.from_text(name, 60, "IN", "A", "127.0.0.1"))
            udp.sendto(response.to_wire(), addr)

    async def welcome(ws):
        await ws.send("hello")

    loop = asyncio.get_running_loop()
    udp, _ = await loop.create_datagram_endpoint(LocalDNS, local_addr=("127.0.0.1", 0))
    try:
        resolver = dns.asyncresolver.Resolver(configure=False)
        resolver.port = udp.get_extra_info("sockname")[1]
        monkeypatch.setattr(dns.asyncresolver, "Resolver", lambda *, configure: resolver)
        async with serve(welcome, "127.0.0.1", 0) as server:
            port = server.sockets[0].getsockname()[1]
            with worker_dns("127.0.0.1"):
                async with connect(f"ws://gateway.test:{port}", proxy=None) as ws:
                    assert await ws.recv() == "hello"
        assert names == ["gateway.test.", "gateway.test."]
    finally:
        udp.close()
