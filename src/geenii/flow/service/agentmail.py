from typing import Any

import pydantic

from geenii.flow.service.base import FlowService, register_service, service_method


class AgentmailServiceConfig(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="forbid")

    agent: str = pydantic.Field(..., description="The agent name the flow sends and reads mail as, e.g. hn-scraper")


@register_service("agentmail")
class AgentmailService(FlowService):
    """
    Agent mail and the blackboard, as one agent: send messages to agents or channels ('@name'),
    read that agent's inbox, post to and read the blackboard. Lets a flow take an agent's place.
    """

    config_model = AgentmailServiceConfig
    title = "Agent mail"
    category = "communication"
    icon = "mail"

    def open(self):
        from geenii.ibc.comms import Blackboard, Mailbox, check_agent_name

        self.agent = check_agent_name(self.config.agent)
        self.mailbox = Mailbox(self.agent)
        self.board = Blackboard()

    def values(self) -> dict:
        return {"agent": self.config.agent}

    @service_method
    def send(self, to: str, subject: str, body: str, reply_to: str | None = None) -> dict:
        """Send a message to an agent's inbox, or post it to a channel ('@name')"""
        from geenii.ibc.comms import Mailbox, is_channel, known_agents

        to = to.strip().lower()
        if to == self.agent:
            raise ValueError("An agent can't send mail to itself")
        if not is_channel(to) and to not in known_agents():
            raise ValueError(f"Unknown agent {to!r}. Known: {', '.join(sorted(known_agents()))}")
        message = Mailbox.send(self.agent, to, subject, body, reply_to=reply_to or None)
        return {"sent": True, "id": message["id"], "to": to}

    @service_method
    def check_inbox(self) -> list[dict]:
        """The new messages in full; they are marked read"""
        return [self.mailbox.read(h["id"]) for h in self.mailbox.list()]

    @service_method
    def list_inbox(self, include_read: bool = False) -> list[dict]:
        """Message headers, without marking them read"""
        return self.mailbox.list(include_read=include_read)

    @service_method
    def read(self, message_id: str) -> dict:
        """One message by id (marks it read)"""
        return self.mailbox.read(message_id)

    @service_method
    def blackboard_post(self, topic: str, text: str) -> Any:
        """Post a note to the shared blackboard"""
        return self.board.post(self.agent, topic, text)

    @service_method
    def blackboard_read(self, topic: str | None = None, limit: int = 20) -> list[dict]:
        """The latest blackboard entries (of one topic)"""
        return self.board.read(topic=topic or None, limit=limit)
