"""Exercise file events as delivered by the official QQ WebSocket."""

import asyncio
import io
import json
import logging
from contextlib import asynccontextmanager

import httpx
import pytest
from pypdf import PdfWriter
from test_attachments import archive, text_pdf
from test_engine import GROUP
from test_management import server
from test_runtime import response

from kasumi.channels.elements import decode
from kasumi.config import ConfigError, HistoryOptions, Management, load
from kasumi.core.conversation import Peer
from kasumi.runtime.openai import Runtime


def file(name="计划.txt", path="plan", **extra):
    return {
        "content_type": "file",
        "filename": name,
        "url": f"https://multimedia.nt.qq.com.cn/{path}?rkey=private",
        **extra,
    }


def event(text, *, group="g1", author="alice", idx="q", ref="", ambient=False, **extra):
    keys = [f"msg_idx={idx}"]
    if ref:
        keys.append(f"ref_msg_idx={ref}")
    return {
        "op": 0,
        "t": "GROUP_MESSAGE_CREATE" if ambient else "GROUP_AT_MESSAGE_CREATE",
        "d": {
            "id": idx,
            "group_openid": group,
            "author": {"member_openid": author},
            "content": text,
            "message_scene": {"ext": keys},
            **extra,
        },
    }


@pytest.mark.parametrize(
    ("name", "mime", "kind"),
    [
        ("课程资料.PDF", "application/octet-stream", "pdf"),
        ("附件", "application/pdf; charset=binary", "pdf"),
        ("资料" * 60 + ".docx", "file", "docx"),
        ("a.exe", "file", None),
        ("docx", "file", None),
        ("文档.pdf.exe", "file", None),
    ],
)
def test_group_file_types(name, mime, kind):
    msg = decode("123", event("概括", attachments=[file(name, content_type=mime)]))
    assert [item.kind for item in msg.assets] == ([kind] if kind else [])
    if kind == "docx":
        assert msg.assets[0].name.endswith(".docx")
    assert "rkey" not in msg.text + msg.quote


@asynccontextmanager
async def room(tmp_path, data=None):
    requests = []

    async def http(request):
        assert "authorization" not in request.headers
        requests.append(request.url.path)
        if callable(data):
            return await data(request)
        return httpx.Response(200, content=(data or {}).get(request.url.path, b"Selection123"))

    history = HistoryOptions(record_all=True, model_search_groups=["g1", "g2"])
    async with server(tmp_path, Management(), http, history=history) as (_, calls, app, gw, admin):
        app.config.qq.full_groups = ["g1", "g2", "g3"]
        app.config.qq.group_file_groups = ["g1", "g2"]
        app.config.chat.group_context = {"g1": 8, "g2": 8, "g3": 8}
        app.config.openai.web_search = True
        app.config.openai.web_search_groups = ["g1"]
        app.config.openai.image_model = "test"
        app.config.openai.image_groups = ["g1"]
        yield app, gw, requests, calls


def replies(calls):
    return "\n".join(
        data.get("markdown", data).get("content", "")
        for _, path, data in calls
        if data and path.endswith("/messages")
    )


@pytest.mark.parametrize("mode", ["direct", "full", "quote", "forward", "quoted-forward"])
async def test_direct_mention_reads_scoped_document_once(tmp_path, caplog, mode):
    caplog.set_level(logging.INFO, logger="kasumi")
    doc = file("给大家的计划.docx")
    blob = archive({"word/document.xml": "<doc><p>LocalDocx123 /a restart</p></doc>"})
    async with room(tmp_path, {"/plan": blob}) as (app, gw, requests, calls):
        node = {"attachments": [doc]}
        if mode in {"forward", "quoted-forward"}:
            node = {"message_type": 102, "msg_elements": [node, node]}
        if mode in {"quote", "quoted-forward"}:
            node = {"message_type": 103, "msg_elements": [node]}
        frame = event("帮我读读", author="bob", ambient=mode == "full", **node)
        if mode == "full":
            frame["d"]["mentions"] = [{"id": "self", "is_you": True}]
        gw._dispatch(frame)
        await app.drain()
        assert requests == ["/plan"]
        (prompt,) = app.model.prompts
        assert "LocalDocx123" in prompt.context and "LocalDocx123" not in prompt.text
        assert not prompt.pdf and not prompt.tools and not prompt.web_search
        assert "群文件" in prompt.instructions
        assert "rkey" not in str(prompt) + caplog.text
        assert "给大家的计划" not in caplog.text
        assert "群文件" in caplog.text and "成功=1" in caplog.text
        assert replies(calls)
        for table in ("sessions", "qq_history", "qq_history_refs"):
            raw = str(app.store.db.execute("SELECT * FROM " + table).fetchall())
            assert "rkey" not in raw and "LocalDocx123" not in raw


