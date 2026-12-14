import logging
import queue
import threading
from collections.abc import Iterator

from geenii.agent.base_agent import BaseAgent
from geenii.chat_models import (
    ContentPart,
    ToolCallResultContent,
    UserInteractionContent,
)
from geenii.datamodels import (
    ChatDoneEvent,
    ChatErrorEvent,
    ChatMessage,
    ChatMessageEvent,
    ChatStatusEvent,
    ChatStreamEvent,
    ModelMessage,
)
from geenii.hitl import WebHumanInTheLoopController

logger = logging.getLogger(__name__)

_END = object()


class AgentBusyError(RuntimeError):
    """The conversation already has a running turn."""


class WebAgentRunner:
    """
    Runs one agent conversation for web clients.

    - One turn at a time: `start()` raises AgentBusyError while a turn is running.
    - The turn runs in its own thread and always runs to completion (or cancellation), independent of the
      consumer of the returned event stream, so a client that disconnects never leaves the conversation busy.
    - Tool approvals: approval requests are streamed to the client, which answers them via `respond()`.
      `pending_interactions()` lists the unanswered ones, so a client that reconnected can still answer them.
    - `cancel()` rejects pending approvals and ends the turn at the next message. It only applies to a running
      turn: a cancel while idle does nothing, so it cannot affect the next turn.
    - While the stream is idle (e.g. waiting for an approval), the last status event is repeated every
      `keepalive_interval` seconds, so proxies and clients do not drop the connection.
    """

    keepalive_interval: float = 15

    def __init__(self, agent: BaseAgent, hitl: WebHumanInTheLoopController):
        self.agent = agent
        self.hitl = hitl
        self._turn = threading.Lock()
        self._cancelled = threading.Event()
        # serializes the start of a turn (its state reset) with cancel(), so a cancel either hits a running turn or none
        self._state = threading.Lock()
        self._closed = False
        # approval requests streamed in the current turn, by interaction id
        self._interactions_lock = threading.Lock()
        self._interactions: dict[str, UserInteractionContent] = {}

    @property
    def busy(self) -> bool:
        return self._turn.locked()

    def envelope(self, message: ModelMessage) -> ChatMessage:
        return ChatMessage(
            id=message.id,
            timestamp=message.timestamp,
            sender_id="user" if message.role == "user" else f"{self.agent.name}#{self.agent.model}",
            context_id=self.agent.context_id,
            message=message,
        )

    def start(self, content: str | list[ContentPart]) -> Iterator[ChatStreamEvent]:
        """Start a turn and return its event stream (ends after a `done` or `error` event)."""
        if not self._turn.acquire(blocking=False):
            # a closed runner holds its turn lock for good
            raise AgentBusyError(f"Conversation {self.agent.context_id} is busy")
        try:
            with self._state:
                self._cancelled.clear()
                self.hitl.reset()
                with self._interactions_lock:
                    self._interactions.clear()

            events: queue.Queue = queue.Queue()
            threading.Thread(
                target=self._run_turn,
                args=(content, events),
                daemon=True,
                name=f"agent-turn-{self.agent.context_id}",
            ).start()
        except BaseException:
            # the turn thread never started, so it cannot release the lock
            self._turn.release()
            raise
        return self._read(events)

    def _read(self, events: queue.Queue) -> Iterator[ChatStreamEvent]:
        status = ChatStatusEvent(status="thinking")
        while True:
            try:
                event = events.get(timeout=self.keepalive_interval)
            except queue.Empty:
                # keepalive: nothing happened for a while, repeat the current status
                yield status
                continue
            if event is _END:
                return
            if isinstance(event, ChatStatusEvent):
                status = event
            yield event

    def _run_turn(self, content: str | list[ContentPart], events: queue.Queue) -> None:
        messages = None
        final: ChatStreamEvent = ChatDoneEvent()
        try:
            messages = self.agent.process(content)
            events.put(ChatStatusEvent(status="thinking"))
            for message in messages:
                if self._cancelled.is_set():
                    break
                interactions = [p for p in message.content if isinstance(p, UserInteractionContent)]
                interaction_ids = [p.interaction_id for p in interactions]
                with self._interactions_lock:
                    self._interactions.update((p.interaction_id, p) for p in interactions)
                for interaction_id in interaction_ids:
                    # answerable from now on, even before the agent starts waiting
                    self.hitl.expect(interaction_id)

                events.put(ChatMessageEvent(message=self.envelope(message)))

                if interaction_ids:
                    events.put(ChatStatusEvent(status="awaiting_input"))
                elif any(isinstance(p, ToolCallResultContent) for p in message.content):
                    events.put(ChatStatusEvent(status="thinking"))
        except Exception as e:
            logger.exception(f"Agent run failed for context {self.agent.context_id}", exc_info=e)
            final = ChatErrorEvent(error=str(e))
        finally:
            try:
                close = getattr(messages, "close", None)
                if close is not None:
                    close()
            except Exception as e:
                logger.exception(f"Closing the agent run failed for context {self.agent.context_id}", exc_info=e)
            try:
                # a cancelled or failed turn may leave tasks behind; they must not run with the next message
                self.agent.clear_tasks()
            except Exception as e:
                logger.exception(f"Clearing tasks failed for context {self.agent.context_id}", exc_info=e)
            finally:
                # always free the conversation and end the stream, whatever the cleanup did
                self._turn.release()
                events.put(final)
                events.put(_END)

    def pending_interactions(self) -> list[UserInteractionContent]:
        """The approval requests of the current turn that still wait for an answer."""
        with self._interactions_lock:
            interactions = list(self._interactions.values())
        return [p for p in interactions if self.hitl.is_pending(p.interaction_id)]

    def respond(self, interaction_id: str, choice: str) -> bool:
        """Answer a pending approval request. Returns False if it is not pending."""
        return self.hitl.respond(interaction_id, choice)

    def close(self, timeout: float) -> bool:
        """Cancel the running turn, wait up to `timeout` seconds for it to end, and refuse all further turns.
        Returns False if the turn is still running (the runner is not closed then)."""
        with self._state:
            if self._closed:
                return True
        self.cancel()
        if not self._turn.acquire(timeout=timeout):
            return False
        # the turn lock is kept: start() fails from now on
        with self._state:
            self._closed = True
        return True

    def cancel(self) -> bool:
        """Cancel the running turn. Returns False (and does nothing) if no turn is running."""
        with self._state:
            if not self.busy:
                return False
            self._cancelled.set()
            self.hitl.cancel()
            with self._interactions_lock:
                self._interactions.clear()
            return True
