import email
import email.policy
import email.utils
import imaplib
import re
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import pydantic

from geenii.flow.duration import to_seconds
from geenii.flow.service.base import FlowService, register_service, service_method

_HEADER_FIELDS = "SUBJECT FROM TO CC DATE MESSAGE-ID"
_META = re.compile(rb"UID (\d+)|RFC822\.SIZE (\d+)|FLAGS \(([^)]*)\)")
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


class ImapServiceConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    host: str
    port: int | None = pydantic.Field(None, description="Default: 993 with ssl, else 143")
    username: str
    password: str | None = pydantic.Field(None, description="Use ${secrets.IMAP_PASSWORD}")
    ssl: bool = pydantic.Field(True, description="Connect with SSL/TLS (port 993)")
    starttls: bool = pydantic.Field(False, description="Without ssl: upgrade the connection with STARTTLS")
    folder: str = pydantic.Field("INBOX", description="The default folder")
    timeout: float = 30.0


class ImapError(RuntimeError):
    pass


def _quote(folder: str) -> str:
    return '"' + folder.replace("\\", "\\\\").replace('"', '\\"') + '"'


def imap_date(value: str | date) -> str:
    """A date for SEARCH SINCE/BEFORE: a date, an ISO date, or a duration back from today (e.g. 7d)"""
    if isinstance(value, datetime):
        d = value.date()
    elif isinstance(value, date):
        d = value
    else:
        try:
            d = date.fromisoformat(str(value))
        except ValueError:
            d = (datetime.now(UTC) - timedelta(seconds=to_seconds(value))).date()
    return f"{d.day:02d}-{_MONTHS[d.month - 1]}-{d.year}"


def _imap_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def search_criteria(
    unseen: bool = False,
    sender: str | None = None,
    subject: str | None = None,
    since: str | None = None,
    before: str | None = None,
    criteria: str | None = None,
) -> str:
    parts = []
    if criteria:
        parts.append(criteria)
    if unseen:
        parts.append("UNSEEN")
    if sender:
        parts.append(f"FROM {_imap_string(sender)}")
    if subject:
        parts.append(f"SUBJECT {_imap_string(subject)}")
    if since:
        parts.append(f"SINCE {imap_date(since)}")
    if before:
        parts.append(f"BEFORE {imap_date(before)}")
    return " ".join(parts) or "ALL"


def _parse_fetch(data: list) -> list[tuple[dict, bytes]]:
    """FETCH response items: ({uid, size, flags}, literal bytes)"""
    out = []
    for item in data:
        if not isinstance(item, tuple):
            continue
        meta: dict[str, Any] = {"uid": None, "size": None, "flags": []}
        for uid, size, flags in _META.findall(item[0]):
            if uid:
                meta["uid"] = uid.decode()
            if size:
                meta["size"] = int(size)
            if flags:
                meta["flags"] = flags.decode().split()
        out.append((meta, item[1]))
    return out


def _addresses(value: str | None) -> list[str]:
    return [addr for _, addr in email.utils.getaddresses([value])] if value else []


