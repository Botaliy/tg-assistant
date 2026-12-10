"""Meme ratings (".memes"): in the chats I picked, every meme — a photo, a
video or a GIF, mine or anyone's — gets a reply with buttons 1–5, plus a
joke button if one is set. The average is in the message and changes with
every click, on one line with a bar. ".joke" in the panel changes the joke
button's text (it changes after each weekly top). ".top" shows the week's best memes and authors, and every
Sunday afternoon each chat gets it by itself. ".stats" is the same chat's
all-time numbers: the top memes, who pressed the joke how often (for each
text the button had: it changes from week to week), authors, raters.

A userbot can't send buttons, so it sends the message through the panel
bot's inline mode ("via @bot"): the panel bot doesn't have to be in the
chat, the clicks still reach it. Its inline answers are for me only; its
meme buttons are the one thing it takes from anyone.

The rating is a rich message (Telegram's HTML blocks): the average in
bold and how people voted in a collapsible table. If Telegram won't take a
rich message from me, the same goes out as plain text; the journal keeps
which one each meme got, so clicks edit it the right way. The buttons are
colored: 1–2 red, 4–5 green, the joke blue, on a row of its own.

The card has a few jokes of its own: a verdict that follows the average
(with special ones when everybody agrees, or nobody does), "🔁 Баян!" for a
photo or a file the chat has seen before, and 😏 next to the author who
rated their own meme. The weekly top hands out nominations too.

An hour on, the rating closes: the buttons go, the card stays. The panel
bot needs the message's id for that: it gets it from the first click, or
right away with inline feedback on (@BotFather → /setinlinefeedback).

A message with the joke button's words in it (in any case) is rated too.

An album is one meme. Votes live in the journal, one score per person (a
new click changes it), so restarts lose nothing.
"""

import asyncio
import datetime
import html
import logging
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from telethon import Button, TelegramClient, events, functions, types, utils
from telethon.errors import MessageNotModifiedError, RPCError
from telethon.extensions import BinaryReader

from bot.journal import Journal
from bot.store import Store

log = logging.getLogger("tg-assistant.memes")

QUESTION = "Оцени мем"
QUOTE_QUESTION = "Оцени шутку: в золотой фонд?"
NOBODY = "😶 Никто не оценил"
# After this long the rating closes: the buttons go, the card stays.
CLOSE_AFTER_SECONDS = 3600
SCORES = range(1, 6)
TOP_SCORE = SCORES[-1]
CHECK_EVERY_SECONDS = 60
TOP_DAYS = 7
# ".stats": a meme makes the all-time top from this many voters, so one 5
# doesn't beat everything; each list stops at STATS_LIMIT people or memes.
STATS_MIN_VOTERS = 3
STATS_LIMIT = 10
SUNDAY = 6
QUERY = "meme "  # the inline query: "meme <token>", or "meme <token> plain"
PLAIN = " plain"
DATA = "mr:"  # button data: "mr:<token>:<score or j>"
NO_INLINE = (
    "🗳 Не получается прислать оценку мема: включи inline-режим у пульта — "
    "@BotFather → /setinline → выбери бота → любой текст-подсказка"
)


def is_meme(message) -> bool:
    """A photo, a video or a GIF; not a sticker, a round video or a voice."""
    if message.sticker or message.video_note or message.voice:
        return False
    return bool(message.photo or message.gif or message.video)


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def votes(n: int) -> str:
    return f"{n} {plural(n, 'голос', 'голоса', 'голосов')}"


# When everybody (at least this many) agrees, or nobody does, the verdict says so.
CONSENSUS_VOTERS = 3
# The verdict the card shows: below this average -> these words.
VERDICTS = ((1.8, "💀 Кринж"), (2.6, "😐 Так себе"), (3.4, "🙂 Норм"), (4.2, "😂 Годнота"), (6, "🔥 Шедевр"))
# What the joke button says back, at random.
JOKE_TOASTS = ("😏 Засчитано", "📝 Записал в протокол", "🫡 Принято", "🤝 Ты не один такой", "🗿 Факт")
JOKE_UNDO_TOASTS = ("🙊 Беру слова назад", "🤐 Ладно, замяли")


