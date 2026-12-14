import base64
import io
import json

import httpx
import pytest
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from pydantic import ValidationError
from test_engine import ALICE, BOB, GROUP, running
from test_management import server

from kasumi.config import QQ, Access, Settings
from kasumi.core.conversation import Message, Peer, bubbles


def album(tmp_path):
    path = tmp_path / "photos"
    (path / "春天").mkdir(parents=True)
    photo = path / "春天" / "校园 一.png"
    tags = PngInfo()
    tags.add_text("Comment", "unwanted-private-metadata")
    Image.new("RGB", (65, 23), "red").save(photo, pnginfo=tags)
    return path, photo


def configure(tmp_path):
    path, photo = album(tmp_path)
    return Settings(
        home=tmp_path,
        qq=QQ(app_id="123", secret="dummy"),
        access=Access(owners=["alice"]),
        image_folders={"club": {"path": str(path)}},
    ), photo


def test_scoped_images_reject_hidden_links_mismatch_and_traversal(tmp_path):
    from kasumi.core.local_images import folders, select

    cfg, photo = configure(tmp_path)
    visible = folders(cfg, ALICE)
    assert not folders(cfg, GROUP) and not folders(cfg, BOB)
    assert not folders(cfg, Peer("456", "alice"))
    assert set(visible) == {"club"}
    file = select(visible, "club/春天/校园 一.png")
    assert file and file == select(visible, str(photo))
    data = file.read()
    assert b"unwanted-private-metadata" not in data
    assert Image.open(io.BytesIO(data)).size == (65, 23)
    for bad in [
        "club/../other.jpg",
        "club/.private/x.png",
        "club/../../.env",
        "club/f.bin",
        "club//x.png",
        "club/one\\..\\demo.jpg",
        str(tmp_path / "outside.png"),
        "wrong/x.png",
    ]:
        assert select(visible, bad) is None
    root = photo.parents[1]
    (root / "link.png").symlink_to(photo)
    (root / "sub").symlink_to(photo.parent, target_is_directory=True)
    (root / "fake.jpg").write_bytes(photo.read_bytes())
    (root / "not.png").write_bytes(b"text")
    (root / "hard.png").hardlink_to(photo)
    for bad in ["link.png", "sub/校园 一.png", "fake.jpg", "not.png", "hard.png"]:
        with pytest.raises((ValueError, OSError)):
            select(visible, "club/" + bad).read()
    with pytest.raises(ValidationError):
        Settings(image_folders={"bad": {"path": "."}})


async def test_model_bubble_is_scoped_hidden_from_history_and_no_paths_sent_to_model(tmp_path):
    from kasumi.core.local_images import LocalImage, folders

    cfg, photo = configure(tmp_path)
    command = "[image:club/春天/校园 一.png]"
    async with running(tmp_path, access=cfg.access) as (send, app, model, chat, store):
        app.config.qq = cfg.qq
        app.config.image_folders = cfg.image_folders

        async def answer(request):
            model.prompts.append(request)
            return "找到了" + command

        model.generate = answer
        mid = send("需要图片")
        await app.drain()
        assert "club" in model.prompts[-1].instructions and str(tmp_path) not in str(model.prompts)
        assert isinstance(chat.answer(mid)[1], LocalImage)
        assert "校园" not in str(store.history(ALICE.key, store.active(ALICE.key)))
        for peer in (BOB, GROUP):
            mid = send("需要图片", peer)
            await app.drain()
            assert "club" not in model.prompts[-1].instructions
            assert all(isinstance(v, str) and "校园" not in v for v in chat.answer(mid))
        cfg.image_folders["club"].groups = ["g1"]
        assert set(folders(cfg, GROUP)) == {"club"}
    parts = bubbles("先说文字" + command, {}, cfg.chat, used=3, images=folders(cfg, ALICE))
    assert parts == ["先说文字"]


async def test_command_sends_one_qq_image_and_falls_back_without_disclosing_name(tmp_path):
    cfg, photo = configure(tmp_path)

    async def endpoint(req):
        assert req.url.path == "/v2/users/alice/files"
        body = json.loads(req.content)
        assert body["file_type"] == 1 and body["srv_send_msg"] is False
        assert Image.open(io.BytesIO(base64.b64decode(body["file_data"]))).size == (65, 23)
        return httpx.Response(200, json={"file_info": "ticket"})

    async with server(tmp_path, endpoint=endpoint) as (_, calls, app, gateway, admin):
        app.config.image_folders = cfg.image_folders
        for i, peer in enumerate([BOB, GROUP, ALICE, ALICE]):
            if i == 3:
                photo.unlink()
            app.submit(Message(peer, str(i), "/a image club/春天/校园 一.png"))
            await app.drain()
        uploads = [c for c in calls if c[1].endswith("/files")]
        assert len(uploads) == 1 and not app.model.prompts
        replies = [c[2] for c in calls if c[1].endswith("/messages")]
        assert replies[2] == {
            "msg_id": "2",
            "msg_seq": 1,
            "msg_type": 7,
            "media": {"file_info": "ticket"},
        }
        assert "图片" in replies[3]["content"] and "校园" not in str(replies)


def test_toml_and_scope_changes_and_metadata_safe_static_conversion(tmp_path, monkeypatch):
    from kasumi.config import load
    from kasumi.core.local_images import folders, select

    monkeypatch.chdir(tmp_path)
    path, _ = album(tmp_path)
    cfg = tmp_path / "test.toml"
    cfg.write_text(
        f'[image_folders.band]\npath="{path}"\nowner=false\nusers=["bob"]\ngroups=["g1"]'
    )
    opts = load(cfg, env={"QQ_BOT_ID": "123"})
    assert folders(opts, GROUP) == folders(opts, BOB) == {"band": path}
    assert not folders(opts, ALICE)
    opts.access.ignored_users = ["bob"]
    assert not folders(opts, BOB)
    for suffix in ("webp", "gif", "jpeg"):
        Image.new("RGB", (32, 31), "blue").save(path / ("a." + suffix))
        data = select(folders(opts, GROUP), "band/a." + suffix).read()
        assert Image.open(io.BytesIO(data)).format in ("JPEG", "PNG")
    limit = path / "huge.png"
    with limit.open("wb") as output:
        output.truncate(20_000_001)
    with pytest.raises(ValueError):
        select(folders(opts, GROUP), "band/huge.png").read()
