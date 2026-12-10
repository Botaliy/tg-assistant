import asyncio
import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from telethon import types

from bot import commands
from bot.journal import Journal
from bot.memes import format_stats, format_top
from bot.quotes import Quotes, format_fund, format_quote, is_nomination
from bot.store import Store

CHAT = -1001234
VASYA, PETYA, ME = 11, 22, 33


def person(user_id, name, username=""):
    return SimpleNamespace(id=user_id, first_name=name, username=username, bot=False)


PEOPLE = {VASYA: person(VASYA, "Вася", "vasya"), PETYA: person(PETYA, "Петя"), ME: person(ME, "Я")}


def message(msg_id, text, sender=VASYA, reply=None, date=None):
    async def get_sender():
        return PEOPLE[sender]

    async def get_reply_message():
        return reply

    return SimpleNamespace(
        chat_id=CHAT, id=msg_id, raw_text=text, sender_id=sender, is_reply=reply is not None,
        get_sender=get_sender, get_reply_message=get_reply_message,
        date=date or datetime.datetime(2026, 3, 3, 12, tzinfo=datetime.UTC),
    )


class FakeMemes:
    def __init__(self, rates=True):
        self.rates, self.rated, self.on_quote_closed = rates, [], None
        self.closed: set[int] = set()

    async def rate(self, chat_id, reply_to, token):
        self.rated.append((chat_id, reply_to, token))
        return self.rates

    def is_closed(self, token):
        return token in self.closed


class FakeUserbot:
    def __init__(self):
        self.sent = []
        self.messages = {}

    async def send_message(self, chat_id, text, reply_to=None, parse_mode=None, link_preview=True):
        self.sent.append((chat_id, text, reply_to, parse_mode))
        return SimpleNamespace(id=500 + len(self.sent))

    async def get_messages(self, chat_id, ids):
        return [self.messages.get(i) for i in ids]


def make(tmp_path, on=True, rates=True):
    store = Store(tmp_path / "rules.json")
    if on:
        store.set_fun(CHAT, True, "Друзья")
    journal = Journal(tmp_path / "assistant.db")
    client, memes = FakeUserbot(), FakeMemes(rates)
    quotes = Quotes(client, store, journal, memes, datetime.UTC, tmp_path / "fund")
    return quotes, client, journal, memes


def run(coro):
    return asyncio.run(coro)


def vote(journal, token, scores):
    for user_id, score in enumerate(scores, 100):
        journal.vote_meme(token, user_id, score, f"u{user_id}")


def test_nominations():
    assert is_nomination("В фонд!") and is_nomination("золото") and is_nomination("🏆")
    assert is_nomination("в цитатник") and not is_nomination("в фонд пенсионный") and not is_nomination("")


def test_a_reply_puts_it_in_the_fund_right_away(tmp_path):
    quotes, client, journal, memes = make(tmp_path)
    setup = message(1, "а кто пиво брал?", sender=PETYA)
    joke = message(2, "я брал, но выпил", reply=setup)
    assert run(quotes.on_message(message(3, "в фонд", sender=PETYA, reply=joke)))
    assert memes.rated == []  # no vote
    (q,) = journal.gold_quotes(CHAT)
    assert (q["text"], q["context"], q["context_author"], q["nominator_id"], q["media"]) == (
        "я брал, но выпил", "а кто пиво брал?", "Петя", PETYA, "",
    )
    assert client.sent[-1][1:3] == ("🏆 В фонде под №1: цитата, автор — Вася", 2)
    # Asked again: it's there already.
    run(quotes.on_message(message(4, "золото", sender=ME, reply=joke)))
    assert client.sent[-1][1] == "🏆 Это уже в фонде под №1" and len(journal.gold_quotes(CHAT)) == 1


