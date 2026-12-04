"""Beer roulette: heads or tails, whoever guesses wrong buys the beer.

It works only in the chats I turned it on in (".beer" there, ".beer @чат"
in the panel). Anyone there (or I) writes "пивная рулетка" (or "орёл или
решка", "/beer") as a message of its own, and a card with buttons comes
under it: 🦅 Орёл, 🪙 Решка and 🎲 Бросить. Everyone picks a side (a click
on the other side switches, on the same one takes the bet back); once both
sides have someone, any player throws the coin. Those who guessed wrong buy,
and the journal keeps count: "пивной счёт" in the chat shows who owes most.

Like meme ratings, the card goes out from my account through the panel
bot's inline mode, and its buttons are the panel bot's to take, from anyone.
A game lives in memory: after a restart or an hour its buttons only say so.
"""

import asyncio
import logging
import random
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from telethon import Button, TelegramClient, events, utils
from telethon.errors import MessageNotModifiedError, RPCError

from bot.journal import Journal
from bot.store import Store

log = logging.getLogger("tg-assistant.beer")

QUERY = "beer "  # the inline query: "beer <token>"
DATA = "br:"  # button data: "br:<token>:h|t|x"
HEADS, TAILS, THROW = "h", "t", "x"
SIDES = {HEADS: "🦅 Орёл", TAILS: "🪙 Решка"}
OPEN_SECONDS = 3600
SPIN_SECONDS = 1.5
# One throw in this many the coin lands on its edge, and everybody buys.
EDGE_ONE_IN = 100
TITLE = "🍺 Пивная рулетка"
START = {"пивная рулетка", "орёл или решка", "орел или решка", "/beer"}
TALLY = {"пивной счёт", "пивной счет", "/beerstats"}
TALLY_LIMIT = 10


def normalize(text: str) -> str:
    """"Пивная рулетка!!! 🍺" -> "пивная рулетка"; a "/beer@bot" keeps its slash."""
    text = re.sub(r"@\w+$", "", text.strip().casefold())
    return " ".join(re.sub(r"[^\w/ ]", " ", text).split())


@dataclass
class Game:
    chat_id: int
    ts: float
    picks: dict[int, tuple[str, str]] = field(default_factory=dict)  # user id -> (side, name)
    thrown: bool = False

    def names(self, side: str) -> list[str]:
        return [name for s, name in self.picks.values() if s == side]


def card(game: Game) -> str:
    lines = [TITLE, "Кто не угадал — проставляется.", ""]
    for side, label in SIDES.items():
        names = game.names(side)
        lines.append(f"{label}: {', '.join(names) if names else '—'}")
    if not game.picks:
        lines += ["", "Жми на сторону 👇"]
    return "\n".join(lines)


def buttons(token: int) -> list:
    return [
        [Button.inline(SIDES[HEADS], f"{DATA}{token}:{HEADS}".encode()),
         Button.inline(SIDES[TAILS], f"{DATA}{token}:{TAILS}".encode())],
        [Button.inline("🎲 Бросить монетку", f"{DATA}{token}:{THROW}".encode())],
    ]


def result(game: Game, side: str | None, owed: dict[str, int]) -> str:
    """side None: the coin landed on its edge."""
    def with_total(name: str) -> str:
        total = owed.get(name, 0)
        return f"{name} (всего {total} 🍺)" if total > 1 else name

    if side is None:
        losers = [name for _, name in game.picks.values()]
        return "\n".join([
            TITLE, "🤯 Монетка встала на ребро!", "",
            f"🍺 Проставляются все: {', '.join(map(with_total, losers))}",
        ])
    won, lost = game.names(side), game.names(HEADS if side == TAILS else TAILS)
    landed = "🦅 Выпал орёл!" if side == HEADS else "🪙 Выпала решка!"
    return "\n".join([
        TITLE, landed, "",
        f"🎉 Угадали: {', '.join(won)}",
        f"🍺 Проставляются: {', '.join(map(with_total, lost))}",
    ])


def format_tally(rows: list[tuple[str, int]]) -> str:
    if not rows:
        return "🍺 Пивной счёт пуст: никто ещё не проигрывал. Начать: «пивная рулетка»"
    medals = ["🥇", "🥈", "🥉"]
    lines = ["🍺 Пивной счёт — кто сколько проставлял:"]
    for i, (name, count) in enumerate(rows):
        lines.append(f"{medals[i] if i < len(medals) else '▫️'} {name} — {count}")
    return "\n".join(lines)


