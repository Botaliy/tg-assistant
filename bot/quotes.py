"""The golden fund ("золотой фонд"): what the chat wants to keep for good —
jokes, memes, videos.

In the chats with ".fun" on, anyone answers a message with "в фонд" (or
"золото", "в цитатник", 🏆; without a reply it's the message right above)
and it goes straight into the fund, no vote: text, a photo, a video, a gif
or a round video. Media is downloaded to data/fund/<chat>/ (up to
MAX_MEDIA_BYTES; a bigger one is kept as a link to the chat), so the fund
outlives the chat's history. "из фонда" as a reply (to the message or to the
bot's "в фонде под №5") takes it back out: whoever put it there, or me.
".gold" (mine, as a reply) does what "в фонд" does. Jokes were voted on
before; a vote still open when this shipped is judged the old way.

Text is kept with what it answered, since a punchline without its setup is
lost on everyone. Anyone in the chat reads it:
- "цитата": a random one (not one of the last few shown), a meme comes as itself;
- "цитата @вася" or "цитата вася": one of Vasya's; "цитата 12": number 12;
- "золотой фонд" (or "цитаты"): how big it is, the latest and who has the most.
The weekly meme top gets the quote of the week, ".stats" the fund's numbers,
the Mini App (bot.webapp, fund.html) shows all of it.
"""

import asyncio
import datetime
import html
import logging
import random
import re
from collections import deque
from pathlib import Path

from telethon import TelegramClient, types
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
REMOVE = {"из фонда", "убрать из фонда", "удалить из фонда", "из фонда вон"}
# Bigger media stays in the fund as a link to the chat (the VPS has a small disk).
MAX_MEDIA_BYTES = 50 * 1024 * 1024
# "цитата" uploads a file again; a bigger one comes as text with a link.
MAX_SEND_BYTES = 20 * 1024 * 1024
# The extensions a file is kept under (the sender sets the type: no .html here).
EXTENSIONS = {"photo": {".jpg", ".jpeg", ".png", ".webp"}, "video": {".mp4", ".mov", ".webm"}}
DOWNLOAD_SECONDS = 180
# Telegram's caption limit is 1024 characters.
CAPTION_TEXT = 600
CAPTION_CONTEXT = 150
GOLD_MIN_VOTERS = 3
GOLD_MIN_SCORE = 4.0
MAX_QUOTE = 1000
MAX_CONTEXT = 300
# A random quote isn't one of the last this many shown (while the fund is bigger).
RECENT = 20
LATEST = 5

# What a fund entry is: its kind -> icon, name (for "В фонде под №5: мем от Васи"), plural forms.
KINDS = {
    "": ("💬", "цитата", ("цитата", "цитаты", "цитат")),
    "photo": ("🖼", "мем", ("мем", "мема", "мемов")),
    "video": ("🎬", "видео", ("видео", "видео", "видео")),
    "gif": ("🎞", "гифка", ("гифка", "гифки", "гифок")),
    "round": ("⭕", "кружок", ("кружок", "кружка", "кружков")),
}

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
    return f"{n} {plural(n, 'запись', 'записи', 'записей')}"


def kinds_word(kinds: dict[str, int]) -> str:
    """{"": 7, "photo": 3} -> "7 цитат, 3 мема"."""
    return ", ".join(
        f"{n} {plural(n, *KINDS[kind][2])}" for kind, n in sorted(kinds.items(), key=lambda item: (-item[1], list(KINDS).index(item[0]) if item[0] in KINDS else 0))
        if kind in KINDS and n
    )


def video_of(message) -> tuple[int | None, int | None, float | None]:
    """A video's width, height and length, as Telegram knows them."""
    info = getattr(message, "file", None)
    return getattr(info, "width", None), getattr(info, "height", None), getattr(info, "duration", None)


def media_of(message) -> str:
    """What media the message is, as the fund calls it; "" for none it keeps
    (a link's preview isn't the message's media)."""
    if not isinstance(getattr(message, "media", None), (types.MessageMediaPhoto, types.MessageMediaDocument)):
        return ""
    if getattr(message, "photo", None):
        return "photo"
    if getattr(message, "video_note", None):
        return "round"
    if getattr(message, "gif", None):
        return "gif"
    if getattr(message, "video", None):
        return "video"
    document = getattr(message, "document", None)
    if document is not None and (getattr(document, "mime_type", "") or "").startswith("image/") \
            and not getattr(message, "sticker", None):
        return "photo"
    return ""


