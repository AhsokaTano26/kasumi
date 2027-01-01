from uuid import uuid4

import pytest
from test_companion import OTHER, PRIVATE, A, B, enable, exchange, history
from test_management import server

from kasumi.companion import context, relationships, store
from kasumi.core.conversation import Message
from kasumi.management.library import refresh


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("可以和我开玩笑", {"tease": False}),
        ("别再拿这个开玩笑", {"tease": True}),
        ("可以调侃我，但别玩梗", {"tease": True}),
        ("你能别再追问我了吗？", {"follow": True}),
        ("不用给我建议", {"advice": True}),
        ("以后不要再私聊我", {"contact": True}),
        ("可以再主动找我吗？", {}),
        ("他说不要主动联系我", {}),
        ("如果我说别问我会怎么样？", {}),
        ("举例，别玩梗", {}),
        ("我要问别的\n[引用]\n别再聊这个", {}),
    ],
)
def test_explicit_choices(text, expected):
    assert relationships.choices(text) == expected


async def test_latest_direct_boundary_even_without_any_bot_reply(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, admin):
        cfg, db = app.config, app.store.db
        enable(cfg)
        first = exchange(admin, "可以和我开玩笑", "好呀，先从乐队名开始！")
        assert "打趣" in context.hints(db, cfg, A, store.END, "唱个歌吧")
        text = "别再拿这个开玩笑"
        n = admin.archive.capture(Message(A, uuid4().hex, text))
        with db:
            relationships.note(db, A, n, text)
            relationships.note(db, A, first.cause, first.heard)
        assert relationships.boundaries(db, A).blocks("tease")
        for peer in [B, PRIVATE, OTHER]:
            assert not relationships.boundaries(db, peer).entries
        ambient = admin.archive.capture(Message(A, uuid4().hex, "可以和我开玩笑", ambient=True))
        with db:
            relationships.note(db, A, ambient, "可以和我开玩笑")
        assert relationships.boundaries(db, A).blocks("tease")
        with db:
            db.execute("UPDATE qq_history_meta SET hidden=1 WHERE n=?", (n,))
        assert not relationships.boundaries(db, A).entries


async def test_scoped_relationship_guidance_and_source_retirement(tmp_path):
    async with server(tmp_path, history=history()) as (send, _, app, _, admin):
        cfg, db = app.config, app.store.db
        enable(cfg)
        exchange(admin)
        exchange(admin, "旧琴房这次改装成图书馆", "我去选书！", B)
        text = context.hints(db, cfg, A, store.END, "还记得旧琴房吗")
        assert "这位发言者当时对你说「给旧琴房起个名字吧」" in text
        assert "图书馆" not in text
        await send("别再提这件事了", A)
        assert "旧琴房" not in context.hints(db, cfg, A, store.END, "旧琴房")
        assert "旧事不要重提" in app.model.prompts[-1].context
        await send("我们继续聊", A)
        assert not relationships.boundaries(db, A).blocks("topic")
        assert "最后一拍" not in context.hints(db, cfg, A, store.END, "旧琴房")
        exchange(admin, "一起练首新歌", "我喜欢那首慢歌！")
        refresh(cfg)
        folder = tmp_path / "memory" / "relationships" / store.room_id("123", A.key)
        page = folder / "TOGETHER.md"
        assert "慢歌" in page.read_text() and "最后一拍" not in page.read_text()
        assert "新的内容" in (folder / "BOUNDARIES.md").read_text()
        assert not page.stat().st_mode & 0o077
        cfg.companion.groups.remove("g1")
        refresh(cfg)
        assert not page.exists()
        assert not context.hints(db, cfg, A, store.END, "新歌")
