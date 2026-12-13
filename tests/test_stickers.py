import json

from test_attachments import animation
from test_cli import cli

from kasumi.config import Access
from kasumi.core.conversation import Peer, persona


def test_catalogue_add_gif_describe_disable_and_reenable(tmp_path):
    image = tmp_path / "wave.gif"
    image.write_bytes(animation())

    def run(*args):
        result = cli(tmp_path, "stickers", *args)
        assert result.returncode == 0, result.stderr
        return result.stdout

    run("add", "wave", str(image), "--description", "挥手打招呼")
    folder = tmp_path / "state" / "stickers"
    assert (folder / "wave.gif").read_bytes() == image.read_bytes()
    assert "挥手打招呼" in run("list")
    ctx = persona(folder.parent, Peer("123", "a"), Access())
    assert "挥手打招呼" in ctx.instructions and "wave" in ctx.stickers
    run("disable", "wave")
    assert not persona(folder.parent, Peer("123", "a"), Access()).stickers
    assert (folder / "wave.gif").exists()
    run("describe", "wave", "说再见")
    run("enable", "wave")
    assert "说再见" in run("check")
    assert cli(tmp_path, "stickers", "add", "wave", str(image)).returncode != 0


def test_unsafe_images_and_manifest_do_not_bypass_library(tmp_path):
    fake = tmp_path / "fake.gif"
    fake.write_text("not an image")
    assert cli(tmp_path, "stickers", "add", "fake", str(fake)).returncode != 0
    fake.write_bytes(animation())
    assert cli(tmp_path, "stickers", "add", "../fake", str(fake)).returncode != 0
    folder = tmp_path / "state" / "stickers"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "alias.gif").symlink_to(fake)
    (folder / "manifest.json").write_text(
        json.dumps({"alias": {"description": "unknown", "enabled": True}})
    )
    assert not persona(folder.parent, Peer("123", "a"), Access()).stickers
    (folder / "valid.gif").write_bytes(animation())
    (folder / "manifest.json").write_text("broken")
    assert not persona(folder.parent, Peer("123", "a"), Access()).stickers
    assert cli(tmp_path, "stickers", "check").returncode != 0
