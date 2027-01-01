"""A shared invitation to react is different from a question about an account."""

import base64
import io
import logging

import httpx
import pytest
from PIL import Image
from test_attachments import animation
from test_engine import GROUP
from test_full_history import ambient
from test_management import server
from test_recall import MEMBER, enabled, mentioned, record

from kasumi.channels.qq import decode
from kasumi.config import Management
from kasumi.core.conversation import Peer
from kasumi.core.turns import merge


def invitation(*, bots=True, caption="", quoted=True, direct_event=False):
    recipients = [
        {"member_openid": "first", "member_nickname": "小 春"},
        {"member_openid": "second", "username": "小秋"},
    ]
    if bots:
        for recipient in recipients:
            recipient["bot"] = True
    if not direct_event:
        recipients.append({"member_openid": "bot", "is_you": True})
    frame = ambient(
        "<@first> " + ("" if direct_event else "<@bot> ") + "<@second>" + caption,
        "invitation",
        mentions=recipients,
    )
    if direct_event:
        frame["t"] = "GROUP_AT_MESSAGE_CREATE"
    if quoted:
        frame["d"].update(
            message_type=103,
            msg_elements=[
                {
                    "msg_idx": "poster",
                    "content": '<faceType=6,faceId="0",ext="eyJ0ZXh0IjoiIn0=">',
                    "attachments": [
                        {
                            "filename": "sticker.jpg",
                            "content_type": "image/gif",
                            "url": "https://gchat.qpic.cn/poster?temporary",
                        }
                    ],
                }
            ],
        )
    return frame


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"bots": False},
        {"direct_event": True, "quoted": False},
        {"caption": " 你们看看这个表情！"},
    ],
)
async def test_joint_ping_keeps_the_conversation_instead_of_selecting_a_person(tmp_path, options):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, gw, admin):
        app.config.qq.full_groups = ["g1"]
        app.config.chat.group_context = {"g1": 12}
        record(
            admin.archive, "我参加了长跑比赛", 2, peer=Peer("123", "first", "g1"), sender="小 春"
        )
        await send("今天很热闹", GROUP)
        gw._dispatch(ambient("彩带准备好了", "nearby", "friend"))
        gw._dispatch(invitation(**options))
        await app.drain()
        assert len(app.model.prompts) == 2
        p = app.model.prompts[-1]
        assert "今天很热闹" in str(p.history) and "彩带准备好了" in p.context
        assert "@小 春" in p.text and "@小秋" in p.text
        assert "长跑比赛" not in p.context
        assert "无法唯一" not in p.context and "单独 @" not in p.instructions
        assert "一起被叫到" in p.instructions
        if options.get("quoted", True):
            assert "[表情包]" in p.text and "faceType" not in p.text
            assert "直接发送原图" not in p.instructions


async def test_ping_only_does_not_require_an_account_when_automatic_recall_is_off(tmp_path):
    async with server(tmp_path, Management()) as (_, _, app, _, _):
        app.config.memory.enabled = False
        app.submit(decode("123", invitation(quoted=False)))
        await app.drain()
        [p] = app.model.prompts
        assert "单独 @" not in p.instructions


async def test_visible_names_without_entity_ids_can_invite_but_cannot_identify_someone(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, _):
        frame = invitation()
        frame["d"]["content"] = "@first <@bot> @second"
        frame["d"]["mentions"] = [{"member_openid": "bot", "is_you": True}]
        msg = decode("123", frame)
        assert not msg.mentioned_users
        app.submit(msg)
        await app.drain()
        [p] = app.model.prompts
        assert "一起被叫到" in p.instructions and "无法唯一" not in p.context


@pytest.mark.parametrize("question_first", [True, False])
async def test_combined_turn_with_an_actual_profile_question_still_binds_the_member(
    tmp_path, question_first
):
    async with server(tmp_path, Management(), history=enabled()) as (_, _, app, _, admin):
        record(admin.archive, "我做过木工", 2)
        target = mentioned(f"<@{MEMBER.user}>", "target")
        question = mentioned("以前做过什么？", "question")
        app.submit(merge(question, target) if question_first else merge(target, question))
        await app.drain()
        [p] = app.model.prompts
        assert "木工" in p.context and "一起被叫到" not in p.instructions


async def test_multiple_people_in_a_real_profile_question_still_need_disambiguation(tmp_path):
    async with server(tmp_path, Management(), history=enabled()) as (send, _, app, _, _):
        await send("跟你说个私事", GROUP)
        app.submit(decode("123", invitation(bots=False, caption=" 的画像怎么样？")))
        await app.drain()
        p = app.model.prompts[-1]
        assert not p.history and "无法唯一" in p.context
        assert "单独 @" in p.instructions and "一起被叫到" not in p.instructions
        assert not p.tools or "qq_history" not in p.tools.functions


async def test_quoted_gif_with_jpg_name_reaches_the_model_without_mp4_or_private_urls(
    tmp_path, caplog
):
    caplog.set_level(logging.INFO, logger="kasumi")

    async def download(request):
        assert "authorization" not in request.headers
        return httpx.Response(200, content=animation())

    async with server(tmp_path, Management(), download, history=enabled()) as (
        _,
        calls,
        app,
        gw,
        _,
    ):
        app.config.qq.gif_as_image = True
        app.config.qq.full_groups = ["g1"]
        app.config.chat.group_context = {"g1": 12}
        frame = invitation()
        frame["d"]["author"]["member_openid"] = "guest"
        frame["d"]["attachments"] = [
            {"content_type": "video/mp4", "url": "https://gchat.qpic.cn/video"}
        ]
        gw._dispatch(ambient("彩带准备好了", "party", "friend"))
        gw._dispatch(frame)
        await app.drain()
        assert [path for method, path, _ in calls if method == "GET"] == ["/poster"]
        [p] = app.model.prompts
        [url] = p.images
        assert url.startswith("data:image/jpeg;base64,")
        with Image.open(io.BytesIO(base64.b64decode(url.split(",")[1]))) as sheet:
            assert sheet.size == (960, 200)
        assert "没有开启 MP4" in p.text and "GIF 顺序抽帧" in p.text
        assert "彩带准备好了" in p.context and "一起被叫到" in p.instructions
        assert "单独 @" not in p.instructions and "未能看到" not in p.instructions
        assert "读取动图" in caplog.text and "成功=1" in caplog.text
        assert all(s not in str(p) + caplog.text for s in ("?temporary", "faceType", "gchat.qpic"))
