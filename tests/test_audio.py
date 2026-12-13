import io
import wave

import httpx
import pytest
from test_engine import ALICE, BOB, GROUP, running

from kasumi.channels.qq import QQClient, decode
from kasumi.config import QQ, Access, OpenAI, Settings
from kasumi.runtime import ModelError
from kasumi.runtime.openai import Runtime


def wav(seconds=1):
    stream = io.BytesIO()
    with wave.open(stream, "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\0\0" * 8000 * seconds)
    return stream.getvalue()


def voice(peer=ALICE, mid="msg", asr=""):
    message = decode(
        "123",
        {
            "op": 0,
            "t": "GROUP_AT_MESSAGE_CREATE" if peer.group else "C2C_MESSAGE_CREATE",
            "d": {
                "id": mid,
                "author": {"member_openid": peer.user, "user_openid": peer.user},
                "group_openid": peer.group,
                "attachments": [
                    {
                        "content_type": "voice",
                        "url": "https://gchat.qpic.cn/original",
                        "voice_wav_url": "https://gchat.qpic.cn/private.wav?key=temp",
                        "asr_refer_text": asr,
                    }
                ],
            },
        },
    )
    assert message is not None
    return message


async def test_official_sdk_uses_audio_api_only_when_configured():
    sent = []

    async def endpoint(req):
        sent.append(req)
        return httpx.Response(200, json={"text": " 排练前调音 "})

    async with Runtime(OpenAI(api_key="test"), transport=httpx.MockTransport(endpoint)) as runtime:
        with pytest.raises(ModelError):
            await runtime.transcribe(wav(), "wav")
        assert not sent
    cfg = OpenAI(api_key="test", transcription_model="test-transcribe")
    async with Runtime(cfg, transport=httpx.MockTransport(endpoint)) as runtime:
        assert await runtime.transcribe(wav(), "wav") == "排练前调音"
        with pytest.raises(ModelError):
            await runtime.transcribe(wav(), "../wav")
    assert len(sent) == 1 and sent[0].url.path == "/v1/audio/transcriptions"
    assert sent[0].headers["authorization"] == "Bearer test"
    assert b"test-transcribe" in sent[0].content and b'filename="audio.wav"' in sent[0].content
    assert b"private.wav" not in sent[0].content


async def test_voice_prefers_existing_asr_and_never_executes_speech_as_commands(tmp_path):
    async with running(tmp_path, access=Access(owners=["alice"])) as (_, app, model, chat, store):
        app.submit(voice(asr="/a clear confirm"))
        await app.drain()
        assert len(model.prompts) == 1 and "/a clear confirm" in model.prompts[0].text
        assert "private.wav" not in str(model.prompts)
        app.submit(voice(mid="denied"))
        await app.drain()
        assert "未开启" in chat.answer("denied")[0] and len(model.prompts) == 1


async def test_voice_limits_and_owner_permission_precede_download_transcription_and_storage(
    tmp_path,
):
    requests = []
    audio = wav()

    async def platform(req):
        assert "authorization" not in req.headers
        requests.append(req.url.path)
        return httpx.Response(200, content=audio)

    async def transcribe(blob, extension):
        assert blob == audio and extension == "wav"
        requests.append("transcribe")
        return "/a remember 语音的临时内容"

    async with running(
        tmp_path, access=Access(owners=["alice"]), openai=OpenAI(transcription_model="asr")
    ) as ctx:
        _, app, model, chat, store = ctx
        app.config.qq.voice = "owner"
        async with QQClient(app.config.qq, transport=httpx.MockTransport(platform)) as api:
            chat.load_voice = api.load_voice
            model.transcribe = transcribe
            for who in (BOB, GROUP):
                app.submit(voice(who))
            await app.drain()
            assert not requests and not model.prompts
            app.submit(voice())
            await app.drain()
            assert requests == ["/private.wav", "transcribe"]
            question = model.prompts[0]
            assert "语音的临时内容" in question.context and "private.wav" not in str(question)
            assert not store.memory.entries(ALICE.key)
            assert "临时内容" not in str(store.history(ALICE.key, store.active(ALICE.key)))


@pytest.mark.parametrize("body", [b"not audio", wav(121)])
async def test_malformed_and_long_voice_never_reach_the_model(body):
    async with QQClient(
        QQ(voice="all"), transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body))
    ) as api:
        assert await api.load_voice("https://gchat.qpic.cn/voice") is None


def test_voice_requires_configured_transcription_model():
    with pytest.raises(ValueError, match="transcription_model"):
        Settings(qq=QQ(voice="owner"))


@pytest.mark.parametrize("response", [{"text": ""}, {"bad": "data"}, {"text": None}])
async def test_empty_transcription_is_a_controlled_model_error(response):
    cfg = OpenAI(api_key="test", transcription_model="test-transcribe")
    async with Runtime(
        cfg, transport=httpx.MockTransport(lambda _: httpx.Response(200, json=response))
    ) as runtime:
        with pytest.raises(ModelError, match="转写失败"):
            await runtime.transcribe(wav(), "wav")
