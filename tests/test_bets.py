import asyncio
import time
from types import SimpleNamespace

import pytest
from telethon import types

from bot.bets import (
    BY_NUMBER,
    CREATE,
    Bets,
    format_card,
    format_open,
    format_prophets,
    parse_bet,
    said_of,
    week_awards,
)
from bot.fun import Writer
from bot.journal import Journal
from bot.store import Store

CHAT, OTHER = 5, 6
ME, VASYA, PETYA, TIMA = 1, 11, 22, 33

PEOPLE = {
    ME: types.User(id=ME, first_name="Виталий"), VASYA: types.User(id=VASYA, first_name="Вася"),
    PETYA: types.User(id=PETYA, first_name="Петя"), TIMA: types.User(id=TIMA, first_name="Тимофей"),
    99: types.User(id=99, first_name="Бот", bot=True),
}


def message(msg_id, text, sender=VASYA, reply_to=None, chat=CHAT, fwd=None):
    async def get_sender():
        return PEOPLE[sender]

    return SimpleNamespace(
        chat_id=chat, id=msg_id, raw_text=text, sender_id=sender, reply_to_msg_id=reply_to,
        out=sender == ME, fwd_from=fwd, get_sender=get_sender,
    )


class FakeUserbot:
    def __init__(self, fail=False):
        self.sent, self.edits, self.fail = [], [], fail

    async def send_message(self, chat_id, text, reply_to=None, parse_mode=None, link_preview=True):
        if self.fail:
            raise ValueError("no")
        self.sent.append((text, reply_to))
        return SimpleNamespace(id=100 + len(self.sent))

    async def edit_message(self, chat_id, msg, text, parse_mode=None):
        self.edits.append((msg, text))


class FakeApi:
    def __init__(self, text="КФ: 1.20 / 4.00\nАналитики конторы не сомневаются."):
        self.text, self.requests, self.messages = text, [], self

    async def create(self, **kwargs):
        self.requests.append(kwargs)
        return SimpleNamespace(
            stop_reason="end_turn", content=[SimpleNamespace(type="text", text=self.text)],
            usage=SimpleNamespace(input_tokens=100, output_tokens=40),
        )


def make(tmp_path, api=None, on=True, fail=False):
    store = Store(tmp_path / "rules.json")
    if on:
        store.set_fun(CHAT, True, "Друзья")
        store.set_fun(OTHER, True, "Другие")
    journal = Journal(tmp_path / "assistant.db")
    client = FakeUserbot(fail)
    bets = Bets(client, store, journal, Writer(api, "claude-haiku-5-5", journal, "bet", 50))
    bets.edit_pause = 0
    return bets, client, journal


async def settle(bets):
    while bets._tasks:
        await asyncio.gather(*list(bets._tasks), return_exceptions=True)
        await asyncio.sleep(0)  # done callbacks run on the next loop turn


def run(bets, *messages):
    async def scenario():
        results = []
        for m in messages:
            results.append(await bets.on_message(m))
            await settle(bets)
        return results

    return asyncio.run(scenario())


@pytest.mark.parametrize("text, bet, stake", [
    ("Ставка: Тимофей нахуярится на выхах", "Тимофей нахуярится на выхах", ""),
    ("ставка, что Петя опоздает", "Петя опоздает", ""),
    ("ставлю, что Петя опоздает", "Петя опоздает", ""),
    ("ставлю на то, что Петя опоздает", "Петя опоздает", ""),
    ("делаю ставку что Петя опоздает", "Петя опоздает", ""),
    ("Бьюсь об заклад, что Петя опоздает", "Петя опоздает", ""),
    ("спорим, что Петя опоздает", "Петя опоздает", ""),
    ("ставлю сотку, что Петя опоздает", "Петя опоздает", "сотку"),
    ("ставлю 100 рублей на то, что Петя опоздает", "Петя опоздает", "100 рублей"),
    ("спорим на пиво, что Петя опоздает", "Петя опоздает", "пиво"),
    ("ставлю что угодно, что он не придёт", "он не придёт", "что угодно"),
])
def test_bets_are_recognized(text, bet, stake):
    assert parse_bet(text) == (bet, stake)


@pytest.mark.parametrize("text", [
    "ставлю лайк", "спорим?", "спорим, не придёт", "ставка сыграла", "вот моя ставка: Петя опоздает",
    "ставка: да", "ставлю что-то не то", "ставка 7 сбылась",
    "ставлю чайник и думаю что делать", "Ставлю лайк за то что пришёл", "ставлю винду заново, что посоветуете",
    "ставлю будильник на 7 что бы не проспать", "ставлю что нибудь лёгкое",
])
def test_not_bets(text):
    assert parse_bet(text) is None


