"""The agentmail service (a flow sending and reading mail as an agent) and the ${now} reference"""

import time

import pytest

from geenii.flow import Flow


@pytest.fixture
def agents(monkeypatch):
    import geenii.ibc.comms as comms

    monkeypatch.setattr(comms, "known_agents", lambda: {"hn-scraper": "", "hn-reader": "", "human": ""})


def _mail(step_id, agent_service, method, depends_on=None, **args):
    step = {
        "id": step_id,
        "processor": "service_call",
        "config": {"service": agent_service, "method": method, "args": args},
    }
    if depends_on:
        step["depends_on"] = depends_on
    return step


SERVICES = {
    "scraper": {"type": "agentmail", "config": {"agent": "hn-scraper"}},
    "reader": {"type": "agentmail", "config": {"agent": "hn-reader"}},
}


def test_agentmail_send_and_read(agents):
    result = Flow(
        "mail",
        [
            _mail("send", "scraper", "send", to="hn-reader", subject="hn:1 Title", body="id: 1"),
            _mail("headers", "reader", "list_inbox", "send"),
            _mail("inbox", "reader", "check_inbox", "headers"),
            _mail("empty", "reader", "check_inbox", "inbox"),
            _mail("post", "scraper", "send", "empty", to="@news-dev", subject="S", body="B"),
            _mail("note", "scraper", "blackboard_post", "post", topic="hn-highlights", text="big one"),
            _mail("board", "reader", "blackboard_read", "note", topic="hn-highlights"),
            {
                **_mail("unknown", "scraper", "send", "board", to="nobody", subject="s", body="b"),
                "on_error": "continue",
            },
            {
                **_mail("self", "scraper", "send", "unknown", to="hn-scraper", subject="s", body="b"),
                "on_error": "continue",
            },
        ],
        services=SERVICES,
    ).run()
    assert result.get("send").output["sent"] is True
    assert [h["subject"] for h in result.get("headers").output] == ["hn:1 Title"]
    inbox = result.get("inbox").output
    assert [(m["from"], m["subject"], m["body"]) for m in inbox] == [("hn-scraper", "hn:1 Title", "id: 1")]
    assert result.get("empty").output == []
    assert result.get("post").output["to"] == "@news-dev"
    assert [e["body"] for e in result.get("board").output] == ["big one"]
    assert "Unknown agent 'nobody'" in result.get("unknown").error
    assert "can't send mail to itself" in result.get("self").error


def test_agentmail_invalid_agent_name():
    result = Flow(
        "mail",
        [_mail("s", "bad", "list_inbox")],
        services={"bad": {"type": "agentmail", "config": {"agent": "Not Valid"}}},
    ).run()
    assert "Invalid agent name" in result.get("s").error


def test_now_reference():
    before = int(time.time())
    flow = Flow(
        "n",
        [
            {
                "id": "t",
                "processor": "transform",
                "config": {"value": {"ts": "${now.ts}", "iso": "${now}", "date": "${now.date}"}},
            },
            {"id": "fresh", "processor": "echo", "when": "${now.ts} >= " + str(before)},
        ],
    )
    assert not [d for d in flow.validate(shared_services={}) if "now" in d.message]
    result = flow.run()
    out = result.get("t").output
    assert before <= out["ts"] <= int(time.time())
    assert out["iso"].endswith("+00:00") and out["date"] == out["iso"][:10]
    assert result.get("fresh").status == "success"


def test_step_named_now_wins():
    result = Flow(
        "n",
        [
            {"id": "now", "processor": "transform", "config": {"value": {"ts": 1}}},
            {"id": "use", "processor": "transform", "config": {"value": "${now.ts}"}, "depends_on": "now"},
        ],
    ).run()
    assert result.get("use").output == 1
