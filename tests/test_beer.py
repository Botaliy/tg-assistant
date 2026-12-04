import asyncio
from types import SimpleNamespace

from bot import beer as beer_module
from bot import commands
from bot.beer import BeerRoulette, format_tally, normalize
from bot.journal import Journal
from bot.store import Store
from tests.test_memes import OWNER, Click, FakeBot, FakeUserbot, Inline, labels

CHAT = 5


def text_message(text, chat_id=CHAT, msg_id=1):
    return SimpleNamespace(chat_id=chat_id, id=msg_id, raw_text=text)


def make(tmp_path, on=True):
    store = Store(tmp_path / "rules.json")
    if on:
        store.set_beer(CHAT, True, "Пиво")
    journal = Journal(tmp_path / "assistant.db")
    userbot, bot, notes = FakeUserbot(), FakeBot(), []

    async def notify(text):
        notes.append(text)

    roulette = BeerRoulette(userbot, store, journal, "panel_bot", notify)
    roulette.spin_seconds = 0
    roulette.setup_bot(bot, OWNER)
    return roulette, userbot, bot, journal, notes


def start(roulette, userbot, text="Пивная рулетка!"):
    assert asyncio.run(roulette.on_message(text_message(text)))
    return int(userbot.queries[-1][1].split()[1])


def click(bot, token, choice, sender_id, name="Петя"):
    event = Click(f"br:{token}:{choice}", sender_id, name)
    asyncio.run(bot.handlers[1](event))
    return event


def test_normalize():
    assert normalize("  Пивная   РУЛЕТКА!!! 🍺") == "пивная рулетка"
    assert normalize("/beer@panel_bot") == "/beer"
    assert normalize("Орёл или решка?") == "орёл или решка"


def test_only_where_turned_on(tmp_path):
    roulette, userbot, *_ = make(tmp_path, on=False)
    assert not asyncio.run(roulette.on_message(text_message("пивная рулетка")))
    assert userbot.queries == []


def test_other_text_is_not_the_roulette(tmp_path):
    roulette, userbot, *_ = make(tmp_path)
    assert not asyncio.run(roulette.on_message(text_message("кто за пивной рулеткой?")))
    assert userbot.queries == []


def test_start_sends_a_card_under_the_message_and_one_game_at_a_time(tmp_path):
    roulette, userbot, *_ = make(tmp_path)
    start(roulette, userbot)
    assert [(c, r) for c, _, r in userbot.clicks] == [(CHAT, 1)]
    assert roulette.is_own(SimpleNamespace(chat_id=CHAT, id=101))
    assert asyncio.run(roulette.on_message(text_message("пивная рулетка", msg_id=2)))
    assert len(userbot.clicks) == 1


def test_inline_card_only_for_the_owner(tmp_path):
    roulette, userbot, bot, *_ = make(tmp_path)
    token = start(roulette, userbot)
    stranger = Inline(f"beer {token}", sender_id=99)
    asyncio.run(bot.handlers[0](stranger))
    assert stranger.answers == []
    mine = Inline(f"beer {token}")
    asyncio.run(bot.handlers[0](mine))
    assert "Пивная рулетка" in mine.answers[0].text
    assert labels(mine.answers[0].buttons) == [["🦅 Орёл", "🪙 Решка"], ["🎲 Бросить монетку"]]


def test_picks_switch_and_undo(tmp_path):
    roulette, userbot, bot, *_ = make(tmp_path)
    token = start(roulette, userbot)
    assert click(bot, token, "h", 11, "Вася").toast == "Ты за: 🦅 Орёл"
    click(bot, token, "t", 11, "Вася")
    assert "🪙 Решка: Вася" in bot.edits[-1][1]
    assert click(bot, token, "t", 11, "Вася").toast == "Ставка снята"
    assert "🪙 Решка: —" in bot.edits[-1][1]


def test_throw_needs_both_sides_and_a_player(tmp_path):
    roulette, userbot, bot, *_ = make(tmp_path)
    token = start(roulette, userbot)
    assert click(bot, token, "x", 11).toast == "Сначала выбери сторону"
    click(bot, token, "h", 11, "Вася")
    click(bot, token, "h", 12, "Коля")
    assert click(bot, token, "x", 11).toast == "Нужен хотя бы один игрок на каждую сторону"


def test_losers_buy_and_the_tally_counts(tmp_path, monkeypatch):
    roulette, userbot, bot, journal, _ = make(tmp_path)
    monkeypatch.setattr(beer_module.secrets, "randbelow", lambda n: 1)
    monkeypatch.setattr(beer_module.secrets, "choice", lambda options: "h")
    for _ in range(2):
        token = start(roulette, userbot)
        click(bot, token, "h", 11, "Вася")
        click(bot, token, "t", 12, "Коля")
        click(bot, token, "x", 12)
    final = bot.edits[-1]
    assert final[2] is None
    assert "Выпал орёл" in final[1] and "Угадали: Вася" in final[1]
    assert "Проставляются: Коля (всего 2 🍺)" in final[1]
    assert journal.beer_tally(CHAT) == [("Коля", 2)]
    assert click(bot, token, "h", 13).toast.startswith("Эта игра закончилась")
    assert asyncio.run(roulette.on_message(text_message("Пивной счёт")))
    assert userbot.sent[-1] == (CHAT, format_tally([("Коля", 2)]))


def test_edge_everybody_buys(tmp_path, monkeypatch):
    roulette, userbot, bot, journal, _ = make(tmp_path)
    monkeypatch.setattr(beer_module.secrets, "randbelow", lambda n: 0)
    token = start(roulette, userbot)
    click(bot, token, "h", 11, "Вася")
    click(bot, token, "t", 12, "Коля")
    click(bot, token, "x", 11)
    assert "на ребро" in bot.edits[-1][1]
    assert sorted(journal.beer_tally(CHAT)) == [("Вася", 1), ("Коля", 1)]


def test_beer_command_turns_it_on_and_off(tmp_path):
    store = Store(tmp_path / "rules.json")
    on = commands.execute(store, commands.parse(".beer"), CHAT, "Пиво")
    assert not on.is_error and CHAT in store.beer
    assert "Пивная рулетка: Пиво" in commands.format_rules(store, CHAT)
    commands.execute(store, commands.parse(".beer off"), CHAT, "Пиво")
    assert CHAT not in store.beer
    assert commands.execute(store, commands.parse(".beer"), None).is_error