def format_quote(quote: dict, tz: datetime.tzinfo, caption: bool = False) -> str:
    """One entry of the fund, as HTML; caption: short enough to go under its media."""
    lines = [f"🏆 <b>Золотой фонд</b> · №{quote['number']}"]
    context, text = quote["context"], quote["text"]
    if caption:
        context, text = short(context, CAPTION_CONTEXT), short(text, CAPTION_TEXT)
    if context:
        who = f"{html.escape(quote['context_author'])}: " if quote["context_author"] else ""
        lines.append(f"<i>{who}{html.escape(context)}</i>")
    media = quote.get("media") or ""
    if text:
        lines.append(f"<blockquote>{html.escape(text)}</blockquote>")
    elif media and not caption:
        icon, name, _ = KINDS.get(media, KINDS["photo"])
        lines.append(f"{icon} {name.capitalize()}")
    signature = f"— <b>{html.escape(quote['author'])}</b>, {date_of(quote['said_at'], tz)}"
    if quote["score"] is not None and quote["voters"]:
        signature += f" · ⭐ {quote['score']:.1f} · 👥 {quote['voters']}"
    url = link(quote["chat_id"], quote["msg_id"])
    if url:
        signature += f' · <a href="{url}">в чате</a>'
    lines.append(signature)
    return "\n".join(lines)


def entry_line(quote: dict, limit: int = 80) -> str:
    """"№12 🖼 «подпись» — Вася" for a list. HTML."""
    icon, name, _ = KINDS.get(quote.get("media") or "", KINDS["photo"])
    what = f"«{html.escape(short(quote['text'], limit))}»" if quote["text"] else name
    return f"№{quote['number']} {icon} {what} — {html.escape(quote['author'])}"


def format_fund(
    fund: list[dict], authors: list[tuple[str, int]], app_link: str = "", kinds: dict[str, int] | None = None,
) -> str:
    """"золотой фонд": its size, the latest entries, who has the most, and a
    link to the whole fund in the Mini App. HTML."""
    if not fund:
        return (
            "🏆 Золотой фонд пока пуст. Ответь «в фонд» на смешное сообщение, мем или видео — "
            "и оно останется тут навсегда"
        )
    head = f"🏆 <b>Золотой фонд</b>: {quotes_word(len(fund))}"
    if kinds and len([n for n in kinds.values() if n]) > 1:
        head += f" ({kinds_word(kinds)})"
    lines = [head, "", "🆕 <b>Свежее</b>"]
    lines += [entry_line(q) for q in reversed(fund[-LATEST:])]
    if authors:
        lines += ["", "🎙 <b>Главные острословы</b>"]
        lines += [f"{place}. {html.escape(name)} — {count}" for place, (name, count) in enumerate(authors, 1)]
    lines += [
        "", "«в фонд» ответом — сохранить, «из фонда» — убрать",
        "«цитата» — случайная, «цитата @ник» — его, «цитата 12» — по номеру",
    ]
    if app_link:
        lines.append(f'📜 <a href="{html.escape(app_link)}">Весь фонд с поиском</a>')
    return "\n".join(lines)


def quote_of_the_week(journal: Journal, chat_id: int, since: float) -> str | None:
    """For the weekly top: one joke that went into the fund this week (the
    best-rated, if any were voted on), and how much went in."""
    week = journal.gold_quotes(chat_id, since)
    if not week:
        return None
    texts = [q for q in week if q["text"]]
    line = ""
    if texts:
        rated = [q for q in texts if q["score"] is not None]
        best = max(rated, key=lambda q: (q["score"], q["voters"], -q["number"])) if rated else random.choice(texts)
        line = f"💬 Цитата недели (№{best['number']}): «{short(best['text'], 200)}» — {best['author']}"
    kinds: dict[str, int] = {}
    for q in week:
        kinds[q["media"] or ""] = kinds.get(q["media"] or "", 0) + 1
    if len(week) > 1 or not texts:
        line += ("\n" if line else "") + f"🏆 В фонд за неделю: {kinds_word(kinds)}"
    return line


