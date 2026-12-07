import asyncio
import time
import json
from types import SimpleNamespace

from telethon import types

from bot.duel import Duels, format_table, week_awards
from bot.fun import Writer
from bot.journal import Journal
from bot.store import Store

CHAT = 5
VASYA, PETYA = 11, 22


def user(user_id, name, bot=False):
    return types.User(id=user_id, first_name=name, bot=bot)


PEOPLE = {VASYA: user(VASYA, "Вася"), PETYA: user(PETYA, "Петя"), 99: user(99, "Бот", bot=True)}


def message(msg_id, text, sender=VASYA, reply_to=None, media=None):
    async def get_sender():
        return PEOPLE[sender]

    async def get_reply_message():
        return message(reply_to, "", sender=PETYA) if reply_to else None

    return SimpleNamespace(
        chat_id=CHAT, id=msg_id, raw_text=text, sender_id=sender, is_reply=reply_to is not None,
        get_sender=get_sender, get_reply_message=get_reply_message, media=media,
    )


class FakeUserbot:
    def __init__(self, rolls=()):
        self.rolls = list(rolls)
        self.sent, self.edits, self.dice = [], [], []

    async def get_input_entity(self, target):
        return target

    async def get_entity(self, username):
        found = {"@petya": PETYA, "@bot": 99}.get(username)
        if found is None:
            raise ValueError("no such user")
        return PEOPLE[found]

    async def send_message(self, chat_id, text, reply_to=None, parse_mode=None, link_preview=True):
        self.sent.append(text)
        return SimpleNamespace(id=100 + len(self.sent))

    async def edit_message(self, chat_id, msg, text, parse_mode=None):
        self.edits.append(text)

    async def send_file(self, chat_id, file):
        value = self.rolls.pop(0)
        self.dice.append(value)
        return SimpleNamespace(id=900 + len(self.dice), media=types.MessageMediaDice(value, "🎲"))


class FakeApi:
    def __init__(self, text="Вася сразил Петю воблой.\n🏷 Петя до полуночи — «Вобла»"):
        self.text, self.requests, self.messages = text, [], self

    async def create(self, **kwargs):
        self.requests.append(kwargs)
        return SimpleNamespace(
            stop_reason="end_turn", content=[SimpleNamespace(type="text", text=self.text)],
            usage=SimpleNamespace(input_tokens=200, output_tokens=80),
        )


def make(tmp_path, rolls=(), api=None, on=True):
    store = Store(tmp_path / "rules.json")
    if on:
        store.set_fun(CHAT, True, "Друзья")
    journal = Journal(tmp_path / "assistant.db")
    client = FakeUserbot(rolls)
    duels = Duels(client, store, journal, Writer(api, "claude-haiku-5-5", journal, "duel", 50))
    duels.pause = duels.dice_seconds = duels.lookup_seconds = duels.restart_grace = 0
    return duels, client, journal


async def settle(duels):
    while duels._tasks:
        await asyncio.gather(*list(duels._tasks), return_exceptions=True)


def test_a_duel_is_fought_with_dice(tmp_path):
    api = FakeApi()
    duels, client, journal = make(tmp_path, rolls=[2, 5], api=api)

    async def scenario():
        assert await duels.on_message(message(1, "Дуэль @petya!"))
        assert "Вася бросает перчатку: дуэль на" in client.sent[-1] and 'href="tg://user?id=22"' in client.sent[-1]
        assert not await duels.on_message(message(2, "принимаю", sender=VASYA))  # not his to accept
        assert await duels.on_message(message(3, "Принимаю!", sender=PETYA))
        await settle(duels)

    asyncio.run(scenario())
    assert client.edits[-1].endswith("💥 Огонь!") and client.dice == [2, 5]
    assert client.sent[-1].startswith("🏆 Вася сразил Петю")
    assert "Победил: Петя" in api.requests[0]["messages"][0]["content"]
    rows = journal.duel_table(CHAT)
    assert rows[0][:4] == (PETYA, "Петя", 1, 0) and rows[1][:4] == (VASYA, "Вася", 0, 1)
    assert duels.pending == {} and duels.fighting == set()


def test_ties_rethrow_and_three_are_a_draw(tmp_path):
    duels, client, journal = make(tmp_path, rolls=[3, 3, 4, 4, 1, 1])

    async def scenario():
        await duels.on_message(message(1, "дуэль", reply_to=7))  # a reply: to Petya
        await duels.on_message(message(2, "", sender=PETYA, media=types.MessageMediaDice(6, "🎲")))  # a 🎲 accepts
        await settle(duels)

    asyncio.run(scenario())
    assert client.sent.count("😵 Оба мимо! Перезаряжаем…") == 3 and "ничья" in client.sent[-1]
    assert [r[2:4] for r in journal.duel_table(CHAT)] == [(0, 0), (0, 0)]


def test_without_claude_the_verdict_is_plain(tmp_path):
    duels, client, _ = make(tmp_path, rolls=[6, 1])

    async def scenario():
        await duels.on_message(message(1, "на дуэль @petya"))
        assert not await duels.on_message(message(2, "го", sender=PETYA))  # "го" to someone else
        answer = message(3, "го", sender=PETYA)
        answer.reply_to_msg_id = 101  # the challenge
        assert await duels.on_message(answer)
        await settle(duels)

    asyncio.run(scenario())
    assert client.sent[-1].startswith("🏆 Вася — победитель, Петя повержен (6:1).\n🏷 Петя до полуночи — «")