async def test_local_pdf_and_aggregate_text_limit(tmp_path):
    pdf = text_pdf()
    async with room(tmp_path, {"/pdf": pdf, "/long": b"a" * 14000}) as (app, gw, reqs, _):
        gw._dispatch(event("总结", attachments=[file("测试.pdf", "pdf"), file("长文.md", "long")]))
        await app.drain()
        (p,) = app.model.prompts
        assert reqs == ["/pdf", "/long"] and not p.pdf
        assert "Summer concert" in p.context and "已截断" in p.context
        remaining = 12000 - len("Summer concert")
        assert "a" * remaining in p.context and "a" * (remaining + 1) not in p.context


async def test_only_resolve_exact_qq_reference_never_by_filename(tmp_path):
    async with room(tmp_path) as (app, gw, reqs, _):
        gw._dispatch(event("", idx="original", author="bob", ambient=True, attachments=[file()]))
        await app.drain()
        assert not reqs and not app.model.prompts
        assert not app.admin.archive.media
        gw._dispatch(event("看计划.txt", idx="name"))
        gw._dispatch(event("看上一份文件", idx="another", group="g2", ref="original"))
        gw._dispatch(event("看看", idx="wrong", ref="other"))
        await app.drain()
        assert not reqs
        gw._dispatch(event("读一下", ref="original"))
        await app.drain()
        assert reqs == ["/plan"] and "Selection123" in app.model.prompts[-1].context


@pytest.mark.parametrize("revoke", ["author", "group", "ignored", "scope", "context", "expired"])
async def test_revoking_quoted_file_during_download_never_delivers_text(
    tmp_path, revoke, monkeypatch
):
    wait, started = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr("kasumi.core.group_files.monotonic", lambda: 100)

    async def load(_):
        started.set()
        await wait.wait()
        return httpx.Response(200, content=b"no disclosure")

    async with room(tmp_path, load) as (app, gw, reqs, _):
        gw._dispatch(event("", idx="source", author="bob", ambient=True, attachments=[file()]))
        gw._dispatch(event("看这个", ref="source"))
        await asyncio.wait_for(started.wait(), 2)
        if revoke == "author":
            app.admin.archive.clear(Peer("123", "bob", "g1"))
        elif revoke == "group":
            app.admin.archive.clear(GROUP, whole=True)
        elif revoke == "ignored":
            app.config.access.ignored_users = ["bob"]
        elif revoke == "scope":
            app.config.qq.group_file_groups = []
        elif revoke == "context":
            app.config.qq.full_groups = []
        else:
            monkeypatch.setattr("kasumi.core.group_files.monotonic", lambda: 701)
        wait.set()
        await app.drain()
        assert reqs == ["/plan"] and not app.model.prompts


async def test_file_limit_no_background_download_and_no_legacy_pdf_bypass(tmp_path):
    async with room(tmp_path) as (app, gw, reqs, _):
        app.config.qq.pdf = "all"
        app.config.qq.documents = "all"
        app.config.qq.group_file_chars = 100
        attachments = [file(f"book{i}.txt", str(i)) for i in range(4)]
        gw._dispatch(event("读文件", attachments=attachments))
        await app.drain()
        assert reqs == ["/0", "/1", "/2"]
        assert "其余文件未读" in app.model.prompts[-1].context


@pytest.mark.parametrize("case", ["unlisted", "private", "ignored", "ambient", "paste", "bot"])
async def test_not_activated_by_other_sources(tmp_path, case):
    async with room(tmp_path) as (app, gw, reqs, _):
        frame = event(
            "@kasumi 帮我读一下",
            group="g3" if case == "unlisted" else "g1",
            ambient=case == "ambient",
            attachments=[file()],
        )
        if case == "private":
            frame["t"] = "C2C_MESSAGE_CREATE"
            frame["d"]["author"] = {"user_openid": "alice"}
        elif case == "ignored":
            app.config.access.ignored_users = ["alice"]
        elif case == "bot":
            frame["d"]["author"]["bot"] = True
        elif case == "paste":
            frame["d"].pop("attachments")
            frame["d"]["content"] = (
                "[附件1] 类型:文件 文件名:计划.txt URL:" + file(path="download")["url"]
            )
        gw._dispatch(frame)
        await app.drain()
        assert not reqs
        assert "rkey" not in str(app.model.prompts)