def test_said_of():
    assert [said_of(t) for t in ("+", "-", "За!", "не верю", "Сбылось!", "не сбылось", "мимо", "✅", "отмена",
                                 "ставки сделаны", "ахаха", "+1", "👍🏻", "✅✅", "ну сбылось", "мимо, я же говорил",
                                 "не знаю", "сбылось же")] == [
        "yes", "no", "yes", "no", "won", "lost", "lost", "won", "cancel", "lock", None, "yes", "yes", "won", "won",
        "lost", None, "won"]


def test_the_line_from_claude():
    from bot.bets import parse_line

    assert parse_line("КФ: 1.15 / 5.50\nАналитики не сомневаются.") == ((1.15, 5.5), "Аналитики не сомневаются.")
    assert parse_line("**Кф 1,05 / 12**\nФраза") == ((1.05, 12.0), "Фраза")
    assert parse_line("КФ: 1.00 / 900\nСправка") == ((1.01, 50.0), "Справка")
    assert parse_line("КФ: 1.15 / 5.50 — Аналитики считают.") == ((1.15, 5.5), "Аналитики считают.")
    assert parse_line("1. КФ: 1.15 к 5.50 (сбудется / не сбудется)\nСправка")[0] == (1.15, 5.5)
    assert parse_line("Коэффициенты: 1,15 — 5,50\nСправка") == ((1.15, 5.5), "Справка")
    assert parse_line("Линия: 1.15 ~ 5.50\nСправка") == (None, "Справка")  # unread: not on the card
    yes, no = parse_line("КФ: 8 / 12")[0]  # no margin: fitted
    assert yes < no and 1.0 < 1 / yes + 1 / no < 1.15
    assert parse_line("Просто фраза без линии.") == (None, "Просто фраза без линии.")
    assert parse_line(None) == (None, "")


def test_a_bet_gets_a_card(tmp_path):
    api = FakeApi()
    bets, client, journal = make(tmp_path, api)
    assert run(bets, message(1, "ставлю сотку, что Тимофей нахуярится на выхах")) == [True]
    card, reply_to = client.sent[-1]
    assert reply_to == 1 and card.startswith("🎰 БК «Свои люди» · Ставка №1")
    assert "«Тимофей нахуярится на выхах»" in card and "На кону: сотку" in card
    assert "✅ Сбудется · кф 1.20 · Вася" in card and "❌ Не сбудется · кф 4.00 · пока никого — кто рискнёт?" in card and "📋 Аналитики конторы не сомневаются." in card
    assert "<bet>" in api.requests[0]["messages"][0]["content"]
    bet = journal.bet_by_number(CHAT, 1)
    assert bet.card_id == 101 and journal.bet_by_message(CHAT, 1).id == bet.id
    # Numbers go per chat.
    run(bets, message(2, "ставка: Петя опоздает"), message(3, "ставка: Петя опоздает", chat=OTHER))
    assert journal.bet_by_number(CHAT, 2) and journal.bet_by_number(OTHER, 1)


def test_without_claude_a_canned_remark(tmp_path):
    bets, client, _ = make(tmp_path)
    run(bets, message(1, "ставка: Петя опоздает"))
    assert "📋 " in client.sent[-1][0]


def test_fun_off_or_forwarded(tmp_path):
    bets, client, _ = make(tmp_path, on=False)
    assert run(bets, message(1, "ставка: Петя опоздает")) == [False]
    (tmp_path / "on").mkdir()
    bets, client, _ = make(tmp_path / "on")
    assert run(bets, message(1, "ставка: Петя опоздает", fwd=object())) == [False]
    assert client.sent == []


def test_a_failed_card_drops_the_bet(tmp_path):
    bets, _, journal = make(tmp_path, fail=True)
    run(bets, message(1, "ставка: Петя опоздает"))
    assert journal.bet_by_number(CHAT, 1) is None