def test_memes_and_videos_go_in_with_their_files(tmp_path):
    quotes, client, journal, _ = make(tmp_path)
    downloads = []

    async def download_media(target, file, thumb=None):
        downloads.append((target.id, Path(file).name, thumb))
        Path(file).write_bytes(b"x")
        return file

    client.download_media = download_media
    meme = message(2, "")
    meme.media, meme.photo, meme.file = types.MessageMediaPhoto(), object(), SimpleNamespace(size=1000, ext=".jpg")
    video = message(4, "смотри до конца")
    video.media, video.video = types.MessageMediaDocument(), object()
    video.file = SimpleNamespace(size=2000, ext=".html", width=640, height=360, duration=12.5)
    huge = message(6, "")
    huge.media, huge.video = types.MessageMediaDocument(), object()
    huge.file = SimpleNamespace(size=10**9, ext=".mp4")
    sticker = message(8, "https://youtu.be/x")  # a link's preview photo isn't a meme
    sticker.photo, sticker.media = object(), types.MessageMediaWebPage(types.WebPageEmpty(1))
    for n, target in ((3, meme), (5, video), (7, huge), (9, sticker)):
        run(quotes.on_message(message(n, "в фонд", sender=PETYA, reply=target)))
    fund = journal.gold_quotes(CHAT)
    assert [(q["media"], q["text"]) for q in fund] == [
        ("photo", ""), ("video", "смотри до конца"), ("video", ""), ("", "https://youtu.be/x"),
    ]
    assert (fund[1]["width"], fund[1]["height"], fund[1]["duration"]) == (640, 360, 12.5)
    assert fund[0]["file"] == f"{fund[0]['token']}.jpg" and fund[0]["thumb"] == ""
    assert fund[1]["file"] == f"{fund[1]['token']}.mp4" and fund[1]["thumb"] == f"{fund[1]['token']}_t.jpg"
    assert fund[2]["file"] == ""  # too big: kept as a link
    assert [d[0] for d in downloads] == [2, 4, 4] and downloads[2][2] == -1
    assert (tmp_path / "fund" / str(CHAT) / fund[0]["file"]).exists()
    assert "мем, автор — Вася" in client.sent[0][1]

    # "цитата 1" sends the meme itself, with the caption.
    sent_files = []

    async def send_file(chat_id, path, caption, parse_mode, reply_to, supports_streaming, video_note, attributes, thumb):
        sent_files.append((Path(path).name, caption, reply_to))
        if attributes:
            sent_files.append((attributes[0].w, attributes[0].h, attributes[0].duration, Path(thumb).name))
        return SimpleNamespace(id=900)

    client.send_file = send_file
    run(quotes.on_message(message(10, "цитата 1")))
    caption = '🏆 <b>Золотой фонд</b> · №1\n— <b>Вася</b>, 3 марта 2026 · <a href="https://t.me/c/1234/2">в чате</a>'
    assert sent_files == [(fund[0]["file"], caption, 10)]
    run(quotes.on_message(message(12, "цитата 2")))
    assert sent_files[-1] == (640, 360, 12, fund[1]["thumb"])
    run(quotes.on_message(message(11, "цитата 3")))  # no file: a text with the link
    assert "🎬 Видео" in client.sent[-1][1]

    text = format_fund(fund, journal.quote_authors(CHAT), kinds=journal.fund_kinds(CHAT))
    assert "4 записи (2 видео, 1 цитата, 1 мем)" in text and "№1 🖼 мем — Вася" in text


def test_out_of_the_fund(tmp_path):
    quotes, client, journal, _ = make(tmp_path)
    (tmp_path / "fund" / str(CHAT)).mkdir(parents=True)
    joke, other = message(2, "шутка"), message(4, "ещё шутка")
    run(quotes.on_message(message(3, "в фонд", sender=PETYA, reply=joke)))
    run(quotes.on_message(message(5, "в фонд", sender=PETYA, reply=other)))
    first = journal.gold_quotes(CHAT)[0]
    journal.db.execute("UPDATE quotes SET file = 'f.jpg' WHERE token = ?", (first["token"],))
    (tmp_path / "fund" / str(CHAT) / "f.jpg").write_bytes(b"x")
    # Only whoever put it in (or me) takes it out.
    run(quotes.on_message(message(6, "из фонда", sender=VASYA, reply=joke)))
    assert "только тот, кто положил" in client.sent[-1][1] and len(journal.gold_quotes(CHAT)) == 2
    run(quotes.on_message(message(7, "Из фонда!", sender=PETYA, reply=joke)))
    assert client.sent[-1][1].startswith("🗑 №1 убран из фонда")
    assert [q["text"] for q in journal.gold_quotes(CHAT)] == ["ещё шутка"]
    assert not (tmp_path / "fund" / str(CHAT) / "f.jpg").exists()
    # A reply to the bot's own "в фонде под №1" works too.
    answer = message(8, "🏆 В фонде под №1: цитата, автор — Вася", sender=ME)
    answer.out, answer.reply_to_msg_id = True, 4
    mine = message(9, "из фонда", sender=ME)
    mine.out = True
    mine.is_reply, mine.get_reply_message = True, (lambda: _coro(answer))
    run(quotes.on_message(mine))
    assert journal.gold_quotes(CHAT) == []
    run(quotes.on_message(message(10, "из фонда", sender=PETYA, reply=joke)))
    assert "и так нет" in client.sent[-1][1]


