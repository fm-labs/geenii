"""The imap service, against an in-memory fake of imaplib.IMAP4"""

import re
from datetime import date
from email.message import EmailMessage

import pytest

from geenii.flow import Flow
from geenii.flow.service.imap import ImapService, imap_date, search_criteria


def _message(subject: str, sender: str, body: str, attachment: tuple[str, bytes] | None = None) -> bytes:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = "me@example.com"
    msg["Date"] = "Fri, 11 Dec 2026 09:30:00 +0000"
    msg["Message-ID"] = f"<{subject.replace(' ', '')}@example.com>"
    msg.set_content(body)
    msg.add_alternative(f"<p>{body}</p>", subtype="html")
    if attachment:
        msg.add_attachment(attachment[1], maintype="application", subtype="octet-stream", filename=attachment[0])
    return msg.as_bytes()


class FakeImap:
    """Just enough of imaplib.IMAP4 for the service"""

    instances: list["FakeImap"] = []
    capabilities_default = ("IMAP4REV1", "MOVE")

    def __init__(self, host, port, timeout=None):
        self.host, self.port = host, port
        self.capabilities = self.capabilities_default
        self.logged_in = None
        self.selected = None
        self.readonly = None
        self.searches: list[str] = []
        self.logged_out = False
        self.folders = {
            "INBOX": {
                1: {"flags": {"\\Seen"}, "raw": _message("Old news", "Ann <ann@example.com>", "old")},
                2: {
                    "flags": set(),
                    "raw": _message("Report", "Bob <bob@example.com>", "see attached", ("r.csv", b"a,b\n")),
                },
                3: {"flags": set(), "raw": _message("Hello", "Ann <ann@example.com>", "hi")},
            },
            "Archive": {},
        }
        FakeImap.instances.append(self)

    def login(self, user, password):
        self.logged_in = (user, password)
        return "OK", [b"logged in"]

    def select(self, mailbox, readonly=False):
        name = mailbox.strip('"')
        if name not in self.folders:
            return "NO", [b"no such folder"]
        self.selected, self.readonly = name, readonly
        return "OK", [str(len(self.folders[name])).encode()]

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren) "/" "Archive"']

    def _uid_set(self, text):
        box = self.folders[self.selected]
        return [int(u) for u in text.split(",") if int(u) in box]

    def uid(self, command, *args):
        box = self.folders[self.selected]
        if command == "SEARCH":
            query = args[1]
            self.searches.append(query)
            uids = sorted(box)
            if "UNSEEN" in query:
                uids = [u for u in uids if "\\Seen" not in box[u]["flags"]]
            m = re.search(r'FROM "([^"]+)"', query)
            if m:
                uids = [u for u in uids if m.group(1).encode() in box[u]["raw"]]
            return "OK", [" ".join(map(str, uids)).encode()]
        if command == "FETCH":
            out = []
            for u in self._uid_set(args[0]):
                if "BODY[]" in args[1] and "PEEK" not in args[1]:
                    box[u]["flags"].add("\\Seen")
                raw = box[u]["raw"]
                if "HEADER.FIELDS" in args[1]:
                    raw = raw.split(b"\n\n", 1)[0] + b"\n\n"
                flags = " ".join(sorted(box[u]["flags"]))
                out.append(
                    (
                        f"{u} (UID {u} RFC822.SIZE {len(box[u]['raw'])} FLAGS ({flags}) BODY[] {{{len(raw)}}}".encode(),
                        raw,
                    )
                )
                out.append(b")")
            return "OK", out
        if self.readonly:
            return "NO", [b"read-only"]
        if command == "STORE":
            op, flag = args[1], args[2].strip("()")
            for u in self._uid_set(args[0]):
                (box[u]["flags"].add if op == "+FLAGS" else box[u]["flags"].discard)(flag)
            return "OK", [None]
        if command in ("MOVE", "COPY"):
            target = self.folders[args[1].strip('"')]
            for u in self._uid_set(args[0]):
                target[u] = {"flags": set(box[u]["flags"]), "raw": box[u]["raw"]}
                if command == "MOVE":
                    del box[u]
            return "OK", [None]
        raise AssertionError(f"unexpected UID {command}")

    def expunge(self):
        box = self.folders[self.selected]
        for u in [u for u, m in box.items() if "\\Deleted" in m["flags"]]:
            del box[u]
        return "OK", [None]

    def close(self):
        self.selected = None
        return "OK", [None]

    def logout(self):
        self.logged_out = True
        return "BYE", [None]


@pytest.fixture
def fake(monkeypatch):
    FakeImap.instances.clear()
    monkeypatch.setattr(ImapService, "imap_class", FakeImap)
    return FakeImap


SERVICES = {
    "mail": {"type": "imap", "config": {"host": "imap.example.com", "username": "me", "password": "${secrets.IMAP_PW}"}}
}


