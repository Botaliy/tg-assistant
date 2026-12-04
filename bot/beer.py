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
from collections import deque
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
    YES: (
        "beer cheers", "beer", "prost", "cheers", "beer time", "drinking beer", "lets drink",
        "party time", "celebrate", "oktoberfest", "bartender", "yes", "hell yes", "lets go",
        "пиво", "пьём", "ура",
    ),
    NO: (
        "nope", "no no no", "sad", "not today", "no", "absolutely not", "denied", "crying",
        "disappointed", "go home", "sleep", "tea time", "facepalm", "head shake",
        "нет", "грустно", "облом",
    ),
    EDGE: ("confused", "what", "mind blown", "shocked", "wait what", "plot twist"),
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
# A chat doesn't see the same GIF again until this many others have been;
# a GIF already seen is passed over for another query this many times.
RECENT_GIFS = 100
QUERY_TRIES = 3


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
        self._recent: dict[int, deque[int]] = {}  # chat id -> ids of the GIFs sent there lately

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

    async def _search(self, query: str) -> list:
        try:
            results = await self.client.inline_query(GIF_BOT, query)
        except (RPCError, ValueError) as e:
            log.warning("No GIF from @%s for %r: %s", GIF_BOT, query, e)
            return []
        # Media results only: a WebDocument (a link) can't be sent as a file.
        return [
            r.document for r in list(results)[:GIF_CHOICES] if isinstance(getattr(r, "document", None), types.Document)
        ]

    async def find_gif(self, chat_id: int, outcome: str):
        """A GIF document for the outcome the chat hasn't seen lately, or
        any one if every query brings only seen ones; None if none comes."""
        recent = self._recent.setdefault(chat_id, deque(maxlen=RECENT_GIFS))
        queries = random.sample(QUERIES[outcome], min(QUERY_TRIES, len(QUERIES[outcome])))
        seen = []
        for query in queries:
            documents = await self._search(query)
            fresh = [d for d in documents if d.id not in recent]
            if fresh:
                gif = random.choice(fresh)
                break
            seen += documents
        else:
            if not seen:
                return None
            gif = random.choice(seen)
        recent.append(gif.id)
        return gif

    async def on_message(self, message) -> bool:
        """True when the message was the roulette's start."""
        chat_id = message.chat_id
        if chat_id not in self.store.beer:
            return False
        if normalize(getattr(message, "raw_text", None) or "") not in START:
            return False
        outcome = throw()
        caption = random.choice(CAPTIONS[outcome])
        gif = await self.find_gif(chat_id, outcome)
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