async def _coro(value):
    return value


@pytest.mark.parametrize("scores, gold", [([5, 4, 4], True), ([5, 5], False), ([5, 4, 2], False), ([5, 4, 3], True)])
def test_an_old_vote_still_decides(tmp_path, scores, gold):
    quotes, _, journal, memes = make(tmp_path)
    journal.add_quote(7, CHAT, 2, VASYA, "Вася", "", "шутка")
    journal.add_meme(7, CHAT, 2, VASYA, "Вася", kind="quote")
    assert memes.on_quote_closed == quotes.judge
    vote(journal, 7, scores)
    quotes.judge(7)
    assert journal.is_gold(7) is gold


def test_an_old_vote_gives_way_to_the_fund(tmp_path):
    quotes, client, journal, _ = make(tmp_path)
    journal.add_quote(7, CHAT, 2, VASYA, "Вася", "", "шутка")
    journal.add_meme(7, CHAT, 2, VASYA, "Вася", kind="quote")
    vote(journal, 7, [2])
    quotes.judge(7)
    assert not journal.is_gold(7)
    run(quotes.on_message(message(3, "в фонд", sender=PETYA, reply=message(2, "шутка"))))
    assert journal.is_gold(7) and client.sent[-1][1] == "🏆 Это уже в фонде под №1"
    gold_ts = journal.gold_quotes(CHAT)[0]["gold_ts"]
    quotes.judge(7)  # a late click on the old card
    assert journal.is_gold(7) and journal.gold_quotes(CHAT)[0]["gold_ts"] == gold_ts


def test_without_a_reply_it_is_the_message_above(tmp_path):
    quotes, client, journal, _ = make(tmp_path)
    card = message(9, "Оцени мем")
    card.via_bot_id = 1
    above = message(8, "шутка сверху", sender=PETYA)

    async def iter_messages(chat_id, limit, max_id):
        assert max_id == 10
        for m in (card, above):
            yield m

    client.iter_messages = iter_messages
    assert run(quotes.on_message(message(10, "в фонд!")))
    assert journal.quote_by_message(CHAT, 8) is not None and client.sent[-1][2] == 8


def test_the_fund_needs_the_chat_turned_on(tmp_path):
    off, *_ = make(tmp_path, on=False)
    assert not run(off.on_message(message(3, "в фонд", reply=message(2, "шутка"))))


def test_quotes_dont_count_as_memes(tmp_path):
    quotes, _, journal, _ = make(tmp_path)
    run(quotes.on_message(message(3, "в фонд", sender=PETYA, reply=message(2, "шутка"))))
    assert journal.best_memes(CHAT, 0) == [] and journal.meme_totals(CHAT) == (0, 0, 0, 0)
    top = format_top(journal, CHAT, journal.gold_quotes(CHAT)[0]["gold_ts"] + 60)
    assert "💬 Цитата недели (№1): «шутка» — Вася" in top


def add(journal, n, author_id=VASYA, author="Вася", username="vasya", score=None):
    journal.add_quote(n, CHAT, n, author_id, author, username, f"шутка {n}", gold=True)
    if score is not None:
        journal.make_gold(n, score, 3)


def test_picking_a_quote(tmp_path):
    quotes, _, journal, _ = make(tmp_path)
    assert "пуст" in quotes.pick(CHAT, "")
    add(journal, 1)
    add(journal, 2, PETYA, "Петя", "")
    assert quotes.pick(CHAT, "2")["text"] == "шутка 2" and quotes.pick(CHAT, "№1")["number"] == 1
    assert "№5 нет" in quotes.pick(CHAT, "5")
    assert quotes.pick(CHAT, "@vasya")["author"] == "Вася" and quotes.pick(CHAT, "петя")["author"] == "Петя"
    assert "пока ничего" in quotes.pick(CHAT, "@nobody")
    # Random ones don't repeat while there are others.
    quotes._recent.clear()
    assert {quotes.pick(CHAT, "")["number"] for _ in range(2)} == {1, 2}


