import json
import sys

import httpx
import pytest
from test_engine import ALICE, BOB, GROUP

from kasumi.config import Access, Bilibili, PageReader, Settings
from kasumi.tools import Toolbox, web

URL = "https://docs.example.org/music"


@pytest.fixture
def cfg():
    config = Settings(access=Access(owners=["alice"]))
    config.tools.pages = PageReader(hosts=["docs.example.org"], groups=["g1"])
    return config


def test_web_scope_requires_an_explicit_current_url_on_exact_host(cfg):
    assert Toolbox.build(cfg, ALICE, URL)
    assert Toolbox.build(cfg, GROUP, "读一下 " + URL + "。")
    assert not Toolbox.build(cfg, BOB, URL)
    for url in [
        "http://docs.example.org/music",
        "https://guest@docs.example.org/music",
        "https://docs.example.org.evil.test/",
        URL + "?access_token=hidden",
        "https://docs.example.org:444/music",
        "https://127.0.0.1/music",
    ]:
        assert not Toolbox.build(cfg, ALICE, url)


async def test_pinned_https_returns_visible_text_only_and_no_redirects(cfg, monkeypatch):
    sent = []

    async def addresses(host):
        assert host == "docs.example.org"
        return ["93.184.216.34"]

    async def endpoint(req):
        sent.append(req)
        if req.url.path == "/go":
            return httpx.Response(302, headers={"Location": "https://internal.invalid/"})
        if req.url.path == "/large":
            return httpx.Response(
                200, content=b"x" * 1050000, headers={"content-type": "text/plain"}
            )
        return httpx.Response(
            200,
            text="<html><title>选曲</title><script>hidden</script><p>排练</p></html>",
            headers={"Content-Type": "text/html; charset=utf-8", "Set-Cookie": "hidden"},
        )

    monkeypatch.setattr(web, "addresses", addresses)
    monkeypatch.setattr(web, "transport", lambda: httpx.MockTransport(endpoint))
    box = Toolbox.build(
        cfg, GROUP, URL + " " + URL.replace("music", "go") + " " + URL.replace("music", "large")
    )

    async def read(url):
        return await box.invoke("read_page", json.dumps({"url": url}))

    content = await read(URL)
    assert "hidden" not in content and "选曲" in content and "排练" in content
    assert "authorization" not in sent[0].headers and "cookie" not in sent[0].headers
    assert sent[0].url.host == "93.184.216.34" and sent[0].headers["host"] == "docs.example.org"
    assert sent[0].extensions["sni_hostname"] == "docs.example.org"
    assert "排练" not in await read(URL + "/other")
    assert "排练" not in await read(URL.replace("music", "go"))
    assert "xxxx" not in await read(URL.replace("music", "large"))
    assert len(sent) == 3

    async def private(host):
        return ["93.184.216.34", "::1"]

    monkeypatch.setattr(web, "addresses", private)
    assert "排练" not in await read(URL)
    assert len(sent) == 3


@pytest.fixture
def bili(tmp_path, monkeypatch):
    executable = tmp_path / "bili"
    executable.write_text(
        f"#!{sys.executable}\n"
        + """import sys,os,json
print(json.dumps({'command':sys.argv[1:],'has_key':bool(os.getenv('OPENAI_API_KEY')),'cookie':'hidden','nested':{'access_token':'hidden'},'private_home':os.path.samefile('.',os.environ['HOME'])}))
"""
    )
    executable.chmod(0o700)
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    return str(executable)