def test_votes_edit_the_card_once(tmp_path):
    bets, client, _journal = make(tmp_path)
    run(bets, message(1, "ставка: Тимофей напьётся"))

    async def scenario():
        bets.edit_pause = 0.01
        assert await bets.on_message(message(2, "+", sender=PETYA, reply_to=101))
        assert await bets.on_message(message(3, "против", sender=TIMA, reply_to=1))  # to the bet itself
        await settle(bets)

    asyncio.run(scenario())
    assert len(client.edits) == 1
    msg, card = client.edits[0]
    assert msg == 101 and "✅ Сбудется · кф 1.90 · Вася, Петя" in card and "❌ Не сбудется · кф 1.90 · Тимофей" in card
    # The same vote again changes nothing; a new mind does.
    assert run(bets, message(4, "минус", sender=TIMA, reply_to=101)) == [True]
    assert len(client.edits) == 1
    run(bets, message(5, "верю", sender=TIMA, reply_to=101))
    assert "Не сбудется · кф 1.90 · пока никого" in client.edits[-1][1] and "Приём ставок открыт" in client.edits[-1][1]
    # "да" not as a reply isn't a vote; chatter under the card isn't either.
    assert run(bets, message(6, "да", sender=PETYA), message(7, "ахаха", sender=PETYA, reply_to=101)) == [False, False]


def test_the_author_settles_and_prophets_score(tmp_path):
    api = FakeApi("Контора поздравляет.")
    bets, client, journal = make(tmp_path, api)
    run(
        bets, message(1, "ставка: Тимофей напьётся"),
        message(2, "за", sender=PETYA, reply_to=101), message(3, "против", sender=TIMA, reply_to=101),
        message(4, "сбылось", sender=TIMA, reply_to=101),  # not his to judge
    )
    assert "решает Вася" in client.sent[-1][0] and journal.get_bet(1).status == "open"
    run(bets, message(5, "Сбылось!", reply_to=101))
    result, reply_to = client.sent[-1]
    assert reply_to == 101 and result.startswith("✅ Ставка №1 СЫГРАЛА")
    assert "🤑 Угадали (кф 1.90, +0.90): Вася, Петя" in result and "🤡 Мимо (−1.00): Тимофей" in result and "Контора поздравляет." in result
    assert "Исход: сбылось" in api.requests[-1]["messages"][0]["content"]
    assert client.edits[-1][1].startswith("🎰 ✅ СЫГРАЛА")
    assert journal.bet_prophets(CHAT) == [(VASYA, "Вася", 1, 0, 0.9), (PETYA, "Петя", 1, 0, 0.9), (TIMA, "Тимофей", 0, 1, -1.0)]
    # Votes after the verdict.
    run(bets, message(6, "за", sender=TIMA, reply_to=101))
    assert "Касса закрыта, Тимофей" in client.sent[-1][0]
    # The same verdict again; then an appeal by me turns it over.
    run(bets, message(7, "сбылось", reply_to=101))
    assert "уже рассчитана" in client.sent[-1][0]
    run(bets, message(8, "ставка 1 не сбылась", sender=ME))
    assert client.sent[-1][0].startswith("⚖️ Апелляция удовлетворена")
    assert journal.get_bet(1).status == "lost"
    assert journal.bet_prophets(CHAT)[0] == (TIMA, "Тимофей", 1, 0, 0.9)


def test_by_number(tmp_path):
    bets, client, journal = make(tmp_path)
    run(bets, message(1, "ставка: Петя опоздает"))
    run(bets, message(2, "ставка №1"))
    assert client.sent[-1][1] == 2 and journal.get_bet(1).card_id == 102
    assert journal.bet_by_message(CHAT, 101).id == 1  # the old card still counts
    run(bets, message(3, "ставка 99"))
    assert "№99 в конторе не числится" in client.sent[-1][0]
    run(bets, message(4, "ставка 1 за", sender=PETYA))
    assert [v[1] for v in journal.bet_votes(1)] == ["Вася", "Петя"]
    assert run(bets, message(5, "ставка 100 процентов будет дождь")) == [False]


def test_lock_and_cancel(tmp_path):
    bets, client, journal = make(tmp_path)
    run(bets, message(1, "ставка: Петя опоздает"), message(2, "ставки сделаны", reply_to=101))
    assert journal.get_bet(1).locked
    run(bets, message(3, "за", sender=PETYA, reply_to=101))
    assert "Касса закрыта" in client.sent[-1][0]
    run(bets, message(4, "отмена", sender=PETYA, reply_to=101))
    assert "решает Вася" in client.sent[-1][0]
    run(bets, message(5, "отмена", reply_to=101))
    assert journal.get_bet(1).status == "cancelled" and "снята" in client.sent[-1][0]
    run(bets, message(6, "сбылось", reply_to=101))
    assert "судить нечего" in client.sent[-1][0]
    assert journal.bet_prophets(CHAT) == []


