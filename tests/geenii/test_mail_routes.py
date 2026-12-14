"""The console's agent mail viewer routes (geenii.server.mail_routes)."""

import pytest
from fastapi.testclient import TestClient

import geenii.g
from geenii.agent.registry import AgentRegistry, AgentSpec
from geenii.ibc.comms import Mailbox
from geenii.server.server import app


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    path = tmp_path / "geenii-home"
    monkeypatch.setenv("GEENII_HOME", str(path))
    return path


@pytest.fixture(autouse=True)
def registry(monkeypatch):
    reg = AgentRegistry()
    reg.configs["bot"] = AgentSpec(name="bot", description="The bot")
    reg.configs["other"] = AgentSpec(name="other", description="Another bot")
    monkeypatch.setattr(geenii.g, "get_agent_registry", lambda: reg)
    return reg


@pytest.fixture
def client():
    return TestClient(app)


def test_inboxes_lists_known_agents_with_counts(client):
    first = Mailbox.send("human", "bot", "one", "1")
    Mailbox.send("human", "bot", "two", "2")
    Mailbox.send("bot", "@blackboard", "topic", "a post")  # channels are not inboxes
    Mailbox("bot").read(first["id"])

    res = client.get("/api/v1/mail/inboxes")
    assert res.status_code == 200
    inboxes = {i["agent"]: i for i in res.json()}
    assert list(inboxes) == ["human", "bot", "other", "@blackboard"]  # human first, channels last
    assert inboxes["bot"]["unread"] == 1 and inboxes["bot"]["read"] == 1 and inboxes["bot"]["total"] == 2
    assert inboxes["bot"]["description"] == "The bot" and inboxes["bot"]["known"]
    assert inboxes["other"]["total"] == 0


def test_inbox_lists_newest_first_without_marking_read(client):
    first = Mailbox.send("human", "bot", "one", "x" * 300)
    second = Mailbox.send("other", "bot", "two", "short")

    res = client.get("/api/v1/mail/inboxes/bot")
    assert res.status_code == 200
    assert res.json()["next_before"] is None
    headers = res.json()["messages"]
    assert [h["id"] for h in headers] == [second["id"], first["id"]]
    assert headers[1]["preview"].endswith("...") and len(headers[1]["preview"]) == 163
    assert all(h["state"] == "unread" for h in headers)
    assert Mailbox("bot").status(first["id"])[0] == "unread"


def test_inbox_without_read_messages(client):
    first = Mailbox.send("human", "bot", "one", "1")
    Mailbox.send("human", "bot", "two", "2")
    Mailbox("bot").read(first["id"])
    headers = client.get("/api/v1/mail/inboxes/bot?include_read=false").json()["messages"]
    assert [h["subject"] for h in headers] == ["two"]


def test_message_with_reply_and_mark_read(client):
    question = Mailbox.send("human", "bot", "q", "question?")
    answer = Mailbox.send("bot", "human", "re: q", "answer", reply_to=question["id"])

    res = client.get(f"/api/v1/mail/inboxes/bot/messages/{question['id']}")
    assert res.status_code == 200
    data = res.json()
    assert data["message"]["body"] == "question?" and data["state"] == "unread"
    assert data["reply"]["id"] == answer["id"]

    res = client.get(f"/api/v1/mail/inboxes/bot/messages/{question['id']}?mark_read=true")
    assert res.json()["state"] == "read"
    assert Mailbox("bot").status(question["id"])[0] == "read"


def test_errors(client):
    assert client.get("/api/v1/mail/inboxes/Not Valid").status_code == 400
    assert client.get("/api/v1/mail/inboxes/bot/messages/nope").status_code == 400
    assert client.get("/api/v1/mail/inboxes/bot/messages/0123456789ab").status_code == 404


def test_send_as_human(client):
    res = client.post("/api/v1/mail/send", json={"to": " Bot ", "subject": " hi ", "body": "hello"})
    assert res.status_code == 201
    data = res.json()
    assert data["to"] == "bot" and data["message"]["from"] == "human" and data["message"]["subject"] == "hi"
    assert [h["id"] for h in Mailbox("bot").list()] == [data["id"]]


