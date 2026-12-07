import asyncio
import datetime
from types import SimpleNamespace

import pytest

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
    quotes = Quotes(client, store, journal, memes, datetime.UTC)
    return quotes, client, journal, memes


def run(coro):
    return asyncio.run(coro)


def vote(journal, token, scores):
    for user_id, score in enumerate(scores, 100):
        journal.vote_meme(token, user_id, score, f"u{user_id}")


def test_nominations():
    assert is_nomination("В фонд!") and is_nomination("золото") and is_nomination("🏆")
    assert is_nomination("в цитатник") and not is_nomination("в фонд пенсионный") and not is_nomination("")


def test_a_reply_puts_the_joke_up_for_a_vote(tmp_path):
    quotes, client, journal, memes = make(tmp_path)
    setup = message(1, "а кто пиво брал?", sender=PETYA)
    joke = message(2, "я брал, но выпил", reply=setup)
    assert run(quotes.on_message(message(3, "в фонд", sender=PETYA, reply=joke)))
    (chat_id, reply_to, token), = memes.rated
    assert (chat_id, reply_to) == (CHAT, 2)
    assert journal.meme_kind(token) == "quote" and journal.get_meme(token)[0] == VASYA
    assert journal.quote_by_message(CHAT, 2) == (token, False)
    assert memes.on_quote_closed == quotes.judge
    # Asked again: it's already being voted on.
    run(quotes.on_message(message(4, "золото", sender=ME, reply=joke)))
    assert len(memes.rated) == 1 and "уже на голосовании" in client.sent[-1][1]


def test_nominating_needs_text_and_the_chat_turned_on(tmp_path):
    quotes, client, _, memes = make(tmp_path)
    photo = message(2, "")
    assert run(quotes.on_message(message(3, "в фонд", reply=photo)))
    assert memes.rated == [] and "только текст" in client.sent[-1][1]
    (tmp_path / "off").mkdir()
    off, *_ = make(tmp_path / "off", on=False)
    assert not run(off.on_message(message(3, "в фонд", reply=message(2, "шутка"))))


@pytest.mark.parametrize("scores, gold", [([5, 4, 4], True), ([5, 5], False), ([5, 4, 2], False), ([5, 4, 3], True)])
def test_the_vote_decides(tmp_path, scores, gold):
    quotes, _, journal, memes = make(tmp_path)
    run(quotes.on_message(message(3, "в фонд", sender=PETYA, reply=message(2, "шутка"))))
    token = memes.rated[0][2]
    vote(journal, token, scores)
    quotes.judge(token)
    assert journal.is_gold(token) is gold
    assert len(journal.gold_quotes(CHAT)) == int(gold)


def test_gold_survives_the_vote_closing(tmp_path):
    quotes, client, journal, memes = make(tmp_path)
    joke = message(2, "шутка")
    client.messages[2] = joke
    run(quotes.on_message(message(3, "в фонд", sender=PETYA, reply=joke)))
    token = memes.rated[0][2]
    vote(journal, token, [2])
    run(quotes.add_gold(CHAT, 2))
    gold_ts = journal.gold_quotes(CHAT)[0]["gold_ts"]
    quotes.judge(token)  # the hour is up: one vote doesn't take it back out
    quotes.judge(token)  # a late click on the old card
    assert journal.is_gold(token) and journal.gold_quotes(CHAT)[0]["gold_ts"] == gold_ts


def test_a_vote_that_never_started_can_be_tried_again(tmp_path):
    quotes, client, journal, memes = make(tmp_path, rates=False)
    joke = message(2, "шутка")
    run(quotes.on_message(message(3, "в фонд", sender=PETYA, reply=joke)))
    assert "Не получилось" in client.sent[-1][1] and journal.quote_by_message(CHAT, 2) is None
    assert journal.meme_kind(memes.rated[0][2]) is None
    memes.rates = True
    run(quotes.on_message(message(4, "в фонд", sender=PETYA, reply=joke)))
    assert len(memes.rated) == 2 and journal.quote_by_message(CHAT, 2) is not None


def test_without_a_reply_it_is_the_message_above(tmp_path):
    quotes, client, journal, memes = make(tmp_path)
    card = message(9, "Оцени мем")
    card.via_bot_id = 1
    above = message(8, "шутка сверху", sender=PETYA)

    async def iter_messages(chat_id, limit, max_id):
        assert max_id == 10
        for m in (card, above):
            yield m

    client.iter_messages = iter_messages
    assert run(quotes.on_message(message(10, "в фонд!")))
    assert memes.rated[0][1] == 8 and journal.quote_by_message(CHAT, 8) is not None


def test_quotes_dont_count_as_memes(tmp_path):
    quotes, _, journal, memes = make(tmp_path)
    run(quotes.on_message(message(3, "в фонд", sender=PETYA, reply=message(2, "шутка"))))
    token = memes.rated[0][2]
    vote(journal, token, [5, 5, 5])
    quotes.judge(token)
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
    assert "ни одной цитаты" in quotes.pick(CHAT, "@nobody")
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
    assert "1 цитата" in client.sent[-1][1] and "Главные острословы" in client.sent[-1][1]


def test_format_fund_and_quote(tmp_path):
    _, _, journal, _ = make(tmp_path)
    assert "пуст" in format_fund([], [])
    for n in range(1, 8):
        add(journal, n, score=n / 2)
    fund = journal.gold_quotes(CHAT)
    text = format_fund(fund, journal.quote_authors(CHAT))
    assert text.index("№7") < text.index("№6") and "№1 «" not in text  # the best five
    assert "1. Вася — 7" in text
    assert "№3" in format_quote(fund[2], datetime.UTC) and "· ⭐ 1.5 · 👥 3" in format_quote(fund[2], datetime.UTC)


def test_gold_puts_it_in_right_away(tmp_path):
    quotes, client, _, _ = make(tmp_path)
    client.messages[5] = message(5, "лучшая шутка")
    assert run(quotes.add_gold(CHAT, 5)) == "Цитата №1 в золотом фонде"
    assert client.sent[-1][1] == "🏆 Цитата ушла в золотой фонд под №1" and client.sent[-1][2] == 5
    assert run(quotes.add_gold(CHAT, 5)) == "Это уже в золотом фонде"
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
