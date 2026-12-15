import json
import logging
from contextlib import closing

import httpx
import pytest
from test_runtime import request, response

from kasumi.channels.gateway import Gateway
from kasumi.channels.qq import QQClient
from kasumi.config import QQ, Access, Chat, OpenAI, Settings
from kasumi.core.conversation import Peer
from kasumi.core.engine import Engine
from kasumi.core.sessions import Store
from kasumi.runtime.openai import Runtime


def result(url="https://example.org/report"):
    data = response(
        "查到了。",
        annotations=[
            {
                "type": "url_citation",
                "title": "private-title",
                "url": url,
                "start_index": 0,
                "end_index": 4,
            }
        ],
    )
    data["output"].insert(
        0,
        {
            "type": "web_search_call",
            "status": "completed",
            "id": "ws_private",
            "action": {"type": "search", "query": "private-query"},
        },
    )
    return data


async def test_approved_group_and_private_owner_get_auto_search_without_expanding_access(
    tmp_path, caplog
):
    caplog.set_level(logging.INFO, logger="kasumi")
    cfg = Settings(
        home=tmp_path,
        access=Access(owners=["owner"], ignored_users=["ignored"]),
        qq=QQ(app_id="42", secret="private-qq", markdown=True),
        openai=OpenAI(api_key="private-key", web_search=True, web_search_groups=["room"]),
        chat=Chat(debounce_ms=0),
    )
    prompts, sent = [], []

    def api(req):
        if req.url.path.endswith("getAppAccessToken"):
            return httpx.Response(200, json={"access_token": "private-token", "expires_in": 120})
        body = json.loads(req.content)
        if req.url.path.endswith("/responses"):
            prompts.append(body)
            return httpx.Response(200, json=result() if len(prompts) == 1 else response("你好"))
        assert req.url.path.endswith("/messages")
        sent.append(body)
        return httpx.Response(200, json={"id": "receipt"})

    async with (
        QQClient(cfg.qq, transport=httpx.MockTransport(api)) as qq,
        Runtime(cfg.openai, transport=httpx.MockTransport(api)) as model,
    ):
        with closing(Store(cfg.database, 16, 10000)) as store:
            app = Engine(cfg, store, model, qq)
            gw = Gateway(qq, app.submit)
            try:
                for user, room, allowed in [
                    ("visitor", "room", True),
                    ("owner", None, True),
                    ("owner", "other", False),
                    ("visitor", None, False),
                ]:
                    data = {
                        "id": "mid",
                        "content": "private-question",
                        "author": {"user_openid": user},
                    }
                    if room:
                        data.update(group_openid=room, author={"member_openid": user})
                    gw._dispatch(
                        {
                            "t": "GROUP_AT_MESSAGE_CREATE" if room else "C2C_MESSAGE_CREATE",
                            "op": 0,
                            "d": data,
                        }
                    )
                    await app.drain()
                    payload = prompts[-1]
                    assert (
                        "web_search" in [t["type"] for t in payload.get("tools", [])]
                    ) is allowed
                    assert ("按需联网" in payload["instructions"]) is allowed
                    assert payload["text"] == {"verbosity": "low"}
                    assert ("不逐条复述网页" in payload["instructions"]) is allowed
                    assert ("80 字" if room else "120 字") in payload["instructions"]
                    assert payload.get("tool_choice", "auto") == "auto"
                gw._dispatch(
                    {
                        "t": "GROUP_AT_MESSAGE_CREATE",
                        "op": 0,
                        "d": {
                            "group_openid": "room",
                            "author": {"member_openid": "ignored"},
                            "content": "do not answer",
                            "id": "ignored",
                        },
                    }
                )
                await app.drain()
            finally:
                await app.close()
    assert len(sent) == len(prompts) == 4
    assert sent[0]["msg_type"] == 2
    assert "[来源](https://example.org/report)" in sent[0]["markdown"]["content"]
    assert caplog.text.count("web_search_calls=1") == 1
    assert "web_search_calls=0" in caplog.text
    assert all(value not in caplog.text for value in ["private-", "example.org", "ws_private"])


def test_search_requires_both_master_switch_and_access():
    prefs = OpenAI(web_search=True, web_search_groups=["room"], web_search_terminal=False)
    cfg = Settings(openai=prefs, access=Access(owners=["owner"], allowed_groups=["other"]))
    assert Peer("42", "owner").can_search(cfg)
    assert not Peer("terminal", "local").can_search(cfg)
    assert not Peer("42", "owner", "room").can_search(cfg)
    assert not Peer("42", "owner", "other").can_search(cfg)
    cfg.access.allowed_groups = []
    assert Peer("42", "visitor", "room").can_search(cfg)
    cfg.openai.web_search = False
    assert not Peer("42", "owner").can_search(cfg)
    assert not Peer("42", "visitor", "room").can_search(cfg)


@pytest.mark.parametrize(
    "url", ["javascript:bad", "https://user:pw@example.org", "https://example.org/\n[image:secret]"]
)
async def test_unsafe_citation_is_not_inserted_into_a_reply(url):
    cfg = OpenAI(api_key="private", web_search=True)
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json=result(url)))
    async with Runtime(cfg, transport=transport) as model:
        assert await model.generate(request(web_search=True)) == "查到了。"