def test_send_reply_and_channel_post(client):
    question = Mailbox.send("bot", "human", "q", "question?")
    res = client.post("/api/v1/mail/send", json={"to": "bot", "subject": "re: q", "body": "a",
                                                 "reply_to": question["id"]})
    assert res.status_code == 201
    assert Mailbox("human").find_reply(question["id"]) is None  # the reply is in bot's inbox
    assert Mailbox("bot").find_reply(question["id"])["id"] == res.json()["id"]
    assert client.post("/api/v1/mail/send", json={"to": "@blackboard", "subject": "t", "body": "b"}).status_code == 201


@pytest.mark.parametrize("payload", [
    {"to": "human", "subject": "s", "body": "b"},
    {"to": "nobody", "subject": "s", "body": "b"},
    {"to": "bot", "subject": " ", "body": "b"},
    {"to": "bot", "subject": "s", "body": ""},
    {"to": "bot", "subject": "s", "body": "b", "reply_to": "nope"},
])
def test_send_rejects_invalid(client, payload):
    assert client.post("/api/v1/mail/send", json=payload).status_code in (400, 422)


def test_channels_are_listed_with_their_posts(client):
    Mailbox.send("bot", "@blackboard", "topic", "first")
    post = Mailbox.send("other", "@blackboard", "topic", "second")
    Mailbox.send("bot", "@team", "hello", "team post")

    inboxes = {i["agent"]: i for i in client.get("/api/v1/mail/inboxes").json()}
    assert inboxes["@blackboard"]["channel"] and inboxes["@blackboard"]["posted"] == 2
    assert inboxes["@blackboard"]["description"] == "The shared blackboard"
    assert inboxes["@team"]["total"] == 1
    assert not inboxes["bot"]["channel"]

    headers = client.get("/api/v1/mail/inboxes/@blackboard").json()["messages"]
    assert [h["preview"] for h in headers] == ["second", "first"]
    assert all(h["state"] == "posted" for h in headers)
    page = client.get("/api/v1/mail/inboxes/@blackboard?limit=1").json()
    assert [h["preview"] for h in page["messages"]] == ["second"] and page["next_before"]

    data = client.get(f"/api/v1/mail/inboxes/@blackboard/messages/{post['id']}?mark_read=true").json()
    assert data["message"]["body"] == "second" and data["state"] == "posted"


def test_empty_blackboard_is_always_listed(client):
    inboxes = {i["agent"]: i for i in client.get("/api/v1/mail/inboxes").json()}
    assert inboxes["@blackboard"]["total"] == 0
    assert client.get("/api/v1/mail/inboxes/@blackboard").json() == {"messages": [], "next_before": None}
    assert client.get("/api/v1/mail/inboxes/@Bad!").status_code == 400


@pytest.mark.parametrize("name", ["bot", "@blackboard"])
def test_pages_go_back_through_all_messages(client, name):
    sent = [Mailbox.send("human", name, f"m{i}", "x")["id"] for i in range(7)]
    seen, before, pages = [], None, 0
    while True:
        query = "?limit=3" + (f"&before={before}" if before else "")
        page = client.get(f"/api/v1/mail/inboxes/{name}{query}").json()
        assert len(page["messages"]) <= 3
        seen += [h["id"] for h in page["messages"]]
        pages += 1
        before = page["next_before"]
        if before is None:
            break
    assert pages == 3
    assert seen == list(reversed(sent))  # newest first, none twice or missing


def test_page_of_unread_only_skips_read_messages(client):
    ids = [Mailbox.send("human", "bot", f"m{i}", "x")["id"] for i in range(4)]
    Mailbox("bot").read(ids[2])
    page = client.get("/api/v1/mail/inboxes/bot?include_read=false&limit=2").json()
    assert [h["id"] for h in page["messages"]] == [ids[3], ids[1]]
    page = client.get(f"/api/v1/mail/inboxes/bot?include_read=false&limit=2&before={page['next_before']}").json()
    assert [h["id"] for h in page["messages"]] == [ids[0]] and page["next_before"] is None
