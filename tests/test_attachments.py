import asyncio
import io
import shutil
import subprocess
import zipfile

import httpx
import pytest
from PIL import Image
from test_engine import ALICE, BOB, GROUP, running

from kasumi.channels.qq import QQClient, decode
from kasumi.config import QQ, Access
from kasumi.core.attachments import extract
from kasumi.core.conversation import Attachment, Message


def archive(items):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in items.items():
            z.writestr(name, text)
    return buf.getvalue()


def animation():
    out = io.BytesIO()
    frames = [Image.new("RGB", (120, 90), col) for col in ("red", "green", "blue")]
    frames[0].save(out, format="GIF", save_all=True, append_images=frames[1:], duration=100)
    return out.getvalue()


def frame(kind, url="https://gchat.qpic.cn/temporary?private"):
    return {
        "op": 0,
        "t": "C2C_MESSAGE_CREATE",
        "d": {
            "id": "in",
            "author": {"user_openid": "alice"},
            "attachments": [{"url": url, "content_type": kind, "filename": "meeting.docx"}],
        },
    }


async def test_gif_and_video_storyboards_through_worker(tmp_path):
    raw = await extract("gif", animation())
    result = Image.open(io.BytesIO(raw))
    assert result.format == "JPEG" and result.width > result.height
    left = result.getpixel((result.width // 6, result.height // 2))
    right = result.getpixel((5 * result.width // 6, result.height // 2))
    assert left[0] > left[2] and right[0] < right[2]


async def test_transparent_sticker_keeps_dark_linework_visible_on_a_light_background():
    out = io.BytesIO()
    sticker = Image.new("RGBA", (120, 90), (0, 0, 0, 0))
    sticker.paste("black", (46, 32, 74, 58))
    sticker.save(out, format="GIF")
    with Image.open(io.BytesIO(await extract("gif", out.getvalue()))) as sheet:
        x, y = sheet.width // 2, sheet.height // 2
        assert max(sheet.getpixel((x, y))) < 20
        assert min(sheet.getpixel((x - 30, y))) > 235


async def test_gif_label_with_a_static_qq_preview_does_not_enable_other_file_types():
    out = io.BytesIO()
    Image.new("RGB", (100, 60), "blue").save(out, format="JPEG")

    async def http(req):
        return httpx.Response(
            200, content=out.getvalue() if req.url.path == "/preview" else b"%PDF-"
        )

    async with QQClient(QQ(gif_as_image=True), transport=httpx.MockTransport(http)) as api:
        preview = await api.load_attachment(Attachment("gif", "https://gchat.qpic.cn/preview"))
        assert preview.startswith("data:image/jpeg;")
        assert await api.load_attachment(Attachment("gif", "https://gchat.qpic.cn/file")) is None


async def test_gif_as_image_obeys_image_limits_for_direct_and_mislabelled_attachments(tmp_path):
    fetched = []

    async def http(req):
        fetched.append(req.url.path)
        return httpx.Response(200, content=animation())

    opts = QQ(gif_as_image=True, max_images=1, max_image_bytes=1024)
    gif = Attachment("gif", "https://gchat.qpic.cn/gif")
    async with running(tmp_path, qq=opts) as (_, app, model, chat, _):
        async with QQClient(opts, transport=httpx.MockTransport(http)) as api:
            chat.load_images = api.load_images
            chat.load_attachment = api.load_attachment
            opts.images = False
            app.submit(Message(BOB, "off", "图", files=(gif,)))
            await app.drain()
            assert not fetched and not model.prompts[-1].images
            opts.images = True
            assert await api.load_attachment(Attachment("gif", gif.url, size=1025)) is None
            assert not fetched
            opts.max_image_bytes = 1_000_000
            app.submit(Message(BOB, "on", "图", files=(gif,)))
            await app.drain()
            assert len(model.prompts[-1].images) == 1 and fetched == ["/gif"]
            # Forwarded QQ text may list a GIF only as an ordinary image URL.
            app.submit(Message(GROUP, "both", "图", ("https://gchat.qpic.cn/image",), files=(gif,)))
            await app.drain()
            [url] = model.prompts[-1].images
            assert url.startswith("data:image/jpeg;") and fetched == ["/gif", "/image"]
            assert "本轮附件额度" in model.prompts[-1].text
            opts.gif_as_image = False
            assert not await api.load_images(("https://gchat.qpic.cn/image",))


async def test_gif_and_static_images_share_the_concurrent_download_budget(tmp_path):
    opts = QQ(gif_as_image=True, max_image_bytes=10_000_000, max_images=3)
    async with running(tmp_path, qq=opts) as (_, app, _, _, _):
        msg = Message(BOB, "x", "图", ("a", "b"), files=(Attachment("gif", "c"),))
        async with app._reserve_images(msg):
            assert app.image_capacity.locked()
        assert not app.image_capacity.locked()


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="FFmpeg unavailable"
)
async def test_decode_actual_video_clip(tmp_path):
    dest = tmp_path / "clip.mp4"
    await asyncio.to_thread(
        subprocess.run,
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=128x72:rate=10:duration=1",
            "-c:v",
            "mpeg4",
            str(dest),
        ],
        check=True,
        timeout=5,
    )
    jpeg = await extract("mp4", dest.read_bytes())
    assert Image.open(io.BytesIO(jpeg)).height >= 500


@pytest.mark.parametrize(
    ("kind", "items", "expected"),
    [
        ("docx", {"word/document.xml": "<doc><p><t>排练时间</t></p></doc>"}, "排练时间"),
        (
            "xlsx",
            {
                "xl/sharedStrings.xml": "<sst><si><t>合计</t></si></sst>",
                "xl/worksheets/sheet1.xml": '<s><row><c t="s"><v>0</v></c><c><v>42</v></c></row></s>',
            },
            "合计",
        ),
        ("pptx", {"ppt/slides/slide1.xml": "<slide><t>第一页</t></slide>"}, "第一页"),
        ("ods", {"content.xml": "<document><p>表格日期</p></document>"}, "表格日期"),
        ("epub", {"part.xhtml": "<html><body>章节</body></html>"}, "章节"),
    ],
)
async def test_document_formats(kind, items, expected):
    body = (await extract(kind, archive(items))).decode()
    assert expected in body
    if kind == "xlsx":
        assert "42" in body


async def test_unsupported_or_malformed_files_fail_closed():
    assert await extract("gif", b"not a gif") == b""
    assert (
        await extract(
            "docx", archive({"word/document.xml": "<!DOCTYPE x [<!ENTITY b 'secret'>]><x>&b;</x>"})
        )
        == b""
    )
    assert (
        await extract("docx", archive({"../outside": "text", "word/document.xml": "<d>hello</d>"}))
        == b""
    )
    assert await extract("pdf", b"not a PDF") == b""
    assert await extract("exe", b"anything") == b""


async def test_media_and_documents_are_opt_in_private_and_not_saved(tmp_path):
    urls = []

    async def http(req):
        urls.append(req.url.path)
        assert "authorization" not in req.headers
        return httpx.Response(
            200,
            content=animation()
            if req.url.path == "/gif"
            else archive({"word/document.xml": "<p>会议内容仅供本轮</p>"}),
        )

    async with running(tmp_path, access=Access(owners=["alice"])) as (
        send,
        app,
        model,
        chat,
        store,
    ):
        opts = app.config.qq
        async with QQClient(opts, transport=httpx.MockTransport(http)) as api:
            chat.load_attachment = api.load_attachment
            doc = decode("123", frame("file"))
            gif = decode("123", frame("image/gif", "https://gchat.qpic.cn/gif"))
            assert doc.files[0].kind == "docx" and gif.files[0].kind == "gif"
            app.submit(doc)
            await app.drain()
            assert not urls and not model.prompts
            opts.motion = opts.documents = "owner"
            for peer in (BOB, GROUP):
                app.submit(Message(peer, "other", "", files=doc.files + gif.files))
            await app.drain()
            assert not urls
            app.submit(Message(ALICE, "ok", "概括一下", files=doc.files + gif.files))
            await app.drain()
            req = model.prompts[-1]
            assert "会议内容仅供本轮" in req.context and "temporary" not in str(req)
            assert req.images[0].startswith("data:image/jpeg;")
            assert len(urls) == 2
            saved = str(store.history(ALICE.key, store.active(ALICE.key)))
            assert "会议内容" not in saved and "temporary" not in saved and "base64" not in saved


def text_pdf():
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject
    from pypdf.generic import NameObject as Name

    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=120)
    font = DictionaryObject(
        {
            Name("/Type"): Name("/Font"),
            Name("/Subtype"): Name("/Type1"),
            Name("/BaseFont"): Name("/Helvetica"),
        }
    )
    page[Name("/Resources")] = DictionaryObject(
        {Name("/Font"): DictionaryObject({Name("/F"): font})}
    )
    obj = DecodedStreamObject()
    obj.set_data(b"BT /F 12 Tf 20 50 Td (Summer concert) Tj ET")
    page[Name("/Contents")] = obj
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


async def test_local_pdf_is_only_visible_as_text_for_this_turn(tmp_path):
    # Build the fixture outside the chat deadline. Instrumenting the first pypdf
    # import with coverage can take longer than the entire simulated request.
    content = text_pdf()

    async def http(req):
        return httpx.Response(200, content=content)

    async with running(tmp_path, access=Access(owners=["alice"])) as (_, app, model, chat, store):
        opts = app.config.qq
        opts.pdf, opts.pdf_mode = "owner", "text"
        async with QQClient(opts, transport=httpx.MockTransport(http)) as api:
            chat.load_attachment = api.load_attachment
            app.submit(Message(ALICE, "read", "", pdf="https://gchat.qpic.cn/tmp"))
            await app.drain()
            assert "Summer concert" in model.prompts[0].context
            assert not model.prompts[0].pdf
            assert "concert" not in str(store.history(ALICE.key, store.active(ALICE.key)))


async def test_content_filters_and_process_timeout(tmp_path, monkeypatch):
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    assert await extract("html", b"<head>hide</head><h1>ok</h1><script>hide</script>") == b"ok"
    assert await extract("rtf", rb"{\rtf1\ansi Hello \b world\b0}") == b"Hello world"
    assert await extract("txt", "测试".encode("gb18030")) == "测试".encode()
    assert await extract("txt", b"timeout", seconds=0) == b""
    assert not list(tmp_path.iterdir())


async def test_continuous_files_queued_at_limit_and_excerpts_bounded(tmp_path):
    from kasumi.core.conversation import Attachment

    async with running(tmp_path) as (_, app, model, chat, _):
        app.config.chat.media_debounce_ms = 35
        app.config.qq.documents = "all"
        app.config.qq.document_chars = 100
        seen = []

        async def load(file):
            seen.append(file.url)
            return "a" * 40

        chat.load_attachment = load
        for i in range(4):
            app.submit(Message(ALICE, str(i), "", files=(Attachment("csv", str(i)),)))
        await app.drain()
        assert seen == ["0", "1", "2", "3"]
        assert len(model.prompts) == 2
        assert model.prompts[0].context.count("a") == 100
        assert model.prompts[1].context.count("a") == 40