def test_silence_and_refusal_are_cowardice(tmp_path):
    duels, client, journal = make(tmp_path)
    duels.answer_seconds = 0

    async def silence():
        await duels.on_message(message(1, "дуэль @petya"))
        await settle(duels)

    asyncio.run(silence())
    assert "Петя не явился на дуэль" in client.sent[-1]
    duels.answer_seconds = 600

    async def refusal():
        await duels.on_message(message(2, "дуэль @petya"))
        assert await duels.on_message(message(3, "отказываюсь", sender=PETYA))
        await settle(duels)

    asyncio.run(refusal())
    assert "Петя отказался от дуэли" in client.sent[-1]
    assert journal.duel_table(CHAT)[1][2:] == (0, 2, 2)
    assert "🐔 Трус недели: Петя — сбежал 2 раза" in week_awards(journal, CHAT, 0)


def test_cancel_and_one_duel_at_a_time(tmp_path):
    duels, client, journal = make(tmp_path)

    async def scenario():
        await duels.on_message(message(1, "дуэль @petya"))
        await duels.on_message(message(2, "дуэль @petya"))
        assert "уже идёт дуэль" in client.sent[-1]
        assert await duels.on_message(message(3, "отмена"))
        await settle(duels)

    asyncio.run(scenario())
    assert "отозван" in client.sent[-1] and duels.pending == {} and journal.duel_table(CHAT) == []


def test_who_can_be_challenged(tmp_path):
    duels, client, _ = make(tmp_path)

    async def scenario():
        await duels.on_message(message(1, "дуэль"))
        assert "Кого вызываешь" in client.sent[-1]
        await duels.on_message(message(2, "дуэль @nobody"))
        assert "Кого вызываешь" in client.sent[-1]
        await duels.on_message(message(3, "дуэль @bot"))
        assert "Боты" in client.sent[-1]
        await duels.on_message(message(4, "дуэль @petya", sender=PETYA))
        assert "самим собой" in client.sent[-1]
        assert not await duels.on_message(message(5, "дуэль была эпичная"))

    asyncio.run(scenario())
    assert duels.pending == {}


def test_usernames_are_looked_up_once_in_a_while(tmp_path):
    duels, client, _ = make(tmp_path)
    duels.lookup_seconds = 60

    async def scenario():
        await duels.on_message(message(1, "дуэль @nobody"))
        assert await duels.on_message(message(2, "дуэль @nobody2"))  # quietly ignored
        assert len(client.sent) == 1

    asyncio.run(scenario())


def test_only_where_turned_on(tmp_path):
    duels, client, _ = make(tmp_path, on=False)
    assert not asyncio.run(duels.on_message(message(1, "дуэль @petya")))
    assert client.sent == []


def test_table(tmp_path):
    duels, client, journal = make(tmp_path)
    assert "ещё не было" in format_table([])
    journal.add_duel(CHAT, VASYA, "Вася", PETYA, "Петя", VASYA, "shot", ts=1)
    journal.add_duel(CHAT, PETYA, "Петя", VASYA, "Вася", VASYA, "shot", ts=2)
    journal.add_duel(CHAT, VASYA, "Вася", PETYA, "Петя", VASYA, "coward", ts=3)
    assert journal.duel_streak(CHAT, VASYA) == 3 and journal.duel_streak(CHAT, PETYA) == 0
    assert asyncio.run(duels.on_message(message(1, "Дуэли")))
    assert "1. Вася — 🏆 3 · ☠️ 0" in client.sent[-1] and "2. Петя — 🏆 0 · ☠️ 3 · 🐔 1" in client.sent[-1]
    assert "🔫 Дуэлянт недели: Вася — 3 победы" in week_awards(journal, CHAT, 0)
    json.dumps(journal.duel_table(CHAT))  # plain values


def test_a_challenge_survives_a_restart(tmp_path):
    duels, client, journal = make(tmp_path)

    async def before():
        await duels.on_message(message(1, "дуэль @petya"))
        for task in list(duels._tasks):
            task.cancel()  # the bot goes down
        await asyncio.gather(*list(duels._tasks), return_exceptions=True)

    asyncio.run(before())
    assert len(journal.pending_duels()) == 1

    # Back up with the challenge's time already out: the verdict comes now.
    duels, client, journal = make(tmp_path)
    duels.answer_seconds = 0

    async def after():
        duels.restore()
        await settle(duels)

    asyncio.run(after())
    assert "Петя не явился на дуэль" in client.sent[-1] and journal.pending_duels() == []
    assert journal.duel_table(CHAT)[1][2:] == (0, 1, 1)


def test_a_restored_challenge_can_be_accepted_and_a_stale_one_is_forgotten(tmp_path):
    duels, client, journal = make(tmp_path, rolls=[5, 2])
    journal.save_pending_duel(CHAT, VASYA, "Вася", PETYA, "Петя", "на воблах", 7, time.time())
    journal.save_pending_duel(CHAT + 1, VASYA, "Вася", PETYA, "Петя", "на воблах", 8, 0)

    async def scenario():
        duels.restore()
        assert list(duels.pending) == [CHAT]
        assert await duels.on_message(message(9, "принимаю", sender=PETYA))
        await settle(duels)

    asyncio.run(scenario())
    assert journal.pending_duels() == [] and client.dice == [5, 2]