class BeerRoulette:
    def __init__(
        self, client: TelegramClient, store: Store, journal: Journal, bot_username: str,
        notify: Callable[[str], Awaitable[None]],
    ):
        self.client = client
        self.store = store
        self.journal = journal
        self.bot_username = bot_username
        self.notify = notify
        self.games: dict[int, Game] = {}
        self._sending: set[int] = set()
        self._sent: set[tuple[int, int]] = set()
        self._bot: TelegramClient | None = None  # the panel bot, once set up
        self.spin_seconds = SPIN_SECONDS

    def is_own(self, event) -> bool:
        """Whether an outgoing message is a card or the tally from here, not mine."""
        return event.chat_id in self._sending or (event.chat_id, event.id) in self._sent

    async def _sending_to(self, chat_id: int, send: Callable[[], Awaitable]):
        self._sending.add(chat_id)
        try:
            sent = await send()
            self._sent.add((chat_id, sent.id))
            return sent
        finally:
            self._sending.discard(chat_id)

    def open_game(self, chat_id: int, now: float | None = None) -> int | None:
        now = time.time() if now is None else now
        for token, game in list(self.games.items()):
            if now - game.ts >= OPEN_SECONDS:
                del self.games[token]
            elif game.chat_id == chat_id and not game.thrown:
                return token
        return None

    # The userbot's side: the trigger -> the card under it.

    async def on_message(self, message) -> bool:
        """True when the message was the roulette's (a start or the tally)."""
        chat_id = message.chat_id
        if chat_id not in self.store.beer:
            return False
        text = normalize(getattr(message, "raw_text", None) or "")
        if text in TALLY:
            await self._sending_to(chat_id, lambda: self.client.send_message(
                chat_id, message=format_tally(self.journal.beer_tally(chat_id, TALLY_LIMIT)),
            ))
            return True
        if text not in START:
            return False
        if self.open_game(chat_id) is not None:
            return True  # one game at a time: the open card is still there
        token = random.getrandbits(62)
        self.games[token] = Game(chat_id, time.time())
        try:
            results = await self.client.inline_query(self.bot_username, f"{QUERY}{token}", entity=chat_id)
            if not results:
                raise ValueError("the panel bot gave no inline result")
            await self._sending_to(chat_id, lambda: results[0].click(chat_id, reply_to=message.id))
        except (RPCError, ValueError) as e:
            del self.games[token]
            log.warning("Can't start beer roulette in %s: %s", chat_id, e)
            await self.notify(f"🍺 Не получилось начать пивную рулетку: {e}")
        return True

    # The panel bot's side: the inline answer and the clicks.

    async def _edit(self, msg_id, text: str, markup: list | None) -> None:
        assert self._bot is not None
        try:
            await self._bot.edit_message(msg_id, text, buttons=markup)
        except MessageNotModifiedError:
            pass
        except RPCError as e:
            log.warning("Can't update a beer roulette card: %s", e)

    async def throw(self, token: int, game: Game, msg_id) -> None:
        game.thrown = True  # before any await: a second click doesn't throw again
        await self._edit(msg_id, f"{TITLE}\n\n🪙 Монетка в воздухе…", None)
        await asyncio.sleep(self.spin_seconds)
        side = None if secrets.randbelow(EDGE_ONE_IN) == 0 else secrets.choice((HEADS, TAILS))
        losers = [
            (user_id, name) for user_id, (s, name) in game.picks.items() if side is None or s != side
        ]
        for user_id, name in losers:
            self.journal.add_beer_loss(game.chat_id, user_id, name)
        owed = dict(self.journal.beer_tally(game.chat_id, limit=None))
        self.games.pop(token, None)
        await self._edit(msg_id, result(game, side, owed), None)

    def setup_bot(self, bot: TelegramClient, owner_id: int) -> None:
        self._bot = bot

        @bot.on(events.InlineQuery(pattern=QUERY))
        async def on_inline(event) -> None:
            token = (event.text or "")[len(QUERY):]
            game = self.games.get(int(token)) if token.isdigit() else None
            # Anyone can type @bot anywhere: only my userbot's requests get a card.
            if event.sender_id != owner_id or game is None:
                await event.answer([], cache_time=0, private=True)
                return
            await event.answer([event.builder.article(
                TITLE, id=token, text=card(game), buttons=buttons(int(token)),
            )], cache_time=0, private=True)

        @bot.on(events.CallbackQuery(pattern=DATA.encode()))
        async def on_click(event) -> None:
            _, token, choice = event.data.decode().split(":")
            token = int(token)
            game = self.games.get(token)
            if game is None or game.thrown or time.time() - game.ts >= OPEN_SECONDS:
                await event.answer("Эта игра закончилась. Новая — «пивная рулетка»")
                return
            msg_id = event.query.msg_id
            if choice == THROW:
                if event.sender_id not in game.picks:
                    await event.answer("Сначала выбери сторону", alert=True)
                    return
                if not game.names(HEADS) or not game.names(TAILS):
                    await event.answer("Нужен хотя бы один игрок на каждую сторону", alert=True)
                    return
                await event.answer("🎲 Бросаю!")
                await self.throw(token, game, msg_id)
                return
            try:
                player = await event.get_sender()
            except (RPCError, ValueError):
                player = None
            name = getattr(player, "first_name", None) or (utils.get_display_name(player) if player else "") or "Кто-то"
            if game.picks.get(event.sender_id, ("",))[0] == choice:
                del game.picks[event.sender_id]
                toast = "Ставка снята"
            else:
                game.picks[event.sender_id] = (choice, name)
                toast = f"Ты за: {SIDES[choice]}"
            await self._edit(msg_id, card(game), buttons(token))
            await event.answer(toast)