class Quotes(Speaker):
    def __init__(
        self, client: TelegramClient, store: Store, journal: Journal, memes: MemeRatings,
        tz: datetime.tzinfo = datetime.UTC, media_dir: Path | None = None,
    ):
        super().__init__(client)
        self.store = store
        self.journal = journal
        self.memes = memes
        self.tz = tz
        self.media_dir = media_dir  # None: media is kept as a link only
        self._recent: dict[int, deque[int]] = {}  # chat id -> numbers shown lately
        self.panel_bot = ""  # its username, when the Mini App is on: the fund's link goes through it
        memes.on_quote_closed = self.judge

    # Into the fund.

    def judge(self, token: int) -> None:
        """A vote from before the fund stopped voting closed: into the fund if
        the chat liked it."""
        if self.journal.is_gold(token):
            return  # "в фонд" or ".gold" put it there already, or it's judged
        avg, voters, _ = self.journal.meme_tally(token)
        gold = avg is not None and voters >= GOLD_MIN_VOTERS and avg >= GOLD_MIN_SCORE
        self.journal.make_gold(token, avg, voters, gold)
        log.info("Quote %s: %s from %s votes -> %s", token, avg, voters, "gold" if gold else "no")

    def number_of(self, chat_id: int, token: int) -> int | None:
        return next((q["number"] for q in self.journal.gold_quotes(chat_id) if q["token"] == token), None)

    def media_path(self, chat_id: int, name: str) -> Path | None:
        return self.media_dir / str(chat_id) / name if self.media_dir is not None and name else None

    async def _download(self, chat_id: int, target, token: int, media: str) -> tuple[str, str]:
        """The media's file name and the video's cover under media_dir/<chat>;
        "" for what couldn't be kept."""
        if self.media_dir is None or not media:
            return "", ""
        info = getattr(target, "file", None)
        size = getattr(info, "size", None) or 0
        if size > MAX_MEDIA_BYTES:
            log.info("Fund: %s in %s is %s bytes, kept as a link", target.id, chat_id, size)
            return "", ""
        folder = self.media_dir / str(chat_id)
        folder.mkdir(parents=True, exist_ok=True)
        ext = (getattr(info, "ext", None) or "").lower()
        if ext not in EXTENSIONS["photo" if media == "photo" else "video"]:
            ext = ".jpg" if media == "photo" else ".mp4"
        name = f"{token}{ext}"
        try:
            saved = await asyncio.wait_for(
                self.client.download_media(target, file=str(folder / name)), DOWNLOAD_SECONDS,
            )
        except (RPCError, ValueError, TypeError, OSError, TimeoutError) as e:
            log.warning("Fund: can't download %s in %s: %s", target.id, chat_id, e)
            (folder / name).unlink(missing_ok=True)
            return "", ""
        if not saved:
            return "", ""
        thumb = ""
        if media != "photo":
            try:
                cover = self.client.download_media(target, file=str(folder / f"{token}_t.jpg"), thumb=-1)
                if await asyncio.wait_for(cover, DOWNLOAD_SECONDS):
                    thumb = f"{token}_t.jpg"
            except (RPCError, ValueError, TypeError, OSError, IndexError, TimeoutError) as e:
                log.info("Fund: no cover for %s in %s: %s", target.id, chat_id, e)
        return name, thumb

    async def _save(self, chat_id: int, target, nominator: str, nominator_id: int | None) -> str:
        """Puts the message into the fund; what to answer (in the chat)."""
        media = media_of(target)
        text = (target.raw_text or "").strip()
        if not media and not text:
            return "🏆 В фонд берём текст, фото, видео, гифки и кружки"
        existing = self.journal.quote_by_message(chat_id, target.id)
        if existing is not None:
            token, gold = existing
            if not gold:  # a joke whose old vote failed or is still open
                self.journal.make_gold(token, *self.journal.meme_tally(token)[:2])
            return f"🏆 Это уже в фонде под №{self.number_of(chat_id, token)}"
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
        token = random.getrandbits(62)
        file, thumb = await self._download(chat_id, target, token, media)
        said_at = target.date.timestamp() if getattr(target, "date", None) else None
        added = self.journal.add_quote(
            token, chat_id, target.id, target.sender_id, name_of(author), getattr(author, "username", None) or "",
            text[:MAX_QUOTE], context_author, context, said_at, nominator, True, nominator_id, media, file, thumb,
            video_of(target) if media != "photo" else None,
        )
        if not added:  # "в фонд" twice at once: the other one saved it
            self._delete_files(chat_id, file, thumb)
            existing = self.journal.quote_by_message(chat_id, target.id)
            return f"🏆 Это уже в фонде под №{self.number_of(chat_id, existing[0]) if existing else '?'}"
        log.info("Fund %s: %s by %s (%s, %s)", chat_id, target.id, nominator_id, media or "text", file or "no file")
        _, name, _ = KINDS[media]
        return f"🏆 В фонде под №{self.number_of(chat_id, token)}: {name}, автор — {name_of(author)}"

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
        log.info("Into the fund in %s by %s: %s", chat_id, message.sender_id, getattr(target, "id", None))
        if target is None:
            await self.say(chat_id, "🏆 Ответь «в фонд» на то, что сохранить", reply_to=message.id)
            return
        try:
            nominator = name_of(await message.get_sender())
        except (RPCError, ValueError):
            nominator = ""
        answer = await self._save(chat_id, target, nominator, message.sender_id)
        await self._confirm(chat_id, answer, target.id)

    async def add_gold(self, chat_id: int, reply_to_id: int | None) -> str:
        """".gold" as a reply: "в фонд" from the panel; the answer for the panel."""
        if reply_to_id is None:
            raise ValueError("Напиши .gold ответом на сообщение")
        messages = await self.client.get_messages(chat_id, ids=[reply_to_id])
        target = messages[0] if messages else None
        if target is None:
            raise ValueError("Не вижу это сообщение")
        answer = await self._save(chat_id, target, "", None)
        await self._confirm(chat_id, answer, target.id)
        return answer.removeprefix("🏆 ")

    async def _confirm(self, chat_id: int, answer: str, reply_to: int) -> None:
        """"В фонде под №5" with a link to the whole fund in the Mini App."""
        url = self.app_link(chat_id) if "в фонде под №" in answer.casefold() else ""
        if not url:
            await self.say(chat_id, answer, reply_to=reply_to)
            return
        text = f'{html.escape(answer)}\n📜 <a href="{html.escape(url)}">Весь фонд</a>'
        await self.say(chat_id, text, reply_to=reply_to, html=True)

    def _delete_files(self, chat_id: int, *names: str) -> None:
        for name in names:
            path = self.media_path(chat_id, name)
            if path is not None:
                path.unlink(missing_ok=True)

    async def remove(self, message) -> None:
        """"из фонда" as a reply to the entry or to the bot's "в фонде под №5"."""
        chat_id = message.chat_id
        try:
            target = await message.get_reply_message() if message.is_reply else None
        except (RPCError, ValueError):
            target = None
        if target is None:
            await self.say(chat_id, "🏆 Ответь «из фонда» на то, что убрать", reply_to=message.id)
            return
        found = self.journal.quote_by_message(chat_id, target.id)
        if found is None and getattr(target, "out", False) and getattr(target, "reply_to_msg_id", None):
            # The bot's "🏆 В фонде под №5" answers the entry itself.
            found = self.journal.quote_by_message(chat_id, target.reply_to_msg_id)
        quote = self.journal.quote(found[0]) if found is not None and found[1] else None
        if quote is None:
            await self.say(chat_id, "🏆 Этого и так нет в фонде", reply_to=message.id)
            return
        if not getattr(message, "out", False) and (quote["nominator_id"] is None or message.sender_id != quote["nominator_id"]):
            await self.say(
                chat_id, "🏆 Убрать из фонда может только тот, кто положил. Фонд не урна для сожалений",
                reply_to=message.id,
            )
            return
        number = self.number_of(chat_id, quote["token"])
        self.journal.drop_quote(quote["token"])
        self._delete_files(chat_id, quote["file"], quote["thumb"])
        log.info("Fund %s: №%s out by %s", chat_id, number, message.sender_id)
        await self.say(chat_id, f"🗑 №{number} убран из фонда, номера после него сдвинулись", reply_to=message.id)

    async def show(self, chat_id: int, quote: dict, reply_to: int) -> None:
        """An entry in the chat: a meme as itself with the caption, text as text."""
        path = self.media_path(chat_id, quote.get("file") or "")
        if path is not None and path.exists() and path.stat().st_size <= MAX_SEND_BYTES:
            cover = self.media_path(chat_id, quote.get("thumb") or "")
            attributes = None
            if quote["media"] in ("video", "round", "gif") and quote.get("width"):
                # Without them (and without hachoir) Telegram shows a 1×1 video of 0:00.
                attributes = [types.DocumentAttributeVideo(
                    int(quote.get("duration") or 0), quote["width"], quote.get("height") or quote["width"],
                    round_message=quote["media"] == "round", supports_streaming=True,
                )]
            try:
                await self._sending_to(chat_id, lambda: self.client.send_file(
                    chat_id, str(path), caption=format_quote(quote, self.tz, caption=True), parse_mode="html",
                    reply_to=reply_to, supports_streaming=quote["media"] in ("video", "round"),
                    video_note=quote["media"] == "round", attributes=attributes,
                    thumb=str(cover) if cover is not None and cover.exists() else None,
                ))
                return
            except (RPCError, ValueError, OSError) as e:
                log.warning("Fund: can't send №%s to %s: %s", quote["number"], chat_id, e)
        await self.say(chat_id, format_quote(quote, self.tz), reply_to=reply_to, html=True)

    # Out of the fund.

    def pick(self, chat_id: int, arg: str) -> dict | str:
        """The quote "цитата <arg>" asks for, or why there's none."""
        fund = self.journal.gold_quotes(chat_id)
        if not fund:
            return "🏆 Золотой фонд пока пуст. Ответь «в фонд» на смешное сообщение, мем или видео"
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
                return f"🏆 {arg}: пока ничего в золотом фонде"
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
        if normalize(text) in REMOVE:
            await self.remove(message)
            return True
        if normalize(text) in FUND:
            fund = self.journal.gold_quotes(chat_id)
            await self.say(
                chat_id,
                format_fund(
                    fund, self.journal.quote_authors(chat_id), self.app_link(chat_id), self.journal.fund_kinds(chat_id),
                ),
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
            await self.show(chat_id, quote, message.id)
        return True

