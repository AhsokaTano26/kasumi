import json
import sys
from io import BytesIO
from types import SimpleNamespace
from uuid import uuid4

import pytest
import test_daemon
from test_engine import GROUP

from kasumi import notice, service, source, upgrade
from kasumi.core.conversation import Message, Receipt
from kasumi.release import Failure

deployment = test_daemon.deployment


def ticket():
    return notice.Ticket.from_message(Message(GROUP, "restart", "do not pass", quote="private"))


async def test_managed_restart_hands_off_once_after_ack_without_cancelling_the_worker():
    events = []

    def handoff(request):
        assert request.peer == GROUP
        events.append("handoff")
        return SimpleNamespace(poll=lambda: None)

    async def send(message, parts):
        events.append("ack")
        return [Receipt("receipt")]

    restart = service.Restart(lambda peer: True, lambda: pytest.fail("stopped"), handoff)
    for _ in range(2):
        await restart.request(SimpleNamespace(send=send), Message(GROUP, "id", "重启"))
    assert not restart.requested and events == ["ack", "handoff"]


def test_controller_is_fixed_isolated_module_and_uses_private_stdin(monkeypatch):
    instance = uuid4().hex
    data = []

    class Pipe(BytesIO):
        def close(self):
            data.append(self.getvalue())
            super().close()

    def spawn(argv, **kwargs):
        assert argv == [sys.executable, "-I", "-m", "kasumi.upgrade"]
        assert kwargs["start_new_session"] and kwargs["close_fds"]
        return SimpleNamespace(stdin=Pipe())

    monkeypatch.setattr(upgrade.subprocess, "Popen", spawn)
    upgrade.spawn(None, instance, ticket())
    assert json.loads(data[0])["instance"] == instance
    assert b"do not pass" not in data[0] and b"private" not in data[0]


@pytest.mark.parametrize("scenario", ["same", "updated", "broken", "failed", "stale", "revoked"])
def test_real_switch_publishes_only_after_healthy_activation(
    deployment, tmp_path, monkeypatch, scenario
):
    manager, host = deployment
    original = manager.version("one")
    project = tmp_path / "project"
    package = project / "src/kasumi"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (project / "uv.lock").touch()
    (project / "pyproject.toml").touch()
    source.record_origin(original, project, source.digest(project))
    with manager.locked():
        manager.activate("one")
    first = host.running()
    instance = host.health.active_instance()
    published = []
    builds = []

    def publish(settings, key, request, result):
        assert settings.qq.app_id == "123" and request.peer == GROUP
        assert host.health.active_instance() == key and host.health.check()[0] == 0
        published.append((result, manager.link("current").name, key))

    def build(self, name):
        assert self.project == project and host.running() == first
        builds.append(name)
        if scenario == "failed":
            raise Failure("build error")

    def sync(path, *, guard=None):
        assert path == project and host.running() == first
        if scenario in ("updated", "broken", "failed"):
            (path / "src/kasumi/new.py").touch()
        return "local"

    monkeypatch.setattr(notice, "publish", publish)
    monkeypatch.setattr(source, "sync", sync)
    monkeypatch.setattr(upgrade, "release_name", lambda: "exit" if scenario == "broken" else "two")
    monkeypatch.setattr(type(manager), "build", build)
    if scenario == "revoked":
        host.config.write_text("[access]\nowners=[]")
    if scenario == "stale":
        instance = uuid4().hex

    def apply():
        upgrade.apply(host, first, instance, original, ticket())

    if scenario in ("same", "updated"):
        apply()
        assert host.running() != first and host.health.active_instance() != instance
        assert published == [
            ("ready", "two" if scenario == "updated" else "one", host.health.active_instance())
        ]
        if scenario == "updated":
            assert builds == ["two"] and manager.link("previous") == original
        else:
            assert not builds and not manager.link("previous")
    else:
        with pytest.raises(Failure):
            apply()
        assert manager.link("current") == original
        if scenario == "broken":
            assert published == [("recovered", "one", host.health.active_instance())]
            assert host.running() != first
        elif scenario == "failed":
            assert published == [("failed", "one", instance)] and host.running() == first
        else:
            assert not builds and not published and host.running() == first
