"""The golden quotes ("золотой фонд"): the chat's best jokes, kept for good.

In the chats with ".fun" on, anyone answers a message with "в фонд" (or
"золото", "в цитатник", 🏆; without a reply it's the message right above)
and the joke goes up for a vote: the same 1–5
card as a meme, "Оцени шутку: в золотой фонд?". When the rating closes an
hour later, a joke with at least GOLD_MIN_VOTERS votes and an average of
GOLD_MIN_SCORE or more goes into the fund. ".gold" (mine, as a reply) puts
one there right away.

The fund is kept with what the joke answered, since a punchline without its
setup is lost on everyone. Anyone in the chat reads it:
- "цитата": a random one (not one of the last few shown);
- "цитата @вася" or "цитата вася": one of Vasya's; "цитата 12": number 12;
- "золотой фонд" (or "цитаты"): how big it is, the best ones and who has the most.
The weekly meme top gets the quote of the week, ".stats" the fund's numbers.
"""

import datetime
import html
import logging
import random
import re
from collections import deque

from telethon import TelegramClient
from telethon.errors import RPCError

from bot.fun import Speaker, name_of, normalize, short
from bot.journal import Journal
from bot.memes import MemeRatings, link, plural
from bot.store import Store

log = logging.getLogger("tg-assistant.quotes")

NOMINATE = {"в фонд", "в золотой фонд", "золото", "в золото", "в цитатник", "в цитаты", "gold"}
NOMINATE_EMOJI = {"🏆", "🥇"}
# One word after it at most: "цитата великого человека: ..." is just a message.
SHOW = re.compile(r"^\s*(?:цитата|цитатка|цитату)(?:\s+(@\w+|[№#]?\d+|[^\W\d_]+))?\s*[!.?]*$", re.IGNORECASE)
FUND = {"золотой фонд", "цитаты", "цитатник", "фонд"}
GOLD_MIN_VOTERS = 3
GOLD_MIN_SCORE = 4.0
MAX_QUOTE = 1000
MAX_CONTEXT = 300
# A random quote isn't one of the last this many shown (while the fund is bigger).
RECENT = 20
BEST = 5

MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)


def is_nomination(text: str) -> bool:
    return (text or "").strip() in NOMINATE_EMOJI or normalize(text) in NOMINATE


def date_of(ts: float, tz: datetime.tzinfo) -> str:
    day = datetime.datetime.fromtimestamp(ts, tz)
    return f"{day.day} {MONTHS[day.month - 1]} {day.year}"


def quotes_word(n: int) -> str:
    return f"{n} {plural(n, 'цитата', 'цитаты', 'цитат')}"


def format_quote(quote: dict, tz: datetime.tzinfo) -> str:
    """One quote from the fund, as HTML."""
    lines = [f"🏆 <b>Золотой фонд</b> · №{quote['number']}"]
    if quote["context"]:
        who = f"{html.escape(quote['context_author'])}: " if quote["context_author"] else ""
        lines.append(f"<i>{who}{html.escape(quote['context'])}</i>")
    lines.append(f"<blockquote>{html.escape(quote['text'])}</blockquote>")
    signature = f"— <b>{html.escape(quote['author'])}</b>, {date_of(quote['said_at'], tz)}"
    if quote["score"] is not None and quote["voters"]:
        signature += f" · ⭐ {quote['score']:.1f} · 👥 {quote['voters']}"
    url = link(quote["chat_id"], quote["msg_id"])
    if url:
        signature += f' · <a href="{url}">в чате</a>'
    lines.append(signature)
    return "\n".join(lines)


def format_fund(fund: list[dict], authors: list[tuple[str, int]], app_link: str = "") -> str:
    """"золотой фонд": its size, the best quotes, who has the most, and a link
    to the whole fund in the Mini App. HTML."""
    if not fund:
        return (
            "🏆 Золотой фонд пока пуст. Ответь на смешное сообщение «в фонд» — "
            "чат проголосует, и лучшие шутки останутся тут навсегда"
        )
    lines = [f"🏆 <b>Золотой фонд</b>: {quotes_word(len(fund))}"]
    rated = sorted(
        (q for q in fund if q["score"] is not None), key=lambda q: (-q["score"], -q["voters"], q["number"]),
    )[:BEST]
    if rated:
        lines += ["", "⭐ <b>Лучшие</b>"]
        for q in rated:
            lines.append(
                f"№{q['number']} «{html.escape(short(q['text'], 80))}» — {html.escape(q['author'])}, ⭐ {q['score']:.1f}"
            )
    if authors:
        lines += ["", "🎙 <b>Главные острословы</b>"]
        lines += [f"{place}. {html.escape(name)} — {count}" for place, (name, count) in enumerate(authors, 1)]
    lines += ["", "«цитата» — случайная, «цитата @ник» — его, «цитата 12» — по номеру"]
    if app_link:
        lines.append(f'📜 <a href="{html.escape(app_link)}">Весь фонд с поиском</a>')
    return "\n".join(lines)