def test_two_verdicts_at_once_settle_once(tmp_path):
    bets, client, _journal = make(tmp_path)
    run(bets, message(1, "ставка: Петя опоздает"))

    async def scenario():
        await asyncio.gather(
            bets.on_message(message(2, "сбылось", reply_to=101)),
            bets.on_message(message(3, "сбылось", sender=ME, reply_to=101)),
        )
        await settle(bets)

    asyncio.run(scenario())
    assert sum(text.startswith("✅ Ставка №1") for text, _ in client.sent) == 1


def test_an_old_card_is_reissued(tmp_path):
    bets, client, journal = make(tmp_path)
    run(bets, message(1, "ставка: Петя опоздает"))
    journal.set_bet_card(1, 101, time.time() - 50 * 3600)
    run(bets, message(2, "за", sender=PETYA, reply_to=101))
    assert client.edits == [] and client.sent[-1][0].startswith("🧾 Купон №1 перевыпущен")
    assert journal.get_bet(1).card_id == 103 and journal.bet_by_message(CHAT, 101).id == 1


def test_a_restart_keeps_bets(tmp_path):
    bets, _, _ = make(tmp_path)
    run(bets, message(1, "ставка: Петя опоздает"))
    again, client2, _ = make(tmp_path)
    run(again, message(2, "против", sender=PETYA, reply_to=101), message(3, "мимо", reply_to=101))
    assert again.journal.get_bet(1).status == "lost" and client2.sent[-1][0].startswith("❌ Ставка №1 НЕ СЫГРАЛА")


def test_lists_and_tables(tmp_path):
    bets, client, journal = make(tmp_path)
    run(bets, message(1, "ставки"), message(2, "пророки"))
    assert "Открытых ставок нет" in client.sent[0][0] and "Пророки пока в тени" in client.sent[1][0]
    run(bets, message(3, "ставка: Петя опоздает"), message(4, "ставки"))
    assert "№1 «Петя опоздает» — Вася · кф 1.90 / 1.90 · 1:0" in client.sent[-1][0]
    old = journal.add_bet(CHAT, VASYA, "Вася", "старая", "", 50, ts=time.time() - 20 * 86400)
    journal.lock_bet(old.id)
    text = format_open(journal.open_bets(CHAT), time.time())
    assert "🔒 🕸 висит 20 дней" in text
    rows = [(1, "Петя", 3, 1, 4.5), (2, "Вася", 0, 2, 0.0)]
    assert "1. Петя — +4.50 · угадал 3 из 4 (75%)" in format_prophets(rows)


def test_own_texts_are_not_bets():
    bet = SimpleNamespace(
        id=1, number=7, author_id=1, author="Вася", text="x", stake="", remark="r", status="open", locked=False,
        odds=(1.9, 1.9),
    )
    card = format_card(bet, [(1, "Вася", True, None)])
    assert CREATE.match(card) is None and BY_NUMBER.match(card) is None


def test_week_awards(tmp_path):
    journal = Journal(tmp_path / "assistant.db")
    now = time.time()
    for n in range(2):
        bet = journal.add_bet(CHAT, VASYA, "Вася", f"ставка {n}", "", n)
        journal.vote_bet(bet.id, PETYA, "Петя", False)
        journal.close_bet(bet.id, "won", "Вася")
    awards = week_awards(journal, CHAT, now - 10)
    assert awards == [
        "🔮 Пророк недели: Вася — угадал 2 из 2, +1.80", "🤡 Анти-пророк недели: Петя — мимо 2 раза, −2.00",
        "🎰 Ставок за неделю: 2, ждут расчёта: 0",
    ]
    assert week_awards(journal, CHAT, now + 10) == []


def test_answers_to_the_verdict_count_and_my_verdict_stands(tmp_path):
    bets, client, journal = make(tmp_path)
    run(bets, message(1, "ставка: Петя опоздает"), message(2, "против", sender=PETYA, reply_to=101))
    run(bets, message(3, "ставка 1 сбылась", sender=ME))
    verdict_id = 100 + len(client.sent)
    assert journal.bet_by_message(CHAT, verdict_id).id == 1
    assert run(bets, message(4, "не сбылось", reply_to=verdict_id)) == [True]
    assert "Обжалованию не подлежит" in client.sent[-1][0] and journal.get_bet(1).status == "won"
    run(bets, message(5, "не сбылось", sender=ME, reply_to=verdict_id))
    assert journal.get_bet(1).status == "lost"


