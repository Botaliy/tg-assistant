"""Beer roulette: drink beer today or not? A coin decides, and the answer
comes as a GIF.

It works only in the chats I turned it on in (".beer" there, ".beer @чат"
in the panel). Anyone there (or I) writes "пивная рулетка" (or "пить или не
пить", "/beer") as a message of its own, and the userbot replies with a GIF
found through Telegram's @gif inline bot — beer for "yes", a "nope" for
"no" — with the verdict as its caption. If no GIF comes, the verdict goes
out as plain text. One throw in a hundred the coin lands on its edge.
"""

import logging
import random
import re
import secrets
from collections.abc import Awaitable, Callable

from telethon import TelegramClient, types
from telethon.errors import RPCError

from bot.store import Store

log = logging.getLogger("tg-assistant.beer")

GIF_BOT = "gif"
START = {"пивная рулетка", "пить или не пить", "пьём или нет", "пьем или нет", "/beer"}
# One throw in this many the coin lands on its edge.
EDGE_ONE_IN = 100
YES, NO, EDGE = "yes", "no", "edge"
# What the GIF is searched by, and the caption under it; picked at random.
QUERIES = {
    YES: ("beer cheers", "beer", "prost", "cheers"),
    NO: ("nope", "no no no", "sad", "not today"),
    EDGE: ("confused", "what", "mind blown"),
}
CAPTIONS = {
    YES: (
        "🍺 Монетка сказала: сегодня пьём!",
        "🍻 Пьём! Судьба решила за вас",
        "🍺 Да. Сегодня — да",
        "🍻 Орёл! Наливай",
    ),
    NO: (
        "🚫 Монетка сказала: сегодня не пьём",
        "🧃 Не сегодня. Сок, чай, сон",
        "🙅 Решка. Пиво подождёт",
        "🚱 Сегодня трезвость. Монетка неумолима",
    ),
    EDGE: ("🤯 Монетка встала на ребро! Решайте сами",),
}
# Only the first results: further down @gif drifts off the topic.
GIF_CHOICES = 10


def normalize(text: str) -> str:
    """"Пивная рулетка!!! 🍺" -> "пивная рулетка"; a "/beer@bot" keeps its slash."""
    text = re.sub(r"@\w+$", "", text.strip().casefold())
    return " ".join(re.sub(r"[^\w/ ]", " ", text).split())


def throw() -> str:
    if secrets.randbelow(EDGE_ONE_IN) == 0:
        return EDGE
    return secrets.choice((YES, NO))


class BeerRoulette:
    def __init__(self, client: TelegramClient, store: Store):
        self.client = client
        self.store = store
        self._sending: set[int] = set()
        self._sent: set[tuple[int, int]] = set()

    def is_own(self, event) -> bool:
        """Whether an outgoing message is the roulette's answer, not mine."""
        return event.chat_id in self._sending or (event.chat_id, event.id) in self._sent

    async def _sending_to(self, chat_id: int, send: Callable[[], Awaitable]):
        self._sending.add(chat_id)
        try:
            sent = await send()
            self._sent.add((chat_id, sent.id))
            return sent
        finally:
            self._sending.discard(chat_id)

    async def find_gif(self, outcome: str):
        """A GIF document for the outcome, or None."""
        try:
            results = await self.client.inline_query(GIF_BOT, random.choice(QUERIES[outcome]))
        except (RPCError, ValueError) as e:
            log.warning("No GIF from @%s: %s", GIF_BOT, e)
            return None
        # Media results only: a WebDocument (a link) can't be sent as a file.
        documents = [
            r.document for r in list(results)[:GIF_CHOICES] if isinstance(getattr(r, "document", None), types.Document)
        ]
        return random.choice(documents) if documents else None

    async def on_message(self, message) -> bool:
        """True when the message was the roulette's start."""
        chat_id = message.chat_id
        if chat_id not in self.store.beer:
            return False
        if normalize(getattr(message, "raw_text", None) or "") not in START:
            return False
        outcome = throw()
        caption = random.choice(CAPTIONS[outcome])
        gif = await self.find_gif(outcome)
        log.info("Beer roulette in %s: %s", chat_id, outcome)
        if gif is not None:
            try:
                await self._sending_to(chat_id, lambda: self.client.send_file(
                    chat_id, gif, caption=caption, reply_to=message.id,
                ))
                return True
            except (RPCError, ValueError) as e:
                log.warning("Can't send the beer GIF in %s: %s", chat_id, e)
        await self._sending_to(chat_id, lambda: self.client.send_message(chat_id, caption, reply_to=message.id))
        return True