def quote_of_the_week(journal: Journal, chat_id: int, since: float) -> str | None:
    """For the weekly top: the best quote that went into the fund this week."""
    week = journal.gold_quotes(chat_id, since)
    if not week:
        return None
    best = max(week, key=lambda q: (q["score"] or 0, q["voters"], -q["number"]))
    return f"💬 Цитата недели (№{best['number']}): «{short(best['text'], 200)}» — {best['author']}"


class Quotes(Speaker):
    def __init__(
        self, client: TelegramClient, store: Store, journal: Journal, memes: MemeRatings,
        tz: datetime.tzinfo = datetime.UTC,
    ):
        super().__init__(client)
        self.store = store
        self.journal = journal
        self.memes = memes
        self.tz = tz
        self._recent: dict[int, deque[int]] = {}  # chat id -> numbers shown lately
        self.panel_bot = ""  # its username, when the Mini App is on: the fund's link goes through it
        memes.on_quote_closed = self.judge

    # Into the fund.

    def judge(self, token: int) -> None:
        """A quote's rating closed: into the fund if the chat liked it."""
        if self.journal.is_gold(token):
            return  # ".gold" put it there already, or it's judged
        avg, voters, _ = self.journal.meme_tally(token)
        gold = avg is not None and voters >= GOLD_MIN_VOTERS and avg >= GOLD_MIN_SCORE
        self.journal.make_gold(token, avg, voters, gold)
        log.info("Quote %s: %s from %s votes -> %s", token, avg, voters, "gold" if gold else "no")

    async def _quote_from(
        self, chat_id: int, target, nominator: str, token: int, gold: bool,
    ) -> tuple[int | None, str] | None:
        """Writes the message down as a quote: its author's id and name; None
        if it's there already."""
        try:
            author = await target.get_sender()
        except (RPCError, ValueError):
            author = None
        context_author = context = ""
        if target.is_reply:
            try:
                setup = await target.get_reply_message()
            except (RPCError, ValueError):
                setup = None
            if setup is not None and (setup.raw_text or "").strip():
                try:
                    context_author = name_of(await setup.get_sender())
                except (RPCError, ValueError):
                    context_author = ""
                context = short(setup.raw_text, MAX_CONTEXT)
        said_at = target.date.timestamp() if getattr(target, "date", None) else None
        added = self.journal.add_quote(
            token, chat_id, target.id, target.sender_id, name_of(author), getattr(author, "username", None) or "",
            (target.raw_text or "").strip()[:MAX_QUOTE], context_author, context, said_at, nominator, gold,
        )
        return (target.sender_id, name_of(author)) if added else None

    async def _previous(self, message):
        """The message right above this one that's a person's, not a game's
        answer or a rating card."""
        async for m in self.client.iter_messages(message.chat_id, limit=5, max_id=message.id):
            if getattr(m, "via_bot_id", None) or self.is_own(m) or getattr(m, "action", None):
                continue
            return m
        return None

    async def nominate(self, message) -> None:
        """As a reply: that message; otherwise the one right above."""
        chat_id = message.chat_id
        try:
            target = await (message.get_reply_message() if message.is_reply else self._previous(message))
        except (RPCError, ValueError):
            target = None
        log.info("Nomination in %s by %s: %s", chat_id, message.sender_id, getattr(target, "id", None))
        if target is None or not (target.raw_text or "").strip():
            await self.say(chat_id, "🏆 В золотой фонд берём только текст", reply_to=message.id)
            return
        existing = self.journal.quote_by_message(chat_id, target.id)
        if existing is not None:
            token, gold = existing
            closed = self.memes.is_closed(token)
            text = (
                "🏆 Это уже в золотом фонде" if gold
                else "🗳 Эту шутку уже судили" if closed
                else "🗳 Эта шутка уже на голосовании, жми кнопки выше"
            )
            await self.say(chat_id, text, reply_to=message.id)
            return
        try:
            nominator = name_of(await message.get_sender())
        except (RPCError, ValueError):
            nominator = ""
        token = random.getrandbits(62)
        author = await self._quote_from(chat_id, target, nominator, token, gold=False)
        if author is None:
            return
        self.journal.add_meme(token, chat_id, target.id, *author, kind="quote")
        if not await self.memes.rate(chat_id, target.id, token):
            self.journal.drop_quote(token)  # so it can be nominated again
            await self.say(chat_id, "🏆 Не получилось запустить голосование, попробуйте позже", reply_to=message.id)

    async def add_gold(self, chat_id: int, reply_to_id: int | None) -> str:
        """".gold" as a reply: straight into the fund; the answer for the panel."""
        if reply_to_id is None:
            raise ValueError("Напиши .gold ответом на сообщение")
        messages = await self.client.get_messages(chat_id, ids=[reply_to_id])
        target = messages[0] if messages else None
        if target is None or not (target.raw_text or "").strip():
            raise ValueError("В золотой фонд берём только текст")
        existing = self.journal.quote_by_message(chat_id, target.id)
        if existing is not None:
            token, gold = existing
            if gold:
                return "Это уже в золотом фонде"
            self.journal.make_gold(token, *self.journal.meme_tally(token)[:2])
        elif await self._quote_from(chat_id, target, "", random.getrandbits(62), gold=True) is None:
            return "Не получилось сохранить цитату"
        number = len(self.journal.gold_quotes(chat_id))
        await self.say(chat_id, f"🏆 Цитата ушла в золотой фонд под №{number}", reply_to=target.id)
        return f"Цитата №{number} в золотом фонде"

    # Out of the fund.

    def pick(self, chat_id: int, arg: str) -> dict | str:
        """The quote "цитата <arg>" asks for, or why there's none."""
        fund = self.journal.gold_quotes(chat_id)
        if not fund:
            return "🏆 Золотой фонд пока пуст. Ответь на смешное сообщение «в фонд», и чат проголосует"
        arg = arg.strip()
        if arg.lstrip("№#").isdigit():
            number = int(arg.lstrip("№#"))
            if not 1 <= number <= len(fund):
                return f"🏆 В фонде {quotes_word(len(fund))}, №{number} нет"
            return fund[number - 1]
        pool = fund
        if arg:
            wanted = arg.removeprefix("@").casefold()
            pool = [
                q for q in fund
                if wanted == q["author_username"].casefold() or wanted in q["author"].casefold()
            ]
            if not pool:
                return f"🏆 {arg}: пока ни одной цитаты в золотом фонде"
        recent = self._recent.setdefault(chat_id, deque(maxlen=RECENT))
        fresh = [q for q in pool if q["number"] not in recent] or pool
        quote = random.choice(fresh)
        recent.append(quote["number"])
        return quote

    def app_link(self, chat_id: int) -> str:
        """A link that opens the chat's fund right over the chat: the panel
        bot's Main Mini App (set to WEBAPP_URL/fund in @BotFather), told
        which chat in its start parameter."""
        from bot.panel import fund_payload  # the panel imports half the bot

        return f"https://t.me/{self.panel_bot}?startapp={fund_payload(chat_id)}" if self.panel_bot else ""

    async def on_message(self, message) -> bool:
        """True when the message was for the golden quotes."""
        chat_id = message.chat_id
        if chat_id not in self.store.fun:
            return False
        text = getattr(message, "raw_text", None) or ""
        if is_nomination(text):
            await self.nominate(message)
            return True
        if normalize(text) in FUND:
            fund = self.journal.gold_quotes(chat_id)
            await self.say(
                chat_id, format_fund(fund, self.journal.quote_authors(chat_id), self.app_link(chat_id)),
                reply_to=message.id, html=True,
            )
            return True
        m = SHOW.match(text)
        if m is None:
            return False
        quote = self.pick(chat_id, m.group(1) or "")
        if isinstance(quote, str):
            await self.say(chat_id, quote, reply_to=message.id)
        else:
            await self.say(chat_id, format_quote(quote, self.tz), reply_to=message.id, html=True)
        return True