def _call(step_id, method, depends_on=None, **args):
    step = {"id": step_id, "processor": "service_call", "config": {"service": "mail", "method": method, "args": args}}
    if depends_on:
        step["depends_on"] = depends_on
    return step


def _run(steps):
    flow = Flow("mail", steps, services=SERVICES, secrets={"IMAP_PW": {}})
    return flow.run(env={"IMAP_PW": "pw"})


def test_list_messages(fake):
    result = _run(
        [
            _call("all", "list_messages"),
            _call("unseen", "list_messages", "all", unseen=True, sender="ann@example.com", limit=5),
            _call("folders", "list_folders", "unseen"),
        ]
    )
    assert result.status == "success", [r.error for r in result.results.values() if r.error]
    listed = result.get("all").output
    assert [m["uid"] for m in listed] == ["3", "2", "1"]  # newest first
    first = listed[0]
    assert first["subject"] == "Hello"
    assert first["from_address"] == "ann@example.com"
    assert first["to"] == ["me@example.com"]
    assert first["date"] == "2026-12-11T09:30:00+00:00"
    assert first["seen"] is False and listed[2]["seen"] is True
    assert "text" not in first  # headers only
    assert [m["uid"] for m in result.get("unseen").output] == ["3"]
    assert result.get("folders").output == ["INBOX", "Archive"]
    imap = fake.instances[0]
    assert imap.logged_in == ("me", "pw") and imap.port == 993 and imap.logged_out
    assert imap.searches == ["ALL", 'UNSEEN FROM "ann@example.com"']


def test_fetch_with_attachments(fake, tmp_path):
    result = _run(
        [
            _call("peek", "fetch", uid=2, save_attachments=str(tmp_path / "att")),
            _call("listed", "list_messages", "peek", unseen=True),
            _call("read", "fetch", "listed", uid="3", mark_seen=True),
            _call("after", "list_messages", "read", unseen=True),
        ]
    )
    assert result.status == "success", [r.error for r in result.results.values() if r.error]
    msg = result.get("peek").output
    assert msg["subject"] == "Report"
    assert msg["text"].strip() == "see attached"
    assert msg["html"].strip() == "<p>see attached</p>"
    assert msg["attachments"] == [
        {
            "filename": "r.csv",
            "content_type": "application/octet-stream",
            "size": 4,
            "path": str(tmp_path / "att" / "r.csv"),
        }
    ]
    assert (tmp_path / "att" / "r.csv").read_bytes() == b"a,b\n"
    assert [m["uid"] for m in result.get("listed").output] == ["3", "2"]  # peeking didn't mark it seen
    assert [m["uid"] for m in result.get("after").output] == ["2"]


def test_mark_seen_move_delete(fake):
    result = _run(
        [
            _call("seen", "mark_seen", uids=[2, 3]),
            _call("unseen", "list_messages", "seen", unseen=True),
            _call("unmark", "mark_seen", "unseen", uids="3", seen=False),
            _call("move", "move", "unmark", uids=[3], target="Archive"),
            _call("archive", "list_messages", "move", folder="Archive"),
            _call("delete", "delete", "archive", uids=1),
            _call("inbox", "list_messages", "delete"),
        ]
    )
    assert result.status == "success", [r.error for r in result.results.values() if r.error]
    assert result.get("unseen").output == []
    archived = result.get("archive").output
    assert [(m["uid"], m["seen"]) for m in archived] == [("3", False)]
    assert [m["uid"] for m in result.get("inbox").output] == ["2"]


def test_move_without_move_capability(fake, monkeypatch):
    monkeypatch.setattr(FakeImap, "capabilities_default", ("IMAP4REV1",))
    result = _run([_call("move", "move", uids=1, target="Archive"), _call("inbox", "list_messages", "move")])
    assert result.status == "success", result.get("move").error
    assert [m["uid"] for m in result.get("inbox").output] == ["3", "2"]
    assert 1 in fake.instances[0].folders["Archive"]


def test_errors(fake):
    result = _run(
        [
            {**_call("bad_folder", "list_messages", folder="Nope"), "on_error": "continue"},
            {**_call("bad_uid", "fetch", uid="1 OR 2"), "on_error": "continue"},
            {**_call("missing", "fetch", uid=99), "on_error": "continue"},
        ]
    )
    assert "select Nope failed: no such folder" in result.get("bad_folder").error
    assert "Invalid message UIDs" in result.get("bad_uid").error
    assert "No message with UID 99" in result.get("missing").error


def test_search_criteria_and_dates():
    assert search_criteria() == "ALL"
    assert imap_date("2026-12-01") == "01-Dec-2026"
    assert imap_date(date(2026, 3, 9)) == "09-Mar-2026"
    q = search_criteria(unseen=True, subject='say "hi"', since="2026-12-01", criteria="FLAGGED")
    assert q == 'FLAGGED UNSEEN SUBJECT "say \\"hi\\"" SINCE 01-Dec-2026'
    assert re.fullmatch(r"SINCE \d\d-\w{3}-\d{4}", search_criteria(since="7d"))