async def test_bili_process_is_opt_in_uses_fixed_argv_and_private_env(bili, cfg):
    cfg.tools.bilibili = Bilibili(executable=bili)
    box = Toolbox.build(cfg, ALICE, "看一下 B站 BV1xx411c7mD 和轻音乐，作者 112233")
    assert not Toolbox.build(cfg, BOB, "轻音乐")

    async def run(action, target):
        return await box.invoke("bilibili", json.dumps(dict(action=action, target=target)))

    for action, target in [
        ("video", "BV1xx411c7mD"),
        ("subtitles", "BV1xx411c7mD"),
        ("search", "轻音乐"),
        ("user", "112233"),
        ("rank", ""),
    ]:
        result = await run(action, target)
        value = json.loads(result)
        assert not value["has_key"] and value["private_home"]
        assert "hidden" not in result and "--json" in value["command"]
        if target:
            assert value["command"][-2:] == ["--", target]
    for action, target in [
        ("video", "--file"),
        ("search", "extra"),
        ("login", ""),
        ("user", "112234"),
    ]:
        assert "command" not in await run(action, target)


@pytest.fixture
def audio_cli(tmp_path):
    script = tmp_path / "audio-cli"
    script.write_text(
        f"#!{sys.executable}\n"
        + """import os,json,sys
from pathlib import Path
assert os.getcwd() == os.environ["HOME"] and not os.getenv("OPENAI_API_KEY")
target=sys.argv[-1]
if sys.argv[1]=="video":
    print(json.dumps({"data":{"video":{"bvid":target,"duration_seconds":1300 if target.endswith('1') else 18}}}))
elif sys.argv[1:4]==["audio","--no-split","-o"]:
    output=Path(sys.argv[4])
    assert output.resolve().parent == Path.cwd()
    track=output / "result.m4a"
    if target.endswith('2'):
        track.symlink_to(sys.argv[0])
    elif target.endswith('3'):
        track.write_bytes(b"not an audio file")
    else:
        track.write_bytes(b"\\\\x00\\\\x00\\\\x00\\\\x20ftypM4A "+b"public")
else:
    sys.exit(2)
""".replace("\\\\x", "\\x")
    )
    script.chmod(0o700)
    return str(script)


async def test_audio_is_scoped_to_explicit_targets_and_once_per_turn(
    cfg, audio_cli, tmp_path, monkeypatch
):
    import tempfile

    work = tmp_path / "media"
    work.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(work))
    monkeypatch.setenv("OPENAI_API_KEY", "test-only")
    target = "BV1xx411c7mD"
    cfg.openai.transcription_model = "speech"
    cfg.tools.bilibili = Bilibili(
        executable=audio_cli, audio_ids=[target], users=["bob"], groups=["g1"]
    )
    transcripts = []

    async def transcribe(blob, kind):
        transcripts.append((blob, kind))
        return "公开语音内容"

    def build(peer, text):
        return Toolbox.build(cfg, peer, text, transcribe=transcribe)

    for who, text in (
        (ALICE, "看一下 " + target),
        (GROUP, "转写 " + target),
        (BOB, "转写 " + target),
        (ALICE, "转写 BV1xx411c7mX"),
    ):
        assert "bilibili_audio" not in build(who, text).functions
    box = build(ALICE, "转写 " + target)
    assert "bilibili_audio" in box.functions
    assert "公开语音内容" not in await box.invoke(
        "bilibili_audio", json.dumps({"target": "BV1xx411c7mX"})
    )
    raw = json.dumps({"target": target})
    assert "公开语音内容" in await box.invoke("bilibili_audio", raw)
    assert "公开语音内容" not in await box.invoke("bilibili_audio", raw)
    assert len(transcripts) == 1 and transcripts[0][1] == "m4a"
    assert not list(work.iterdir())


@pytest.mark.parametrize("last", ["1", "2", "3"])
async def test_audio_refuses_long_clips_symlinks_and_wrong_content(cfg, audio_cli, last):
    target = "BV1xx411c7m" + last
    cfg.openai.transcription_model = "speech"
    cfg.tools.bilibili = Bilibili(executable=audio_cli, audio_ids=[target])

    async def no_upload(*args):
        pytest.fail("unexpected transcription request")

    box = Toolbox.build(cfg, ALICE, "转写 " + target, transcribe=no_upload)
    result = await box.invoke("bilibili_audio", json.dumps({"target": target}))
    assert "不可用" in result or "无效" in result