@dataclass
class MemeView:
    """What a rating card shows."""

    scores: dict[int, list[str]] = field(default_factory=dict)  # score -> names, in voting order
    jokes: int = 0
    repeat: str = ""  # the "🔁 Баян!" line (a quote: the golden fund's), or nothing
    question: str = QUESTION

    @property
    def voters(self) -> int:
        return sum(len(names) for names in self.scores.values())

    @property
    def average(self) -> float | None:
        voters = self.voters
        return sum(score * len(names) for score, names in self.scores.items()) / voters if voters else None


def verdict(avg: float, scores: dict[int, list[str]] | None = None) -> str:
    if scores and sum(len(names) for names in scores.values()) >= CONSENSUS_VOTERS:
        if set(scores) == {TOP_SCORE}:
            return "🤯 Единогласный шедевр"
        if set(scores) == {1}:
            return "⚰️ Похороны мема"
        if min(scores) == 1 and max(scores) == TOP_SCORE:
            return "⚔️ Мем раскола"
    return next(words for limit, words in VERDICTS if avg < limit)


def bar(avg: float) -> str:
    filled = round(avg)
    return "▰" * filled + "▱" * (TOP_SCORE - filled)


def ago(seconds: float) -> str:
    days = int(seconds // 86400)
    if days == 0:
        return "сегодня"
    if days == 1:
        return "вчера"
    return f"{days} {plural(days, 'день', 'дня', 'дней')} назад"


def repeat_line(seconds_ago: float, avg: float | None) -> str:
    return f"🔁 Баян · {ago(seconds_ago)}" + (f" · ⭐ {avg:.1f}" if avg is not None else "")


def summary(view: MemeView, closed: bool = False, with_bar: bool = True) -> str:
    """The card's one line: the verdict, the average, the bar, how many voted."""
    avg = view.average
    if avg is None:
        return NOBODY if closed else f"{view.question} 👇"
    return f"{verdict(avg, view.scores)} ⭐ {avg:.1f}" + (f" {bar(avg)}" if with_bar else " ·") + f" 👥 {view.voters}"


def header(view: MemeView, closed: bool = False) -> str:
    """The plain-text version of the card."""
    line = summary(view, closed, with_bar=False)
    return f"{line}\n{view.repeat}" if view.repeat else line


def joke_label(joke: str, jokes: int) -> str:
    """The joke button gets louder the more people press it."""
    if not jokes:
        return joke
    return f"{joke} · {jokes}" + (" 🚨" if jokes >= 5 else " 🔥" if jokes >= 3 else "")


def card(view: MemeView, closed: bool = False) -> str:
    """The rich message: one line with the verdict, the average, a bar and
    how many voted, then who gave what in a collapsible table."""
    repeat = f"<p>{view.repeat}</p>" if view.repeat else ""
    avg = view.average
    if avg is None:
        return f"<p>{NOBODY if closed else f'<b>{view.question}</b> 👇'}</p>{repeat}"
    rows = "".join(
        f'<tr><td align="right"><b>{score}</b></td><td>{html.escape(", ".join(view.scores[score]))}</td></tr>'
        for score in sorted(view.scores, reverse=True)
    )
    return (
        f"<p><b>{verdict(avg, view.scores)}</b> ⭐ <b>{avg:.1f}</b> {bar(avg)} 👥 {view.voters}</p>{repeat}"
        f"<details><summary>Кто сколько</summary><table compact>{rows}</table></details>"
    )


def button(text: str, data: str, **style) -> types.KeyboardInlineButton:
    b = Button.inline(text, data.encode())
    if style:
        b.style = types.KeyboardButtonStyle(**style)
    return b


def score_style(score: int) -> dict:
    if score <= 2:
        return {"bg_danger": True}
    if score >= 4:
        return {"bg_success": True}
    return {}


def buttons(token: int, joke: str = "", jokes: int = 0) -> list:
    """1–5 in a row, the joke on a row of its own under them."""
    rows = [[button(str(n), f"{DATA}{token}:{n}", **score_style(n)) for n in SCORES]]
    if joke:
        rows.append([button(joke_label(joke, jokes), f"{DATA}{token}:j", bg_primary=True)])
    return rows


def link(chat_id: int, msg_id: int) -> str:
    """A link to a message, which only supergroups and channels have."""
    peer = str(chat_id)
    return f"https://t.me/c/{peer[4:]}/{msg_id}" if peer.startswith("-100") else ""


def games_week(journal: Journal, chat_id: int, since: float) -> list[str]:
    """The games' part of the weekly top: the quote of the week, the duelist
    and the coward of the week, the prophet of the week."""
    from bot.bets import week_awards as bet_awards  # they import this module
    from bot.duel import week_awards
    from bot.quotes import quote_of_the_week

    quote = quote_of_the_week(journal, chat_id, since)
    return ([quote] if quote else []) + week_awards(journal, chat_id, since) + bet_awards(journal, chat_id, since)


def format_top(journal: Journal, chat_id: int, now: float, joke: str = "") -> str:
    since = now - TOP_DAYS * 86400
    memes = journal.best_memes(chat_id, since)
    games = games_week(journal, chat_id, since)
    if not memes:
        if games:
            return "\n".join(["🏆 Итоги недели", *games])
        return "За неделю ещё ни один мем не получил оценок"
    lines = ["🏆 Лучшие мемы недели"]
    for place, (meme_id, author, score, voters) in enumerate(memes, 1):
        url = link(chat_id, meme_id)
        lines.append(f"{place}. {score:.1f}/{TOP_SCORE} — {author} ({votes(voters)})" + (f" {url}" if url else ""))
    lines.append("")
    lines.append("👑 Лучшие авторы")
    for place, (author, score, count) in enumerate(journal.best_meme_authors(chat_id, since), 1):
        lines.append(f"{place}. {author} — {score:.1f} в среднем, {count} {plural(count, 'мем', 'мема', 'мемов')}")
    jokes = joke_week(journal, chat_id, since, joke)
    if jokes:
        lines += ["", *jokes]
    awards = nominations(journal, chat_id, since, joke) + games
    if awards:
        lines += ["", "🎖 Номинации", *awards]
    return "\n".join(lines)


def joke_week(journal: Journal, chat_id: int, since: float, joke: str = "") -> list[str]:
    """The week's joke button for the top: who pressed it how often (for each
    text it had, the joke changes after the top), and how that compares with
    the week before."""
    week: dict[str, list[tuple[str, int]]] = {}
    for text, name, count in journal.joke_pressers(chat_id, since):
        week.setdefault(text or joke, []).append((name, count))
    if not week:
        return []
    lines = []
    for text, pressers in week.items():
        total = sum(count for _, count in pressers)
        if lines:
            lines.append("")
        lines.append(f"🫵 «{text}» за неделю — {total}" if text else f"🫵 Шуточная кнопка за неделю — {total}")
        lines += [f"{place}. {name} ×{count}" for place, (name, count) in enumerate(pressers[:STATS_LIMIT], 1)]

    now, before = {}, {}
    for _, name, count in journal.joke_pressers(chat_id, since):
        now[name] = now.get(name, 0) + count
    for _, name, count in journal.joke_pressers(chat_id, since - TOP_DAYS * 86400, since):
        before[name] = before.get(name, 0) + count
    if not before:
        return lines  # the first week: nothing to compare with
    trends = []
    delta = {name: now.get(name, 0) - before.get(name, 0) for name in now.keys() | before.keys()}
    up = max((n for n in delta if before.get(n) and delta[n] >= 2), key=lambda n: (delta[n], n), default=None)
    if up:
        trends.append(f"📈 {up} разгоняется: {before[up]} → {now[up]}")
    down = min((n for n in delta if now.get(n) and delta[n] <= -2), key=lambda n: (delta[n], n), default=None)
    if down:
        trends.append(f"📉 {down} подустал: {before[down]} → {now[down]}")
    for name in sorted(n for n in before if before[n] >= 2 and not now.get(n)):
        trends.append(f"👻 {name} пропал: {before[name]} → 0. Видимо, это было личное")
    for name in sorted(n for n in now if now[n] >= 2 and not before.get(n)):
        trends.append(f"🆕 {name} впервые в деле: сразу ×{now[name]}")
    if trends:
        lines += ["", "Против прошлой недели:", *trends]
    return lines


def nominations(journal: Journal, chat_id: int, since: float, joke: str = "") -> list[str]:
    awards = []
    voters = journal.meme_voters(chat_id, since)
    if len(voters) >= 2 and voters[0][1] < voters[-1][1]:
        (stingy, low, _), (generous, high, _) = voters[0], voters[-1]
        awards.append(f"🥶 Душнила недели: {stingy or 'кто-то'} — ставит в среднем {low:.1f}")
        awards.append(f"🤡 Щедрая душа: {generous or 'кто-то'} — ставит в среднем {high:.1f}")
    if joke and (magnet := journal.joke_magnet(chat_id, since)):
        awards.append(f"🫵 «{joke}» чаще всех под мемами: {magnet[0]} ×{magnet[1]}")
    if reposter := journal.top_reposter(chat_id, since):
        awards.append(f"🔁 Баянист недели: {reposter[0]} ×{reposter[1]}")
    return awards


def format_stats(journal: Journal, chat_id: int, joke: str = "") -> str:
    """The ".stats" answer: the chat's memes for all time."""
    memes, repeats, scores, jokes = journal.meme_totals(chat_id)
    if not memes:
        return "Тут ещё не было ни одного мема"
    totals = [f"{memes} {plural(memes, 'мем', 'мема', 'мемов')}", f"{scores} {plural(scores, 'оценка', 'оценки', 'оценок')}"]
    if jokes:
        totals.append(f"🫵 {jokes}")
    if repeats:
        totals.append(f"🔁 {repeats} {plural(repeats, 'баян', 'баяна', 'баянов')}")
    lines = ["📊 Мемы за всё время: " + ", ".join(totals)]

    best = journal.best_memes(chat_id, 0, limit=5, min_voters=STATS_MIN_VOTERS)
    if best:
        lines += ["", f"🏆 Самые топовые (от {STATS_MIN_VOTERS} {plural(STATS_MIN_VOTERS, 'голоса', 'голосов', 'голосов')})"]
        for place, (meme_id, author, score, voters) in enumerate(best, 1):
            url = link(chat_id, meme_id)
            lines.append(f"{place}. {score:.1f}/{TOP_SCORE} — {author} ({votes(voters)})" + (f" {url}" if url else ""))

    by_text: dict[str, list[tuple[str, int]]] = {}
    for text, name, count in journal.joke_pressers(chat_id):
        by_text.setdefault(text, []).append((name, count))
    for text, pressers in by_text.items():
        total = sum(count for _, count in pressers)
        title = f"«{text}»" if text else f"«{joke}»" if joke and len(by_text) == 1 else "шуточную кнопку"
        lines += ["", f"🫵 Кто жал {title} — {total}"]
        lines += [f"{place}. {name} ×{count}" for place, (name, count) in enumerate(pressers[:STATS_LIMIT], 1)]

    lines += ["", "👑 Авторы"]
    for place, (author, count, avg) in enumerate(journal.meme_authors(chat_id, limit=STATS_LIMIT), 1):
        score = f", {avg:.1f} в среднем" if avg is not None else ""
        lines.append(f"{place}. {author} — {count} {plural(count, 'мем', 'мема', 'мемов')}{score}")

    raters = journal.meme_raters(chat_id, limit=STATS_LIMIT)
    if raters:
        lines += ["", "🗳 Кто сколько оценил"]
        for place, (name, count, avg) in enumerate(raters, 1):
            lines.append(f"{place}. {name} — {count} {plural(count, 'оценка', 'оценки', 'оценок')}, ставит {avg:.1f}")

    if reposter := journal.top_reposter(chat_id, 0):
        lines += ["", f"🔁 Главный баянист: {reposter[0]} ×{reposter[1]}"]
    kinds = journal.fund_kinds(chat_id)
    if kinds:
        from bot.quotes import kinds_word  # it imports this module

        authors = ", ".join(f"{name} ×{count}" for name, count in journal.quote_authors(chat_id, limit=3))
        lines += ["", f"🏆 Золотой фонд: {kinds_word(kinds)} · {authors}"]
    return "\n".join(lines)


async def edit_rich(bot: TelegramClient, msg_id, rich_html: str, markup: list | None) -> None:
    """Edits an inline message into a rich one, from the datacenter that
    holds it, as Telethon's own edit_message does for plain text."""
    request = functions.messages.EditInlineBotMessageRequest(
        id=msg_id, rich_message=types.InputRichMessageHTML(rich_html),
        reply_markup=bot.build_reply_markup(markup) if markup else None,
    )
    if bot.session.dc_id == msg_id.dc_id:
        await bot(request)
        return
    sender = await bot._borrow_exported_sender(msg_id.dc_id)
    try:
        await bot._call(sender, request)
    finally:
        await bot._return_exported_sender(sender)


class MemeRatings:
    def __init__(
        self, client: TelegramClient, store: Store, journal: Journal, bot_username: str,
        notify: Callable[[str], Awaitable[None]], joke: str = "",
        top_hour: int = -1, tz: datetime.tzinfo = datetime.UTC, rich: bool = True,
    ):
        self.client = client
        self.store = store
        self.journal = journal
        self.bot_username = bot_username
        self.notify = notify
        self._joke = joke  # MEME_JOKE_BUTTON: ".joke" in the panel wins over it
        self.rich = rich
        self.top_hour = top_hour
        self.tz = tz
        self._last_album: dict[int, int] = {}  # chat id -> grouped_id already rated
        self._told_no_inline = False
        # Chats a rating or a top is being sent to right now, and what was
        # sent: my handlers mustn't take it for me writing there.
        self._sending: set[int] = set()
        self._sent: set[tuple[int, int]] = set()
        self._bot: TelegramClient | None = None  # the panel bot, once set up
        # Called with a quote's token when its rating closes (bot.quotes
        # decides whether it goes to the golden fund), before the card changes.
        self.on_quote_closed: Callable[[int], None] | None = None

    @property
    def joke(self) -> str:
        """The joke button's text now; "" = no button."""
        return self._joke if self.store.meme_joke is None else self.store.meme_joke

    def set_joke(self, text: str) -> str:
        """".joke": a new text for the button ("-" = none); the answer for the panel."""
        old = self.joke
        new = "" if text == "-" else text
        self.store.set_meme_joke(new)
        if not new:
            return "Шуточной кнопки больше нет" if old else "Шуточной кнопки и не было"
        if new == old:
            return f"Шуточная кнопка и так «{new}»"
        return (
            f"Шуточная кнопка теперь «{new}»" + (f" (была «{old}»)" if old else "")
            + ". Нажатия считаются под новым текстом, старые остаются за прежним"
        )

    def is_own(self, event) -> bool:
        """Whether an outgoing message is a rating or a top from here, not mine."""
        return event.chat_id in self._sending or (event.chat_id, event.id) in self._sent

    async def _sending_to(self, chat_id: int, send: Callable[[], Awaitable]):
        self._sending.add(chat_id)
        try:
            sent = await send()
            self._sent.add((chat_id, sent.id))
            return sent
        finally:
            self._sending.discard(chat_id)

    async def send(self, chat_id: int, **kwargs):
        kwargs.setdefault("parse_mode", None)  # names and quotes are people's text, not markdown
        return await self._sending_to(chat_id, lambda: self.client.send_message(chat_id, **kwargs))

    def joke_for(self, token: int) -> str:
        """The joke button under this rating: quotes have none."""
        return "" if self.journal.meme_kind(token) == "quote" else self.joke

    def view(self, token: int, now: float | None = None) -> MemeView:
        meme = self.journal.get_meme(token)
        if meme is None:
            return MemeView()
        if self.journal.meme_kind(token) == "quote":
            scores = {score: [name for _, name in voters] for score, voters in self.journal.meme_scores(token).items()}
            gold = "🏆 Принято в золотой фонд!" if self.journal.is_gold(token) else ""
            return MemeView(scores, 0, gold, QUOTE_QUESTION)
        author_id, _, repeat_of = meme
        scores = {
            score: [f"{name} 😏" if user_id == author_id else name for user_id, name in voters]
            for score, voters in self.journal.meme_scores(token).items()
        }
        repeat = ""
        original = self.journal.get_meme(repeat_of) if repeat_of else None
        if original is not None:
            avg, _, _ = self.journal.meme_tally(repeat_of)
            repeat = repeat_line((time.time() if now is None else now) - original[1], avg)
        return MemeView(scores, self.journal.meme_tally(token)[2], repeat)

    def mentions_joke(self, message) -> bool:
        """A text with the joke button's words in it, in any case, is a meme too."""
        text = getattr(message, "raw_text", None) or ""
        return bool(self.joke) and self.joke.casefold() in text.casefold()

    # The userbot's side: a meme in a chat -> the rating message under it.

    async def on_message(self, message) -> None:
        chat_id = message.chat_id
        if chat_id not in self.store.memes or not (is_meme(message) or self.mentions_joke(message)):
            return
        if message.grouped_id:
            if self._last_album.get(chat_id) == message.grouped_id:
                return  # the rest of an album that's already rated
            self._last_album[chat_id] = message.grouped_id
        try:
            sender = await message.get_sender()
        except (RPCError, ValueError):
            sender = None
        token = random.getrandbits(62)
        media_id = getattr(message.photo or message.document, "id", None)
        self.journal.add_meme(
            token, chat_id, message.id, message.sender_id, (utils.get_display_name(sender) if sender else "") or "Кто-то",
            media_id=media_id, repeat_of=self.journal.first_meme_with(chat_id, media_id) if media_id else None,
        )
        await self.rate(chat_id, message.id, token)

    async def rate(self, chat_id: int, reply_to: int, token: int) -> bool:
        """Sends the rating card for a meme (or a quote) already in the
        journal, as a reply; False if it couldn't."""
        sent = error = None
        for rich in ((True, False) if self.rich else (False,)):
            self.journal.set_meme_rich(token, rich)  # before a click can come
            try:
                query = f"{QUERY}{token}" + ("" if rich else PLAIN)
                results = await self.client.inline_query(self.bot_username, query, entity=chat_id)
                if not results:
                    raise ValueError("the panel bot gave no inline result")
                sent = await self._sending_to(chat_id, lambda: results[0].click(chat_id, reply_to=reply_to))
                break
            except (RPCError, ValueError) as e:
                log.warning("Can't send a %s meme rating in %s: %s", "rich" if rich else "plain", chat_id, e)
                error = e
        if sent is None:
            if not self._told_no_inline:
                self._told_no_inline = True
                await self.notify(f"{NO_INLINE}\n({error})")
            return False
        log.info("Rating %s (%s) for %s in %s", sent.id, "rich" if rich else "plain", reply_to, chat_id)
        return True

    # The panel bot's side: the inline answer and the clicks.

    def is_closed(self, token: int, now: float | None = None) -> bool:
        meme = self.journal.get_meme(token)
        return meme is not None and (time.time() if now is None else now) - meme[1] >= CLOSE_AFTER_SECONDS

    async def show(self, token: int, msg_id, closed: bool = False) -> None:
        """Edits the rating message into what the journal has now; a closed
        one loses its buttons."""
        view = self.view(token)
        markup = None if closed else buttons(token, self.joke_for(token), view.jokes)
        try:
            if self.journal.meme_is_rich(token):
                await edit_rich(self._bot, msg_id, card(view, closed), markup)
            else:
                await self._bot.edit_message(msg_id, header(view, closed), buttons=markup)
        except MessageNotModifiedError:
            pass
        except RPCError as e:
            log.warning("Can't update a meme rating: %s", e)

    async def close_old(self, now: float | None = None) -> None:
        """Ratings older than CLOSE_AFTER_SECONDS: the buttons go. Only the
        ones whose message the panel bot knows (from a click or the inline
        feedback); the rest close on their next click."""
        if self._bot is None:
            return
        before = (time.time() if now is None else now) - CLOSE_AFTER_SECONDS
        for token, inline_id in self.journal.memes_to_close(before):
            self.close(token)  # first: a failing edit isn't retried every minute
            await self.show(token, BinaryReader(inline_id).tgread_object(), closed=True)

    def close(self, token: int) -> None:
        self.journal.close_meme(token)
        if self.on_quote_closed is not None and self.journal.meme_kind(token) == "quote":
            self.on_quote_closed(token)

    def setup_bot(self, bot: TelegramClient, owner_id: int) -> None:
        self._bot = bot

        @bot.on(events.InlineQuery())
        async def on_inline(event) -> None:
            text = event.text or ""
            plain = text.endswith(PLAIN)
            token = text[len(QUERY):len(text) - len(PLAIN) if plain else None]
            # Anyone can type @bot in any chat: only my userbot's rating requests get an answer.
            if event.sender_id != owner_id or not text.startswith(QUERY) or not token.isdigit():
                await event.answer([], cache_time=0, private=True)
                return
            token = int(token)
            if plain:
                await event.answer([event.builder.article(
                    QUESTION, id=str(token), text=header(self.view(token)), buttons=buttons(token, self.joke_for(token)),
                )], cache_time=0, private=True)
                return
            # By hand: Telethon's builder has no rich messages yet.
            await bot(functions.messages.SetInlineBotResultsRequest(
                query_id=event.query.query_id, cache_time=0, private=True,
                results=[types.InputBotInlineResult(
                    id=str(token), type="article", title=QUESTION,
                    send_message=types.InputBotInlineMessageRichMessage(
                        rich_message=types.InputRichMessageHTML(card(self.view(token))),
                        reply_markup=bot.build_reply_markup(buttons(token, self.joke_for(token))),
                    ),
                )],
            ))

        @bot.on(events.Raw(types.UpdateBotInlineSend))
        async def on_inline_sent(update) -> None:
            """With inline feedback on (@BotFather → /setinlinefeedback), the
            rating message's id comes right away, so it closes even if nobody
            clicks."""
            if update.user_id == owner_id and update.msg_id is not None and update.id.isdigit():
                self.journal.set_meme_inline(int(update.id), bytes(update.msg_id))

        @bot.on(events.CallbackQuery(pattern=DATA.encode()))
        async def on_click(event) -> None:
            _, token, choice = event.data.decode().split(":")
            token = int(token)
            if self.journal.meme_is_rich(token) is None:
                await event.answer("Этот мем уже не оценить")
                return
            self.journal.set_meme_inline(token, bytes(event.query.msg_id))
            if self.is_closed(token):
                self.close(token)
                await self.show(token, event.query.msg_id, closed=True)
                await event.answer("⏰ Голосование уже закрыто")
                return
            try:
                voter = await event.get_sender()
            except (RPCError, ValueError):
                voter = None
            name = getattr(voter, "first_name", None) or (utils.get_display_name(voter) if voter else "")
            if choice == "j" and self.journal.meme_kind(token) == "quote":
                await event.answer()  # a quote has no joke button: an old keyboard
                return
            if choice == "j":
                pressed = self.journal.toggle_meme_joke(token, event.sender_id, name, self.joke)
                toast = random.choice(JOKE_TOASTS if pressed else JOKE_UNDO_TOASTS)
            else:
                score = int(choice)
                if score > TOP_SCORE:  # a button of a card from the 1–10 days
                    score = (score + 1) // 2
                self.journal.vote_meme(token, event.sender_id, score, name)
                choice = str(score)
                toast = f"Твоя оценка: {choice}"
            await self.show(token, event.query.msg_id)
            await event.answer(toast)

    # The top.

    def top(self, chat_id: int) -> str:
        return format_top(self.journal, chat_id, datetime.datetime.now(self.tz).timestamp(), self.joke)

    def stats(self, chat_id: int) -> str:
        return format_stats(self.journal, chat_id, self.joke)

    async def weekly_top(self, now: datetime.datetime | None = None) -> None:
        """On Sunday from top_hour: the week's top to every meme chat, once a
        week (remembered in the journal, so a restart doesn't send it twice)."""
        now = now or datetime.datetime.now(self.tz)
        if self.top_hour < 0 or now.weekday() != SUNDAY or now.hour < self.top_hour:
            return
        week = now.date().isoformat()
        if self.journal.get_meta("meme_top_sent") == week:
            return
        self.journal.set_meta("meme_top_sent", week)
        since = now.timestamp() - TOP_DAYS * 86400
        for chat_id in sorted(set(self.store.memes) | set(self.store.fun)):
            if not self.journal.best_memes(chat_id, since, limit=1) and not games_week(self.journal, chat_id, since):
                continue  # a quiet week: no "nothing to show" message
            try:
                await self.send(
                    chat_id, message=format_top(self.journal, chat_id, now.timestamp(), self.joke), link_preview=False,
                )
            except (RPCError, ValueError) as e:
                log.warning("Can't post the weekly meme top in %s: %s", chat_id, e)

    async def run(self) -> None:
        """Closes old ratings and sends the weekly top when it's time, forever."""
        while True:
            try:
                await self.close_old()
            except Exception:
                log.exception("Closing old meme ratings failed")
            try:
                await self.weekly_top()
            except Exception:
                log.exception("Weekly meme top failed")
            await asyncio.sleep(CHECK_EVERY_SECONDS)