def test_a_bet_without_a_rival_scores_nothing(tmp_path):
    bets, client, journal = make(tmp_path, FakeApi("КФ: 8 / 1.1\nСправка."))
    run(bets, message(1, "ставка: съем 50 пельменей"), message(2, "сбылось", reply_to=101))
    assert "спорить было не с кем, очков нет" in client.sent[-1][0] and journal.bet_prophets(CHAT) == []


def test_the_line_pays(tmp_path):
    bets, client, journal = make(tmp_path, FakeApi("КФ: 1.05 / 12\nСолнце восходит по графику."))
    run(bets, message(1, "ставка: солнце взойдёт"), message(2, "против", sender=PETYA, reply_to=101),
        message(3, "не сбылось", reply_to=101))
    assert "Угадали (кф 12.00, +11.00): Петя" in client.sent[-1][0] and "Мимо (−1.00): Вася" in client.sent[-1][0]
    assert journal.bet_prophets(CHAT) == [(PETYA, "Петя", 1, 0, 11.0), (VASYA, "Вася", 0, 1, -1.0)]
    assert format_prophets([(1, "Тима", 0, 0, 0.0)]) == "🔮 Пророки конторы"  # old points: no crash


def test_a_vote_while_the_card_is_written(tmp_path):
    class SlowApi(FakeApi):
        async def create(self, **kwargs):
            await asyncio.sleep(0.05)
            return await super().create(**kwargs)

    bets, client, _journal = make(tmp_path, SlowApi())

    async def scenario():
        creating = asyncio.ensure_future(bets.on_message(message(1, "ставка: Петя опоздает")))
        await asyncio.sleep(0.01)
        await bets.on_message(message(2, "против", sender=PETYA, reply_to=1))
        await creating
        await settle(bets)

    asyncio.run(scenario())
    receipt, card = client.sent
    assert "Петя — «не сбудется» по линии, которую контора вот-вот объявит" in receipt[0]
    assert card[0].startswith("🎰") and "❌ Не сбудется · кф 4.00 · Петя" in card[0]


def test_a_failed_edit_reissues_the_card(tmp_path):
    bets, client, journal = make(tmp_path)
    run(bets, message(1, "ставка: Петя опоздает"))

    async def refuse(chat_id, msg, text, parse_mode=None):
        raise ValueError("deleted")

    client.edit_message = refuse
    run(bets, message(2, "против", sender=PETYA, reply_to=1))
    assert client.sent[-1][0].startswith("🧾 Купон №1 перевыпущен") and journal.get_bet(1).card_id == 103


def test_a_card_lost_to_a_restart_comes_out(tmp_path):
    bets, client, journal = make(tmp_path)
    journal.add_bet(CHAT, VASYA, "Вася", "Петя опоздает", "", 1)
    run(bets, message(2, "против", sender=PETYA, reply_to=1))
    assert client.sent[-1][0].startswith("🎰") and journal.get_bet(1).card_id == 102


def test_a_huge_number_is_not_a_bet_number(tmp_path):
    bets, _, _ = make(tmp_path)
    assert run(bets, message(1, "ставка 99999999999999999999999")) == [False]


def test_a_long_remark_is_cut_at_a_sentence():
    from bot.bets import trim_remark

    text = "Первая фраза. " * 30
    cut = trim_remark(text, 60)
    assert cut.endswith("фраза.") and len(cut) <= 60


def test_a_vote_gets_a_receipt(tmp_path):
    bets, client, journal = make(tmp_path, FakeApi("КФ: 1.10 / 7.00\nСправка."))
    run(bets, message(1, "ставка: Тимофей напьётся"), message(2, "я за", sender=PETYA, reply_to=101))
    assert client.sent[-1] == ("🧾 Ставка принята: Петя — «сбудется» по 1.10 (№1). Контора благодарит за доверие", 2)
    run(bets, message(3, "против", sender=PETYA, reply_to=101))
    assert client.sent[-1][0] == "🧾 Ставка изменена: Петя переобулся — теперь «не сбудется» по 7.00 (№1)"
    run(bets, message(4, "за", reply_to=101))  # the author is in already
    assert "уже в кассе" in client.sent[-1][0]
    # Answering the receipt counts as answering the bet.
    run(bets, message(5, "за", sender=TIMA, reply_to=102))
    assert [v[1] for v in journal.bet_votes(1)] == ["Вася", "Петя", "Тимофей"]
