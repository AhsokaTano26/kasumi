"""Exercise a real isolated install, an approved edit and a broken release, offline."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

from kasumi.service import active_id

ROOT = Path(__file__).resolve().parents[1]
TARGET = "src/kasumi/core/bubbles.py"

# These fixtures only exist in the temporary source checkout. The release's
# isolated pytest process sees the original network boundaries and its own mocks.
GATEWAY = """
if __import__("os").getenv("EDIT_OFFLINE"):
    def record(name, text):
        from pathlib import Path

        with Path(name).open("a") as out:
            out.write(text+"\\n")

    def receive():
        from pathlib import Path

        trigger = Path("trigger")
        if trigger.is_file():
            p = json.loads(trigger.read_text())
            trigger.unlink()
            return p

    async def offline(self):
        from kasumi.core.bubbles import clean_reply

        version = "original"
        if clean_reply("◆OK",markdown=True) == "OK":
            version = "good"
        if clean_reply("◇OK",markdown=True) == "OK":
            version = "broken"
        await asyncio.to_thread(record,"started",version)
        if version == "broken":
            raise SystemExit(8)
        self.ready = True
        while True:
            if p := await asyncio.to_thread(receive):
                self._dispatch(p)
            await asyncio.sleep(0.05)

    async def send(self, msg, parts):
        from kasumi.core.conversation import Receipt

        await asyncio.to_thread(record,"messages",json.dumps([msg.id, msg.seq, parts]))
        return [Receipt("receipt")]

    Gateway.run = offline
    QQClient.send = send
"""
MODEL = """
if __import__("os").getenv("EDIT_OFFLINE"):
    def record_task(task):
        from pathlib import Path

        with Path("calls").open("a") as out:
            out.write(task+"\\n")

    async def offline_generate(self, request):
        assert request.history == [] and not request.web_search
        if request.diagnostic:
            assert set(request.tools.functions) == {"read_source","search_source","read_diagnostics"}
            query = json.dumps({"query":"def clean_reply("})
            found = await request.tools.invoke("search_source",query)
            assert "src/kasumi/core/bubbles.py:" in found
            query = json.dumps({"path":"src/kasumi/core/bubbles.py","start":1,"limit":200})
            code = await request.tools.invoke("read_source",query)
            assert "def clean_reply(" in code
            assert "local working draft" not in code
            stats = await request.tools.invoke("read_diagnostics",'{"period":"live"}')
            assert "cache_records" in json.loads(stats)
            return "运行版本已核实" if "群内只返回" not in request.instructions else "general"
        task = json.loads(request.text)["task"]
        assert task in ("good","broken","unsafe")
        assert "主人「Aki」" in request.instructions
        assert ("主人「Aki」本人直接提出" in request.instructions) == (task != "good")
        await asyncio.to_thread(record_task,task)
        path = "src/kasumi/core/bubbles.py"
        hits = await request.tools.invoke("search_source", '{"query":"def clean_reply("}')
        line = next(line for line in hits.splitlines() if line.startswith(path+":"))
        start = int(line.split(":")[1].split()[0])
        block = await request.tools.invoke("read_source",json.dumps({"path":path,"start":start,"limit":16}))
        target = next(
            line for line in block.splitlines()
            if "        return text.strip()" in line and " if " not in line
        )
        number = int(target.split()[0])
        prefix = "◆" if task == "good" else "◇"
        replacement = "        return text.strip().removeprefix("+repr(prefix)+")"
        if task == "unsafe":
            replacement = "        import sys"
        return json.dumps({"edits":[{"path":path, "start":number, "end":number,
                                    "text":replacement}]})

    Runtime.generate = offline_generate
