"""What the chat games (bot.quotes, bot.duel, bot.bets, bot.horoscope) share: sending
from my account without my handlers taking it for me writing, and calling
Claude for a bit of text."""

import datetime
import logging
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable

from telethon import TelegramClient, types, utils
from telethon.errors import MessageNotModifiedError, RPCError

from bot.journal import Journal, Usage, claude_cost

log = logging.getLogger("tg-assistant.fun")

# Telegram's limit is 4096; a little room for safety.
MAX_MESSAGE = 4000
# What a game remembers having sent, to tell it from my own messages.
REMEMBER_SENT = 1000
# A chat can look someone up by @username this often: resolving usernames has
# a strict flood limit on my account.
LOOKUP_SECONDS = 5


def untag(text: str) -> str:
    """People's text for a prompt: no way to close the tag it sits in."""
    return (text or "").replace("<", "‹").replace(">", "›").replace('"', "'")


def normalize(text: str) -> str:
    """"В фонд!!! 🏆" -> "в фонд"."""
    return " ".join(re.sub(r"[^\w@ ]", " ", (text or "").casefold()).split())


def name_of(entity) -> str:
    """A person's first name, or whatever name they have."""
    if entity is None:
        return "Кто-то"
    return getattr(entity, "first_name", None) or utils.get_display_name(entity) or "Кто-то"


def short(text: str, limit: int) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def split_message(text: str, limit: int = MAX_MESSAGE) -> list[str]:
    """Pieces of at most limit characters, cut at blank lines, then lines."""
    pieces: list[str] = []
    current = ""
    for block in text.split("\n\n"):
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            pieces.append(current)
        while len(block) > limit:
            cut = block.rfind("\n", 0, limit)
            cut = cut if cut > 0 else limit
            pieces.append(block[:cut])
            block = block[cut:].lstrip("\n")
        current = block
    if current:
        pieces.append(current)
    return pieces


class Speaker:
    """Sends to chats from my account and remembers what it sent, so the
    outgoing handler doesn't run it as a command or hand it to the AI."""

    def __init__(self, client: TelegramClient):
        self.client = client
        self._sending: set[int] = set()
        self._sent: set[tuple[int, int]] = set()
        self._sent_order: deque[tuple[int, int]] = deque()
        self._lookups: dict[int, float] = {}  # chat id -> when it last looked someone up
        self.lookup_seconds = LOOKUP_SECONDS

    def is_own(self, event) -> bool:
        return event.chat_id in self._sending or (event.chat_id, event.id) in self._sent

    def _remember(self, chat_id: int, msg_id: int) -> None:
        self._sent.add((chat_id, msg_id))
        self._sent_order.append((chat_id, msg_id))
        while len(self._sent_order) > REMEMBER_SENT:
            self._sent.discard(self._sent_order.popleft())

    async def find_user(self, chat_id: int, username: str) -> types.User | None | str:
        """The person behind @username; None: nobody; "busy": asked too often here."""
        now = time.monotonic()
        if chat_id in self._lookups and now - self._lookups[chat_id] < self.lookup_seconds:
            return "busy"
        self._lookups[chat_id] = now
        try:
            # The session's cache first: a known username costs no request.
            entity = await self.client.get_entity(await self.client.get_input_entity(username))
        except (RPCError, ValueError, TypeError) as e:
            log.info("No %s for %s: %s", username, chat_id, e)
            return None
        return entity if isinstance(entity, types.User) else None

    async def _sending_to(self, chat_id: int, send: Callable[[], Awaitable]):
        self._sending.add(chat_id)
        try:
            sent = await send()
            for message in sent if isinstance(sent, list) else [sent]:
                self._remember(chat_id, message.id)
            return sent
        finally:
            self._sending.discard(chat_id)

    async def say(self, chat_id: int, text: str, reply_to: int | None = None, html: bool = False):
        """A message (cut into pieces if it's long); the last one sent, or
        None if Telegram refused."""
        sent = None
        try:
            for piece in split_message(text):
                sent = await self._sending_to(chat_id, lambda piece=piece, reply_to=reply_to: self.client.send_message(
                    chat_id, piece, reply_to=reply_to, parse_mode="html" if html else None, link_preview=False,
                ))
                reply_to = None
        except (RPCError, ValueError) as e:
            log.warning("Can't send to %s: %s", chat_id, e)
        return sent

    async def edit(self, chat_id: int, message, text: str, html: bool = False) -> bool:
        """False: Telegram refused (the message is gone, too old, a flood wait)."""
        try:
            await self.client.edit_message(chat_id, message, text, parse_mode="html" if html else None)
        except MessageNotModifiedError:
            return True
        except (RPCError, ValueError) as e:
            log.warning("Can't edit %s in %s: %s", getattr(message, "id", message), chat_id, e)
            return False
        return True


class Writer:
    """Claude writing a bit of text for a game, with a daily cap per chat."""

    def __init__(
        self, api, model: str, journal: Journal, kind: str, daily_per_chat: int,
        effort: str = "low", tz: datetime.tzinfo = datetime.UTC,
    ):
        self.api = api  # anthropic.AsyncAnthropic, or None: no Claude
        self.model = model
        self.journal = journal
        self.kind = kind
        self.daily_per_chat = daily_per_chat
        self.effort = effort
        self.tz = tz
        self._day = ""
        self._asks: dict[int, int] = {}

    def has_room(self, chat_id: int) -> bool:
        """Whether one more request fits in today's cap (without counting it)."""
        if self.api is None:
            return False
        day = datetime.datetime.now(self.tz).date().isoformat()
        if self._day != day:
            self._day, self._asks = day, {}
        return self._asks.get(chat_id, 0) < self.daily_per_chat

    def allowed(self, chat_id: int) -> bool:
        """Whether one more request fits in today's cap; counts it if so."""
        if not self.has_room(chat_id):
            return False
        self._asks[chat_id] = self._asks.get(chat_id, 0) + 1
        return True

    async def write(self, chat_id: int, system: str, content: str, max_tokens: int = 1500) -> str | None:
        """Claude's text, or None: no key, over the cap, an error, a refusal."""
        if not self.allowed(chat_id):
            return None
        import anthropic  # only with a key: the SDK is big

        try:
            response = await self.api.messages.create(
                model=self.model,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": content}],
                output_config={"effort": self.effort},
            )
        except anthropic.APIError as e:
            log.warning("%s: Claude failed in %s: %s", self.kind, chat_id, e)
            return None
        tokens = response.usage
        usage = Usage(input=tokens.input_tokens, output=tokens.output_tokens)
        self.journal.add_usage(self.model, self.kind, usage, claude_cost(self.model, usage) or 0.0, chat_id)
        if response.stop_reason not in ("end_turn", "max_tokens"):
            log.warning("%s: Claude in %s stopped: %s", self.kind, chat_id, response.stop_reason)
            return None
        text = "".join(b.text for b in response.content if b.type == "text").strip()
        return text or None
