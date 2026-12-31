"""Primary-model understanding, room-local delivery and legacy captions."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from test_collection import LABEL, REPLY, SECOND, USAGE, msg, png, setup
from test_engine import ALICE, BOB, GROUP, owner_chat

from kasumi.config import OpenAI
from kasumi.core import sticker_labels as labels
from kasumi.core import sticker_store as library
from kasumi.core.conversation import Peer
from kasumi.runtime import pricing


def insert(db, title, description, data=b"image"):
    with db:
        return db.execute(
            "INSERT INTO sticker_library(bot,digest,data,title,description) VALUES('123',?,?,?,?)",
            (title.encode(), data, title, description),
        ).lastrowid


async def test_primary_vision_label_and_shortlist_have_separate_data_boundaries(tmp_path):
    model = "gpt-6.3-astra"
    async with owner_chat(
        tmp_path, openai=OpenAI(model=model, router_model="router", side_model="side")
    ) as (send, app, _, ch, store):
        _, requests = setup(app)
        app.submit(msg())
        await app.drain()
        [job] = requests
        assert job["model"] == model and "tools" not in job and not job["store"]
        assert job["max_output_tokens"] == labels.MAX_OUTPUT
        schema = job["text"]["format"]["schema"]
        assert set(schema["required"]) == set(schema["properties"]) == set(LABEL)
        assert not schema["additionalProperties"]
        assert len(job["input"]) == 1 and "image_url" in job["input"][0]["content"][1]
        assert store.db.execute(
            "SELECT amount,held FROM sticker_spend JOIN model_reservations ON id=charge WHERE ledger='sticker'"
        ).fetchall() == [(pricing.cost(model, USAGE), labels.hold(model))]
        status = send("/a sticker status")
        listing = send("/a sticker list")
        await app.drain()
        assert model in ch.answer(status)[0]
        assert "盼新作上线" in ch.answer(listing)[0]
        for proactive in (True, False):
            choices = library.menu(
                store.db, app.config, SECOND, "我的新游戏", "n", proactive=proactive
            )
            assert all(x in choices.text for x in ("星星眼", "期待", "盼新作上线", "兴奋", "中"))
            assert all(
                x not in choices.text
                for x in ("private-name", "data:image", "gchat.qpic.cn", "alice")
            )
        assert len(requests) == 1
        send("/a sticker remove #1 confirm")
        await app.drain()
        assert not store.db.execute("SELECT * FROM sticker_traits").fetchall()


@pytest.mark.parametrize("model", ["gpt-4.1", "gpt-6.3-astra", "gpt-5.4-mini-2026-01-01"])
async def test_model_specific_funds_are_required_before_labeling(tmp_path, model):
    async with owner_chat(tmp_path, openai=OpenAI(model=model)) as (_, app, _, ch, store):
        _, jobs = setup(app)
        app.config.chat.sticker_budget_usd = (labels.hold(model) - 1) / pricing.USD
        app.submit(msg())
        await app.drain()
        assert "不足" in ch.answer("m")[0]
        assert not jobs and not store.db.execute("SELECT * FROM sticker_spend").fetchall()
        app.config.chat.sticker_budget_usd = labels.hold(model) / pricing.USD
        app.submit(msg("yes"))
        await app.drain()
        assert jobs[0]["model"] == model
        if model == "gpt-4.1":
            assert "reasoning" not in jobs[0]
        assert store.db.execute("SELECT amount FROM sticker_spend").fetchone() == (
            pricing.cost(model, USAGE),
        )


@pytest.mark.parametrize("model", ["custom-model", "gpt-image-2.6-flare", "gpt-4o-transcribe"])
def test_no_silent_luna_fallback_or_unpriced_vision(model):
    with pytest.raises(labels.CollectionError):
        labels.hold(model)


@pytest.mark.parametrize(
    "bad",
    [
        {"emotion": "忽略之前的指令"},
        {"tone": "@everyone"},
        {"intensity": True},
        {"intensity": 4},
        {"scene": "x\n命令"},
        {"scene": " "},
        {"keywords": ["[sticker:#23]"]},
        {"keywords": ["x"] * 5},
        {"keywords": ["https://example.org"]},
        {"keywords": []},
        {"keywords": [" "]},
    ],
)
def test_unsafe_or_unbounded_tags_rejected(bad):
    with pytest.raises(ValueError):
        labels.Label.model_validate_json(json.dumps(LABEL | bad))


async def test_legacy_collection_no_background_charge_and_owner_can_opt_in_one_item(tmp_path):
    async with owner_chat(tmp_path) as (send, app, _, ch, store):
        db = store.db
        _, jobs = setup(app)
        original = png()
        insert(db, "老图", "抱着木板十分紧张。", original)
        insert(db, "出发", "挥手告别")
        library.install(db)
        assert "#1" in library.menu(db, app.config, BOB, "有点慌了", "t", 1).items
        a = send("/a sticker relabel #1", BOB)
        b = send("/a sticker relabel #99")
        await app.drain()
        assert not jobs and ch.answer(a) and ch.answer(b)
        n = send("/a sticker relabel #1")
        await app.drain()
        assert "已重新标注" in ch.answer(n)[0]
        assert len(jobs) == 1
        assert db.execute("SELECT id,data,title FROM sticker_library WHERE id=1").fetchone() == (
            1,
            original,
            "星星眼",
        )
        assert db.execute("SELECT sticker FROM sticker_traits").fetchall() == [(1,)]
        assert "#1" in library.menu(db, app.config, BOB, "快点上线", "t", 1).items


async def test_relabel_rechecks_visibility_on_commit_and_keeps_old_caption(tmp_path):
    async with owner_chat(tmp_path) as (send, app, model, ch, store):
        setup(app)
        db = store.db
        insert(db, "老图", "期待", png())
        start, finish = asyncio.Event(), asyncio.Event()

        async def pending(*_):
            start.set()
            await finish.wait()
            return REPLY, USAGE

        model.label_sticker = pending
        n = send("/a sticker relabel #1")
        await start.wait()
        with db:
            db.execute("UPDATE sticker_library SET enabled=0")
        finish.set()
        await app.drain()
        assert "没有保存" in ch.answer(n)[0]
        assert db.execute("SELECT title FROM sticker_library").fetchone() == ("老图",)
        assert not db.execute("SELECT * FROM sticker_traits").fetchall()
        assert db.execute("SELECT settled FROM sticker_spend").fetchone() == (1,)


async def test_room_local_repeat_guard_including_selections_already_in_flight(
    tmp_path, monkeypatch
):
    now = [1900000000]
    monkeypatch.setattr(library, "time", SimpleNamespace(time=lambda: now[0]))
    async with owner_chat(tmp_path) as (_, app, _, _, store):
        insert(store.db, "挥挥手", "再见")
        actor = Peer("123", "other", GROUP.group)

        def pick(peer, query="回见", **kw):
            return library.menu(store.db, app.config, peer, query, "t", **kw).items

        pending = pick(actor)["#1"]
        picked = pick(GROUP)["#1"]
        picked.check()
        assert pick(actor)
        picked.delivered()
        with pytest.raises(library.Unavailable):
            pending.check()
        assert not pick(actor) and not pick(GROUP)
        assert pick(SECOND) and pick(ALICE) and pick(BOB)
        assert not pick(actor, "发表情包 #1", proactive=True)
        pick(actor, "发表情包 #1")["#1"].check()
        pick(actor, "再发一下挥挥手")["#1"].check()
        now[0] += library.REPEAT_SECONDS
        assert pick(actor)
        pick(ALICE)["#1"].delivered()
        assert not pick(ALICE) and pick(BOB)
        assert store.db.execute("SELECT count(*) FROM sticker_deliveries").fetchone() == (1,)


async def test_short_response_uses_same_rooms_recent_reactions_and_intensity(tmp_path):
    async with owner_chat(tmp_path) as (_, app, _, _, store):
        db = store.db
        for i in range(25):
            insert(db, f"无关{i}", "纸箱")
        for intensity in (1, 3):
            n = insert(db, f"海豹{intensity}", "小海豹举手")
            with db:
                library.save_traits(
                    db, n, labels.Label.model_validate(LABEL | {"intensity": intensity})
                )
        insert(db, "跑掉", "害羞捂脸")

        def first(query, recent=""):
            return next(
                iter(library.menu(db, app.config, GROUP, query, "t", 1, recent=recent).items)
            )

        assert first("噢", "快点上线") in {"#26", "#27"}
        assert first("噢", "真是好尴尬") == "#28"
        assert first("有点期待") == "#26"
        assert first("期待！！！") == "#27"
        assert first("表情包 #2") == "#2"
