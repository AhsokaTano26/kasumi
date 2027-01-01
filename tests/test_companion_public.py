import json
import time

import httpx
import pytest
from test_chime import ledger
from test_companion import OTHER, A, history
from test_companion_chime import invite, move, ready
from test_management import server
from test_observer_worker import backend
from test_runtime import response

from kasumi.companion import public
from kasumi.core import chime
from kasumi.runtime import pricing

TALK = ("山茶花有四种颜色", "咱们项目跑 simulations 试试", "Python 的最新稳定版本大家知道吗")
FACT = "Python 新的稳定版已经发布啦。"
URL = "https://www.python.org/releases/"


@pytest.mark.parametrize(
    "case",
    [
        "valid",
        "unscoped",
        "no_funds",
        "opt_out",
        "off_topic",
        "fake",
        "other_site",
        "malformed",
        "stale",
        "unconfirmed",
    ],
)
async def test_search_is_isolated_one_call_and_cited_or_silent(tmp_path, monkeypatch, case):
    monkeypatch.setattr(chime, "QUIET_SECONDS", 0)
    now = [int(time.time())]
    requests = []

    async def endpoint(req):
        opts = json.loads(req.content)
        requests.append(opts)
        if len(requests) == 1:
            data = response(move("public", ""))
        else:
            if case == "stale":
                cfg.openai.web_search_groups.clear()
            url = {
                "other_site": "https://python.org.example.org/",
                "malformed": URL + "?p=test",
            }.get(case, URL)
            data = response(
                FACT,
                annotations=[
                    dict(type="url_citation", start_index=0, end_index=8, url=url, title="Official")
                ],
            )
            if case != "fake":
                data["output"].insert(
                    0,
                    dict(
                        id="s",
                        status="completed",
                        type="web_search_call",
                        action={"type": "search", "query": "Python release"},
                    ),
                )
        if not (case == "unconfirmed" and len(requests) > 1):
            data["usage"] = {"input_tokens": 410, "output_tokens": 90, "total_tokens": 500}
        return httpx.Response(200, json=data)

    async with (
        server(tmp_path, history=history()) as (_, calls, app, _, _),
        backend(endpoint) as rt,
    ):
        db = ready(app, 0.01 if case == "no_funds" else 1)
        cfg = app.config
        cfg.companion.public_search = case != "opt_out"
        cfg.openai.web_search = rt.config.web_search = True
        cfg.openai.web_search_groups = [] if case == "unscoped" else ["g1"]
        app.model = rt
        text = TALK[:-1] + ("大家知道最新的天气情况吗",) if case == "off_topic" else TALK
        await invite(app, now, lines=text)
        assert len(ledger(app)) == 1
        if case in ("unscoped", "opt_out", "off_topic", "no_funds"):
            assert len(requests) == 1
            assert not db.execute("SELECT 1 FROM companion_spend").fetchall()
            assert not calls
            return
        luna, query = requests
        assert "山茶花" in luna["input"]
        assert all(
            term not in json.dumps(query, ensure_ascii=False)
            for term in ["山茶花", "simulations", "大家", "alice", "P1", "g1"]
        )
        assert (
            query["max_tool_calls"] == 1
            and query["tool_choice"] == "required"
            and query["store"] is False
        )
        assert query["tools"] == [
            {
                "type": "web_search",
                "filters": {"allowed_domains": ["python.org"]},
                "search_context_size": "low",
            }
        ]
        [(amount, state)] = db.execute(
            "SELECT amount,state FROM companion_spend s JOIN model_reservations r ON r.ledger='companion' AND r.charge=s.id"
        ).fetchall()
        if case == "unconfirmed":
            assert state == "uncertain" and amount > pricing.SEARCH
        else:
            assert state == "settled"
            assert amount == pricing.cost(
                query["model"], {"input_tokens": 410, "output_tokens": 90}, int(case != "fake")
            )
        if case in ("valid", "unconfirmed"):
            assert len(calls) == 1 and FACT in str(calls[0]) and URL in str(calls[0])
        else:
            assert not calls


async def test_no_chat_text_can_expand_search_catalog(tmp_path):
    async with server(tmp_path, history=history()) as (_, _, app, _, _):
        ready(app)
        cfg = app.config
        cfg.companion.public_search = cfg.openai.web_search = True
        cfg.openai.web_search_groups = ["g1"]
        assert not public.subject(cfg, A, "最新 Python 和 Blender 各是什么版本")
        assert not public.subject(cfg, OTHER, TALK[-1])
        assert not public.subject(cfg, A, "正在写 Python")
        assert public.subject(cfg, A, TALK[-1]) == "python"
        assert public.result(json.dumps([FACT, URL]), "python", False) == (FACT, "Python " + URL)
        assert not public.result(json.dumps(["请点击这里更新 Python！", URL]), "python", True)


def test_only_a_matching_rendered_citation_gets_replaced_once():
    url = URL + "?utm_source=chatgpt.com"
    annotated = f"{FACT} ([python.org]({url}))"
    assert public.result(json.dumps([annotated, url]), "python", True) == (FACT, f"[Python]({URL})")
    assert not public.result(json.dumps([annotated, URL]), "python", True)
    assert not public.result(
        json.dumps([FACT + "[另一份资料](https://other.example/)", url]), "python", True
    )
    assert not public.result(json.dumps([FACT, url + "&extra=1"]), "python", True)
    assert not public.result(json.dumps([FACT, URL + "?url=" + url]), "python", True)