def _iso_date(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return email.utils.parsedate_to_datetime(value).isoformat()
    except TypeError, ValueError:
        return None


def _summary(meta: dict, msg: EmailMessage) -> dict:
    return {
        "uid": meta["uid"],
        "subject": str(msg["subject"] or ""),
        "from": str(msg["from"] or ""),
        "from_address": (_addresses(str(msg["from"])) or [None])[0] if msg["from"] else None,
        "to": _addresses(str(msg["to"])) if msg["to"] else [],
        "cc": _addresses(str(msg["cc"])) if msg["cc"] else [],
        "date": _iso_date(str(msg["date"]) if msg["date"] else None),
        "message_id": str(msg["message-id"] or "") or None,
        "size": meta["size"],
        "flags": meta["flags"],
        "seen": "\\Seen" in meta["flags"],
    }


def _safe_name(name: str, taken: set[str]) -> str:
    name = Path(name.replace("\\", "/")).name.strip() or "attachment"
    base, n = name, 1
    while name in taken:
        stem, dot, suffix = base.rpartition(".")
        name = f"{stem}_{n}.{suffix}" if dot and stem else f"{base}_{n}"
        n += 1
    taken.add(name)
    return name


@register_service("imap")
class ImapService(FlowService):
    """
    Reads email from an IMAP server: search and list messages, fetch one with its text and
    attachments, mark messages seen, move them to another folder. Messages are addressed by UID.
    """

    config_model = ImapServiceConfig
    title = "Email (IMAP)"
    category = "communication"
    icon = "inbox"
    thread_safe = False  # one IMAP connection

    # override in tests
    imap_class: type | None = None

    def open(self):
        c: ImapServiceConfig = self.config
        port = c.port or (993 if c.ssl else 143)
        cls = self.imap_class or (imaplib.IMAP4_SSL if c.ssl else imaplib.IMAP4)
        self.imap = cls(c.host, port, timeout=c.timeout)
        if c.starttls and not c.ssl:
            self.imap.starttls()
        self.imap.login(c.username, c.password or "")
        self._selected: str | None = None

    def close(self):
        imap = getattr(self, "imap", None)
        if imap is not None:
            try:
                if getattr(self, "_selected", None) is not None:
                    imap.close()
                imap.logout()
            except imaplib.IMAP4.error, OSError:
                pass
            self.imap = None

    def values(self) -> dict:
        return {"host": self.config.host, "username": self.config.username, "folder": self.config.folder}

    def _check(self, result: tuple, what: str) -> list:
        status, data = result
        if status != "OK":
            detail = b" ".join(d for d in data if isinstance(d, bytes)).decode(errors="replace")
            raise ImapError(f"IMAP {what} failed: {detail or status}")
        return data

    def _select(self, folder: str | None, readonly: bool = False) -> str:
        folder = folder or self.config.folder
        # re-select when switching folders; a read-only selection is upgraded when needed
        key = f"{folder}\0{readonly}"
        if self._selected != key:
            self._check(self.imap.select(_quote(folder), readonly=readonly), f"select {folder}")
            self._selected = key
        return folder

    def _uids(self, uids: str | int | list) -> str:
        values = uids if isinstance(uids, list) else [uids]
        text = ",".join(str(u).strip() for u in values)
        if not text or not re.fullmatch(r"[0-9,:*]+", text):
            raise ValueError(f"Invalid message UIDs: {uids!r}")
        return text

    @service_method
    def list_folders(self) -> list[str]:
        """The folder names"""
        data = self._check(self.imap.list(), "list")
        names = []
        for line in data:
            if isinstance(line, bytes):
                m = re.match(rb'\(.*?\) (?:"[^"]*"|NIL) (.+)$', line)
                if m:
                    name = m.group(1).decode()
                    names.append(name[1:-1].replace('\\"', '"') if name.startswith('"') else name)
        return names

    @service_method
    def list_messages(
        self,
        folder: str | None = None,
        unseen: bool = False,
        sender: str | None = None,
        subject: str | None = None,
        since: str | None = None,
        before: str | None = None,
        criteria: str | None = None,
        limit: int | None = 50,
        newest_first: bool = True,
    ) -> list[dict]:
        """
        Search a folder and list the messages (headers, size, flags; not the bodies).
        since/before: a date (2026-12-01) or a duration back from today (7d).
        criteria: raw IMAP search keys, added to the others.
        """
        self._select(folder, readonly=True)
        query = search_criteria(unseen, sender, subject, since, before, criteria)
        data = self._check(self.imap.uid("SEARCH", None, query), "search")
        uids = data[0].split() if data and data[0] else []
        if newest_first:
            uids = list(reversed(uids))
        if limit is not None:
            uids = uids[:limit]
        if not uids:
            return []
        fetched = self._check(
            self.imap.uid(
                "FETCH",
                b",".join(uids).decode(),
                f"(UID RFC822.SIZE FLAGS BODY.PEEK[HEADER.FIELDS ({_HEADER_FIELDS})])",
            ),
            "fetch",
        )
        by_uid = {}
        for meta, raw in _parse_fetch(fetched):
            msg = email.message_from_bytes(raw, policy=email.policy.default)
            by_uid[meta["uid"]] = _summary(meta, msg)
        return [by_uid[u.decode()] for u in uids if u.decode() in by_uid]

    @service_method
    def fetch(
        self,
        uid: str | int,
        folder: str | None = None,
        mark_seen: bool = False,
        save_attachments: str | None = None,
    ) -> dict:
        """
        One message: headers, text and html bodies, and its attachments (names, types, sizes).
        save_attachments: a directory to save the attachments to (their paths are in the output).
        """
        uid = self._uids(uid)
        if "," in uid or ":" in uid:
            raise ValueError("fetch takes one UID")
        self._select(folder, readonly=not mark_seen)
        item = "(UID RFC822.SIZE FLAGS BODY[])" if mark_seen else "(UID RFC822.SIZE FLAGS BODY.PEEK[])"
        parsed = _parse_fetch(self._check(self.imap.uid("FETCH", uid, item), "fetch"))
        if not parsed:
            raise ImapError(f"No message with UID {uid}")
        meta, raw = parsed[0]
        meta["uid"] = meta["uid"] or uid
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        result = _summary(meta, msg)
        text = msg.get_body(preferencelist=("plain",))
        html = msg.get_body(preferencelist=("html",))
        result["text"] = text.get_content() if text is not None else None
        result["html"] = html.get_content() if html is not None else None
        target = Path(save_attachments).expanduser().resolve() if save_attachments else None
        if target is not None:
            target.mkdir(parents=True, exist_ok=True)
        attachments, taken = [], set()
        for part in msg.iter_attachments():
            payload = part.get_payload(decode=True) or b""
            info = {
                "filename": part.get_filename(),
                "content_type": part.get_content_type(),
                "size": len(payload),
            }
            if target is not None:
                path = target / _safe_name(part.get_filename() or "attachment", taken)
                path.write_bytes(payload)
                info["path"] = str(path)
            attachments.append(info)
        result["attachments"] = attachments
        return result

    @service_method
    def mark_seen(self, uids: str | int | list, folder: str | None = None, seen: bool = True) -> dict:
        """Mark messages as seen (or unseen with seen: false)"""
        uid_set = self._uids(uids)
        self._select(folder)
        self._check(self.imap.uid("STORE", uid_set, "+FLAGS" if seen else "-FLAGS", "(\\Seen)"), "store")
        return {"uids": uid_set, "seen": seen}

    @service_method
    def move(self, uids: str | int | list, target: str, folder: str | None = None) -> dict:
        """Move messages to another folder"""
        uid_set = self._uids(uids)
        self._select(folder)
        caps = getattr(self.imap, "capabilities", ()) or ()
        if "MOVE" in caps:
            self._check(self.imap.uid("MOVE", uid_set, _quote(target)), "move")
        else:
            self._check(self.imap.uid("COPY", uid_set, _quote(target)), "copy")
            self._check(self.imap.uid("STORE", uid_set, "+FLAGS", "(\\Deleted)"), "store")
            self._check(self.imap.expunge(), "expunge")
        return {"uids": uid_set, "target": target}

    @service_method
    def delete(self, uids: str | int | list, folder: str | None = None) -> dict:
        """Delete messages for good (flag them deleted and expunge). To keep them, move them to Trash instead."""
        uid_set = self._uids(uids)
        self._select(folder)
        self._check(self.imap.uid("STORE", uid_set, "+FLAGS", "(\\Deleted)"), "store")
        self._check(self.imap.expunge(), "expunge")
        return {"uids": uid_set}