"""


def verify(root: Path):
    for filename in ("pyproject.toml", "README.md", "uv.lock", "LICENSE", ".gitignore"):
        shutil.copyfile(ROOT / filename, root / filename)
    shutil.copytree(ROOT / "src", root / "src", ignore=shutil.ignore_patterns("__pycache__", ".*"))
    (root / "tests").mkdir()
    for test in (ROOT / "tests").glob("test_*.py"):
        shutil.copyfile(test, root / "tests" / test.name)
    for name, code in [
        ("src/kasumi/channels/gateway.py", GATEWAY),
        ("src/kasumi/runtime/openai.py", MODEL),
    ]:
        with (root / name).open("a") as out:
            out.write(code)
    (root / ".env").write_text(
        "QQ_BOT_ID=123\nQQ_BOT_SECRET=test\nOPENAI_API_KEY=test\n"
        "KASUMI_SELF_EDIT=true\nKASUMI_DIAGNOSTICS=true\nKASUMI_OWNER_NAME=Aki\n"
    )
    (root / "kasumi.toml").write_text('[access]\nowners=["owner"]\n')
    env = {
        k: v
        for k, v in os.environ.items()
        if k in ("HOME", "PATH", "LANG", "UV_CACHE_DIR", "TMPDIR")
    }
    env.update(
        UV_OFFLINE="1",
        UV_PYTHON=sys.executable,
        # A shared uv cache must not cause the release's verified sources to be rejected.
        UV_LINK_MODE="hardlink",
        EDIT_OFFLINE="yes",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
    )

    def run(*command):
        return subprocess.run(
            command, cwd=root, env=env, check=True, timeout=100, capture_output=True, text=True
        )

    run("git", "init", "-q")
    run(
        "git",
        "add",
        "src",
        "tests",
        "pyproject.toml",
        "uv.lock",
        "README.md",
        "LICENSE",
        ".gitignore",
    )
    run(
        "git",
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "-qm",
        "base",
    )
    log = root / ".kasumi/background/kasumi.log"

    def send(mid, author, text, *, group=True):
        body = {
            "id": mid,
            "content": text,
            "author": {"member_openid" if group else "user_openid": author},
        }
        if group:
            body["group_openid"] = "room"
        packet = {
            "t": "GROUP_AT_MESSAGE_CREATE" if group else "C2C_MESSAGE_CREATE",
            "op": 0,
            "d": body,
        }
        (root / "next").write_text(json.dumps(packet))
        (root / "next").replace(root / "trigger")

    def wait(mid, seq=1):
        end = time.monotonic() + 120
        while time.monotonic() < end:
            events = root / "messages"
            for line in events.read_text().splitlines() if events.exists() else []:
                key, number, parts = json.loads(line)
                if key == mid and number == seq:
                    print(mid, seq, parts[0], flush=True)
                    return parts[0]
            time.sleep(0.1)
        raise AssertionError("missing receipt")

    cli = ("uv", "run", "--locked", "kasumi")
    try:
        run(*cli, "up", "--detach")
        links = run(
            log.parent / "current/bin/python",
            "-I",
            "-B",
            "-c",
            "import os, kasumi.core.bubbles as b; print(os.stat(b.__file__).st_nlink)",
        )
        assert links.stdout.strip() == "1", "release source is hard-linked to the uv cache"
        send("denied", "guest", "/a diagnose 工具")
        assert "不能使用" in wait("denied")
        original = (root / TARGET).read_bytes()
        try:
            (root / TARGET).write_bytes(b"# local working draft\n" + original)
            send("inspect", "owner", "查一下运行日志和源码", group=False)
            assert "运行版本已核实" in wait("inspect")
            send("public", "owner", "/a diagnose 运行情况")
            assert wait("public") == "本次运行还没有记录到模型调用失败。"
        finally:
            (root / TARGET).write_bytes(original)
        send("ask", "guest", "改代码：good")
        ref = re.search(r"#(\w{10})", wait("ask"))[1]
        send("not-owner", "guest", f"批准改码 {ref}")
        assert "只有主人" in wait("not-owner") and not (root / "calls").exists()
        send("accept", "owner", f"批准改码 {ref}")
        assert "已上线" in wait("accept", 2)
        assert ".removeprefix('◆')" in (root / TARGET).read_text()
        good = (root / TARGET).read_bytes()
        current = (log.parent / "current").resolve(strict=True)
        assert (root / ".kasumi/changes" / (ref + ".diff")).is_file()
        send("replay", "owner", f"批准改码 {ref}")
        assert "已经处理" in wait("replay")
        send("invalid", "owner", "改代码：unsafe")
        assert "没有完成升级" in wait("invalid", 2)
        assert (log.parent / "current").resolve(strict=True) == current
        assert (root / TARGET).read_bytes() == good
        # The failure notice can arrive just before the updater exits. Only an
        # explicit busy response means this next request was never accepted.
        for attempt in range(10):
            mid = f"mine-{attempt}"
            send(mid, "owner", "改代码：broken", group=False)
            receipt = wait(mid)
            if receipt != "正在发布，请稍后再试。":
                assert receipt.startswith("收到改码 #"), receipt
                break
            time.sleep(0.2)
        else:
            raise AssertionError("updater still busy after rejected edit")
        assert "原版本" in wait(mid, 2)
        assert (log.parent / "current").resolve(strict=True) == current
        assert (root / TARGET).read_bytes() == good
        assert (root / "started").read_text().splitlines() == ["original", "good", "broken", "good"]
        assert (root / "calls").read_text().splitlines() == ["good", "unsafe", "broken"]
        with closing(sqlite3.connect(root / ".kasumi/state/kasumi.sqlite3")) as db:
            assert db.execute("SELECT task,state FROM code_requests ORDER BY rowid").fetchall() == [
                ("good", "live"),
                ("unsafe", "failed"),
                ("broken", "failed"),
            ]
        print("Verified guest approval, owner DM, deployment, source and runtime recovery.")
    except BaseException:
        if log.exists():
            print(log.read_text()[-3000:])
        raise
    finally:
        if active_id(log.parent / "worker.lock"):
            run(*cli, "down")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="kasumi edit ") as folder:
        verify(Path(folder).resolve())