def test_showing_quotes(tmp_path):
    quotes, client, journal, _ = make(tmp_path)
    journal.add_quote(1, CHAT, 7, VASYA, "Вася <3", "", "я брал, но выпил", "Петя", "кто пиво брал?", said_at=0, gold=True)
    journal.make_gold(1, 4.6, 5)
    assert run(quotes.on_message(message(8, "Цитата")))
    _, text, reply_to, mode = client.sent[-1]
    assert mode == "html" and reply_to == 8
    assert "<i>Петя: кто пиво брал?</i>" in text and "<blockquote>я брал, но выпил</blockquote>" in text
    assert "Вася &lt;3" in text and "⭐ 4.6 · 👥 5" in text and "https://t.me/c/1234/7" in text
    assert not run(quotes.on_message(message(9, "цитата великого человека: ...")))
    assert run(quotes.on_message(message(10, "золотой фонд")))
    assert "1 запись" in client.sent[-1][1] and "Главные острословы" in client.sent[-1][1]


def test_format_fund_and_quote(tmp_path):
    _, _, journal, _ = make(tmp_path)
    assert "пуст" in format_fund([], [])
    for n in range(1, 8):
        add(journal, n, score=n / 2)
    fund = journal.gold_quotes(CHAT)
    text = format_fund(fund, journal.quote_authors(CHAT))
    assert text.index("№7") < text.index("№3") and "№2 💬" not in text  # the latest five
    assert "1. Вася — 7" in text
    assert "№3" in format_quote(fund[2], datetime.UTC) and "· ⭐ 1.5 · 👥 3" in format_quote(fund[2], datetime.UTC)


def test_gold_puts_it_in_right_away(tmp_path):
    quotes, client, _, _ = make(tmp_path)
    client.messages[5] = message(5, "лучшая шутка")
    assert run(quotes.add_gold(CHAT, 5)) == "В фонде под №1: цитата, автор — Вася"
    assert client.sent[-1][1] == "🏆 В фонде под №1: цитата, автор — Вася" and client.sent[-1][2] == 5
    assert run(quotes.add_gold(CHAT, 5)) == "Это уже в фонде под №1"
    quotes.panel_bot = "panel_bot"  # the Mini App is on: the answer links to the fund
    assert run(quotes.add_gold(CHAT, 5)) == "Это уже в фонде под №1"
    assert client.sent[-1][1:] == (
        '🏆 Это уже в фонде под №1\n📜 <a href="https://t.me/panel_bot?startapp=fund_m1001234">Весь фонд</a>', 5, "html",
    )
    with pytest.raises(ValueError):
        run(quotes.add_gold(CHAT, None))


def test_stats_count_the_fund(tmp_path):
    _, _, journal, _ = make(tmp_path)
    journal.add_meme(1, CHAT, 1, VASYA, "Вася")
    add(journal, 2)
    assert "🏆 Золотой фонд: 1 цитата · Вася ×1" in format_stats(journal, CHAT)


def test_fun_command_and_old_settings(tmp_path):
    import json

    (tmp_path / "rules.json").write_text(json.dumps({"memes": {"5": "A"}, "coin": {"6": "B"}}), encoding="utf-8")
    assert Store(tmp_path / "rules.json").fun == {5: "A", 6: "B"}  # on where memes or the coin were
    store = Store(tmp_path / "rules.json")
    commands.execute(store, commands.parse(".fun off"), 5, "A")
    assert Store(tmp_path / "rules.json").fun == {6: "B"}  # and it stays off
    assert not commands.execute(store, commands.parse(".fun"), 7, "C").is_error and 7 in store.fun
    assert "Цитаты, дуэли, гороскоп: C #7" in commands.format_rules(store, 7)
    assert commands.execute(store, commands.parse(".fun"), None).is_error


def test_the_fund_links_to_the_mini_app():
    from bot.panel import fund_chat
    from bot.quotes import format_fund

    quote = {"number": 1, "text": "шутка", "author": "Вася", "score": None, "voters": 0}
    text = format_fund([quote], [], "https://t.me/panel_bot?startapp=fund_m5595009812")
    assert text.endswith('📜 <a href="https://t.me/panel_bot?startapp=fund_m5595009812">Весь фонд с поиском</a>')
    assert "Весь фонд" not in format_fund([quote], [])
    assert fund_chat("/start fund_m5595009812") == -5595009812 and fund_chat("/start fund") == 0
    assert fund_chat("/start") is None