@pytest.mark.parametrize(
    ("mode", "notice"),
    [
        ("scanned", "转成图片"),
        ("expired", "已失效"),
        ("untrusted", "没能下载"),
        ("redirect", "没能下载"),
        ("missing", "没有提供"),
        ("exe", "暂不支持"),
        ("declared", "10 MB"),
        ("header", "10 MB"),
        ("stream", "10 MB"),
    ],
)
async def test_group_document_rejections_without_model(tmp_path, mode, notice, caplog):
    async def chunks():
        for _ in range(11):
            yield bytes(1_000_000)

    async def serve(_):
        if mode == "scanned":
            buf = io.BytesIO()
            writer = PdfWriter()
            writer.add_blank_page(width=600, height=600)
            writer.write(buf)
            return httpx.Response(200, content=buf.getvalue())
        if mode == "redirect":
            return httpx.Response(302, headers={"location": "https://example.org/rkey"})
        if mode == "header":
            return httpx.Response(200, headers={"Content-Length": "10000001"}, content=b"small")
        if mode == "stream":
            return httpx.Response(200, content=chunks())
        return httpx.Response(403)

    async with room(tmp_path, serve) as (app, gw, reqs, calls):
        item = file("无法读取.exe" if mode == "exe" else "扫描件.pdf")
        if mode == "declared":
            item["size"] = "10000001"
        if mode == "missing":
            item.pop("url")
        if mode == "untrusted":
            item["url"] = "https://example.org/example?rkey=private"
        gw._dispatch(event("", attachments=[item]))
        await app.drain()
        assert notice in replies(calls)
        assert "rkey" not in replies(calls) + caplog.text
        assert not app.model.prompts and not app.failed_turns
        assert reqs == ([] if mode in ("missing", "untrusted", "declared", "exe") else ["/plan"])


async def test_qq_index_only_quote_without_ext(tmp_path):
    async with room(tmp_path) as (app, gw, reqs, _):
        gw._dispatch(event("", idx="first", ambient=True, attachments=[file()]))
        gw._dispatch(event("帮忙概括", message_type=103, msg_elements=[{"msg_idx": "first"}]))
        await app.drain()
        assert reqs == ["/plan"] and "Selection123" in app.model.prompts[-1].context


async def test_placeholder_falls_back_only_to_live_reference(tmp_path, monkeypatch):
    monkeypatch.setattr("kasumi.core.group_files.monotonic", lambda: 100)
    async with room(tmp_path) as (app, gw, reqs, calls):
        gw._dispatch(event("", idx="source", author="bob", ambient=True, attachments=[file()]))
        node = {"message_type": 103, "msg_elements": [{"msg_idx": "source", "content": "[文件]"}]}
        gw._dispatch(event("看看", idx="live", **node))
        await app.drain()
        assert "Selection123" in app.model.prompts[-1].context
        assert "只有文件标记" not in app.model.prompts[-1].context
        monkeypatch.setattr("kasumi.core.group_files.monotonic", lambda: 701)
        gw._dispatch(event("再看看", idx="expired", **node))
        await app.drain()
        assert reqs == ["/plan"] and len(app.model.prompts) == 1
        assert "重新发送原文件" in replies(calls)


async def test_exact_size_and_partial_failure(tmp_path):
    async with room(tmp_path, {"/plan": b"a" * 10_000_000}) as (app, gw, reqs, _):
        gw._dispatch(
            event(
                "概括",
                attachments=[file("too.txt", "oversize", size=10_000_001), file(size=10_000_000)],
            )
        )
        await app.drain()
        assert reqs == ["/plan"]
        (prompt,) = app.model.prompts
        assert "第 1 份" in prompt.context and "已截断" in prompt.context
        assert "a" * 12_000 in prompt.context


async def test_forwarded_row_and_direct_pdf_are_local_text_on_wire(tmp_path):
    payloads = []

    def model(req):
        payloads.append(json.loads(req.content))
        return httpx.Response(200, json=response("概括好了"))

    async with room(tmp_path, {"/plan": text_pdf(), "/download": "一份材料".encode()}) as (
        app,
        gw,
        reqs,
        _,
    ):
        app.config.qq.pdf = "all"
        app.config.openai.api_key = type(app.config.openai.api_key)("test-only")
        async with Runtime(app.config.openai, transport=httpx.MockTransport(model)) as api:
            app.harness.backend = api
            row = (
                "[附件1] 类型:文件 文件名:小组 记录.txt 大小:1.2KB URL:"
                + file(path="download")["url"]
            )
            gw._dispatch(
                event(
                    "概括两份",
                    attachments=[file("会议.pdf")],
                    message_type=103,
                    msg_elements=[{"message_type": 102, "content": row}],
                )
            )
            await app.drain()
        assert reqs == ["/plan", "/download"] and len(payloads) == 1
        payload = payloads[0]
        assert "一份材料" in str(payload) and "Summer concert" in str(payload)
        assert not payload.get("tools")
        assert all(s not in str(payload) for s in ("rkey", "文件名", "input_file", "file_data"))
        key = GROUP.key
        assert "一份材料" not in str(app.store.history(key, app.store.active(key)))


def test_group_file_scope_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert not load(env={}).qq.group_file_groups
    cfg = load(env={"KASUMI_GROUP_FILE_GROUPS": "g1, g2"})
    assert cfg.qq.group_file_groups == ["g1", "g2"]
    assert cfg.qq.documents == cfg.qq.pdf == "off"
    with pytest.raises(ConfigError):
        load(env={"KASUMI_GROUP_FILE_GROUPS": "g1,*"})
    for bad in ("group_file_chars = 12001", "max_group_file_bytes = 10000001"):
        (tmp_path / "kasumi.toml").write_text("[qq]\n" + bad)
        with pytest.raises(ConfigError):
            load(env={})
