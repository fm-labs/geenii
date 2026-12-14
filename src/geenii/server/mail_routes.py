"""
HTTP routes for viewing agent mail (geenii.ibc.comms): the inboxes of the agents, the channels ('@name', such as
the blackboard) and their messages, and sending mail as the human.

For the console's inbox viewer. Viewing a message does not mark it read unless asked
(`mark_read=true`): a worker takes only unread mail, so an agent's message that the viewer marked read
would never be answered. Channel posts have no read state (each agent has its own cursor), so viewing
them changes nothing.
"""

from __future__ import annotations

import pydantic
from fastapi import APIRouter, HTTPException, Query

from geenii.datamodels import Problem
from geenii.ibc.comms import _MESSAGE_ID_RE, BLACKBOARD, HUMAN, Mailbox, check_recipient, is_channel, known_agents
from geenii.ibc.mailstore import FAILED, POSTED, PROCESSING, READ, UNREAD, default_mailbox_store

router = APIRouter(prefix="/mail", tags=["mail"])

ALL_STATES = (UNREAD, PROCESSING, READ, FAILED)
CHANNEL_DESCRIPTIONS = {BLACKBOARD: "The shared blackboard"}


def _recipient(name: str) -> str:
    """A valid agent or channel name, else 400."""
    try:
        return check_recipient(name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _header(message: dict, state: str, owner: str | None, preview_chars: int) -> dict:
    header = {
        "id": message.get("id"),
        "ts": message.get("ts"),
        "from": message.get("from"),
        "to": message.get("to"),
        "subject": message.get("subject"),
        "reply_to": message.get("reply_to"),
        "state": state,
        "owner": owner,
        "attachments": len(message.get("attachments") or []),
    }
    if preview_chars:
        body = message.get("body") or ""
        header["preview"] = body[:preview_chars] + ("..." if len(body) > preview_chars else "")
    return header


@router.get("/inboxes")
def list_inboxes() -> list[dict]:
    """
    The inboxes: every known agent (and the human) plus any other recipient with mail, with the number of
    messages per state; then the channels ('@name', always the blackboard) with their number of posts.
    """
    store = default_mailbox_store()
    try:
        agents = known_agents()
    except Exception:  # a broken agent config shouldn't hide the mail
        agents = {HUMAN: "The human user"}
    counts = store.inboxes()
    inboxes = []
    for name in sorted(set(agents) | set(counts), key=lambda n: (n != HUMAN, n)):
        c = counts.get(name, {})
        inboxes.append(
            {
                "agent": name,
                "description": agents.get(name, ""),
                "channel": False,
                "known": name in agents,
                **{state: c.get(state, 0) for state in ALL_STATES},
                POSTED: 0,
                "total": sum(c.values()),
            }
        )
    channels = {BLACKBOARD: 0, **store.channels()}
    for name in sorted(channels):
        inboxes.append(
            {
                "agent": name,
                "description": CHANNEL_DESCRIPTIONS.get(name, ""),
                "channel": True,
                "known": True,
                **{state: 0 for state in ALL_STATES},
                POSTED: channels[name],
                "total": channels[name],
            }
        )
    return inboxes


@router.get("/inboxes/{agent}", responses={400: {"model": Problem, "description": "Invalid agent or channel name"}})
def list_messages(
    agent: str,
    include_read: bool = Query(True, description="Also read and failed messages, not only unread and processing"),
    preview_chars: int = Query(160, ge=0, le=2000, description="Length of the body preview, 0 for none"),
    limit: int = Query(50, ge=1, le=500, description="Messages per page"),
    before: int | None = Query(None, ge=1, description="Only messages older than this cursor: `next_before` of "
                                                        "the previous page"),
) -> dict:
    """
    One page of message headers of AGENT's inbox, or of a channel's posts ('@name'), newest first.
    `next_before` is the cursor for the next (older) page, null on the last page. Nothing is marked read.
    """
    name = _recipient(agent)
    if is_channel(name):
        states = (POSTED,)
    else:
        states = ALL_STATES if include_read else (UNREAD, PROCESSING)
    rows = default_mailbox_store().page(name, states, before=before, limit=limit + 1)  # one more: is there a next page?
    more = len(rows) > limit
    rows = rows[:limit]
    messages = [{**_header(m, state, owner, preview_chars), "cursor": seq} for seq, m, state, owner in rows]
    return {"messages": messages, "next_before": rows[-1][0] if more else None}


@router.get(
    "/inboxes/{agent}/messages/{message_id}",
    responses={
        400: {"model": Problem, "description": "Invalid agent or channel name or message id"},
        404: {"model": Problem, "description": "No such message"},
    },
)
def get_message(
    agent: str,
    message_id: str,
    mark_read: bool = Query(False, description="Mark the message read if it is unread"),
) -> dict:
    """One message of AGENT's inbox (or a channel's post) in full, with its state, holder and the reply to it
    in the sender's inbox (if any)."""
    name = _recipient(agent)
    if not _MESSAGE_ID_RE.fullmatch(message_id):
        raise HTTPException(status_code=400, detail=f"Invalid message id {message_id!r}")
    store = default_mailbox_store()
    found = store.get(name, message_id)
    if found is None:
        where = name if is_channel(name) else f"the inbox of {name}"
        raise HTTPException(status_code=404, detail=f"No message {message_id} in {where}")
    message, state, owner = found
    if mark_read and state == UNREAD and store.mark_read(name, message_id):
        state = READ
    reply = None
    sender = message.get("from")
    if sender:
        try:
            reply = Mailbox(sender).find_reply(message_id)
        except ValueError:
            reply = None
    return {"message": message, "state": state, "owner": owner, "reply": reply}


class SendInput(pydantic.BaseModel):
    """A message the human sends to an agent's inbox or posts to a channel ('@name')."""

    model_config = {"extra": "forbid"}

    to: str = pydantic.Field(..., min_length=1)
    subject: str
    body: str
    reply_to: str | None = None


@router.post("/send", status_code=201, responses={400: {"model": Problem, "description": "Invalid message"}})
def send_message(data: SendInput) -> dict:
    """Send a message as the human. The sender is always 'human'."""
    to = data.to.strip().lower()
    if to == HUMAN:
        raise HTTPException(status_code=400, detail="The human can't send mail to itself")
    if not is_channel(to):
        try:
            agents = known_agents()
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Could not load the agents: {e}")
        if to not in agents:
            raise HTTPException(status_code=400, detail=f"Unknown agent {to!r}. Known: {', '.join(sorted(agents))}")
    reply_to = (data.reply_to or "").strip() or None
    if reply_to and not _MESSAGE_ID_RE.fullmatch(reply_to):
        raise HTTPException(status_code=400, detail=f"Invalid message id {reply_to!r}")
    try:
        message = Mailbox.send(HUMAN, to, data.subject, data.body, reply_to=reply_to)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"sent": True, "id": message["id"], "to": to, "message": message}
