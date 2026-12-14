import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from kasumi import metrics, service
from kasumi.channels.gateway import Gateway
from kasumi.channels.qq import QQClient
from kasumi.config import QQ, Settings
from kasumi.runtime.usage import ModelLog


async def test_service_counts_gateway_messages_acknowledged_bubbles_and_model_usage(tmp_path):
    cfg = Settings(home=tmp_path, qq=QQ(app_id="123"))
    health = service.Health(cfg)
    received = []
    assert metrics.current.get() is None
    with health.exclusive(), metrics.track(health.stats):
        async with QQClient(cfg.qq) as api:
            gateway = Gateway(api, received.append)
            incoming = {
                "id": "mid",
                "content": "secret-body",
                "author": {"user_openid": "secret-user"},
            }
            gateway._dispatch({"op": 0, "t": "C2C_MESSAGE_CREATE", "d": incoming})
            gateway._dispatch({"op": 0, "t": "other"})
            socket = SimpleNamespace(recv=AsyncMock(side_effect=['{"op":11}', '{"op":7}']))
            await gateway._listen(socket, "never-log-this", 60)
            api._request = AsyncMock(side_effect=[{"id": "receipt"}, {}])
            await api.send(received[0], ["secret-answer", "no-receipt"])

        with ModelLog("生成", "model-id") as call:
            with call.measure():
                call.observe(
                    {
                        "usage": {"input_tokens": 17, "output_tokens": 3, "total_tokens": 20},
                        "output": [{"type": "web_search_call"}],
                    }
                )
            with call.measure():
                call.observe({"usage": {"input_tokens": 2, "output_tokens": 1}})
        with pytest.raises(TimeoutError), ModelLog("生成", "model-id") as call:
            with call.measure():
                raise TimeoutError
        health.write("ready", foreground=2)
        status = health.snapshot()
        assert status["foreground"] == 2
        data = status["stats"]
        assert data["received"] == data["sent"] == 1
        assert data["calls"] == 2 and data["failed"] == 1
        assert data["tokens"] == 23 and data["searches"] == 1
        assert data["input"] == 19 and data["output"] == 4
        assert 0 <= time.time() - data["ack"] < 10
        assert all(type(value) is int for value in data.values())
        assert not health.snapshot("wrong-instance")
        text = health.path.read_text()
        assert "secret-" not in text and "model-id" not in text and "never-log-this" not in text
    assert metrics.current.get() is None and not health.snapshot()


def test_dashboard_never_reads_stale_or_arbitrary_fields(tmp_path):
    health = service.Health(Settings(home=tmp_path, qq=QQ(app_id="123")))
    with health.exclusive():
        health.write("ready")
        malicious = json.loads(health.path.read_text())
        malicious["stats"] = {"sent": "\x1b[2J", "received": True, "unknown": 1}
        malicious["status"] = "\x1b[2J"
        health.path.write_text(json.dumps(malicious))
        assert not health.snapshot()
        malicious["status"] = "ready"
        health.path.write_text(json.dumps(malicious))
        assert health.snapshot()["stats"] == {}
        malicious["time"] -= 90
        health.path.write_text(json.dumps(malicious))
        assert not health.snapshot()
