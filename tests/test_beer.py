import asyncio
from types import SimpleNamespace

from telethon import types

from bot import beer as beer_module
from bot import commands
from bot.beer import CAPTIONS, EDGE, NO, QUERIES, YES, BeerRoulette, normalize
from bot.store import Store

CHAT = 5


def gif(i):
    return types.Document(i, 1, b"", None, "video/mp4", 1, 2, [])


class FakeUserbot:
    def __init__(self, gifs=2, inline_fails=False, send_file_fails=False):
        self.gifs, self.inline_fails, self.send_file_fails = gifs, inline_fails, send_file_fails
        self.queries, self.files, self.texts = [], [], []

    async def inline_query(self, bot, query):
        if self.inline_fails:
            raise ValueError("no @gif")
        self.queries.append((bot, query))
        return (
            [SimpleNamespace(document=gif(i)) for i in range(self.gifs)]
            + [SimpleNamespace(document=None), SimpleNamespace(document=types.WebDocumentNoProxy("u", 1, "image/gif", []))]
        )

    async def send_file(self, chat_id, file, caption="", reply_to=None):
        if self.send_file_fails:
            raise ValueError("can't send")
        self.files.append((chat_id, file, caption, reply_to))
        return SimpleNamespace(id=100 + len(self.files))

    async def send_message(self, chat_id, text, reply_to=None):
        self.texts.append((chat_id, text, reply_to))
        return SimpleNamespace(id=200 + len(self.texts))


def make(tmp_path, on=True, **userbot):
    store = Store(tmp_path / "rules.json")
    if on:
        store.set_beer(CHAT, True, "Пиво")
    client = FakeUserbot(**userbot)
    return BeerRoulette(client, store), client


def send(roulette, text, msg_id=7):
    return asyncio.run(roulette.on_message(SimpleNamespace(chat_id=CHAT, id=msg_id, raw_text=text)))


def rig(monkeypatch, outcome):
    monkeypatch.setattr(beer_module, "throw", lambda: outcome)


def test_normalize():
    assert normalize("  Пивная   РУЛЕТКА!!! 🍺") == "пивная рулетка"
    assert normalize("/beer@panel_bot") == "/beer"
    assert normalize("Пить или не пить?") == "пить или не пить"


def test_only_where_turned_on(tmp_path):
    roulette, client = make(tmp_path, on=False)
    assert not send(roulette, "пивная рулетка")
    assert client.queries == client.files == client.texts == []


def test_other_text_is_not_the_roulette(tmp_path):
    roulette, client = make(tmp_path)
    assert not send(roulette, "кто за пивной рулеткой?")
    assert client.queries == []


def test_yes_is_a_beer_gif_with_the_verdict(tmp_path, monkeypatch):
    rig(monkeypatch, YES)
    roulette, client = make(tmp_path)
    assert send(roulette, "Пивная рулетка!")
    bot, query = client.queries[0]
    assert bot == "gif" and query in QUERIES[YES]
    chat_id, gif, caption, reply_to = client.files[0]
    assert (chat_id, reply_to) == (CHAT, 7) and gif.id in (0, 1) and caption in CAPTIONS[YES]
    assert roulette.is_own(SimpleNamespace(chat_id=CHAT, id=101))
    assert not roulette.is_own(SimpleNamespace(chat_id=CHAT, id=7))


def test_no_and_edge(tmp_path, monkeypatch):
    roulette, client = make(tmp_path)
    for outcome in (NO, EDGE):
        rig(monkeypatch, outcome)
        send(roulette, "/beer")
        assert client.queries[-1][1] in QUERIES[outcome]
        assert client.files[-1][2] in CAPTIONS[outcome]


def test_without_a_gif_the_verdict_is_text(tmp_path, monkeypatch):
    rig(monkeypatch, NO)
    for kwargs in ({"inline_fails": True}, {"gifs": 0}, {"send_file_fails": True}):
        roulette, client = make(tmp_path, **kwargs)
        assert send(roulette, "пивная рулетка")
        assert client.files == []
        assert client.texts[0][0] == CHAT and client.texts[0][1] in CAPTIONS[NO]


def test_gifs_dont_repeat_in_a_chat(tmp_path, monkeypatch):
    rig(monkeypatch, YES)
    roulette, client = make(tmp_path, gifs=3)
    for msg_id in range(3):
        send(roulette, "пивная рулетка", msg_id=msg_id)
    assert sorted(f[1].id for f in client.files) == [0, 1, 2]
    # Every query brings only seen ones: tries a few, then sends a seen one anyway.
    queries = len(client.queries)
    send(roulette, "пивная рулетка", msg_id=9)
    assert len(client.queries) - queries == beer_module.QUERY_TRIES
    assert client.files[-1][1].id in (0, 1, 2)


def test_queries_are_plenty():
    assert len(QUERIES[YES]) >= 15 and len(QUERIES[NO]) >= 15
    assert len(set(QUERIES[YES])) == len(QUERIES[YES]) and len(set(QUERIES[NO])) == len(QUERIES[NO])


def test_the_coin_is_fair_enough():
    outcomes = [beer_module.throw() for _ in range(2000)]
    assert 800 < outcomes.count(YES) < 1200 and 800 < outcomes.count(NO) < 1200


def test_beer_command_turns_it_on_and_off(tmp_path):
    store = Store(tmp_path / "rules.json")
    on = commands.execute(store, commands.parse(".beer"), CHAT, "Пиво")
    assert not on.is_error and CHAT in store.beer
    assert "Пивная рулетка: Пиво" in commands.format_rules(store, CHAT)
    commands.execute(store, commands.parse(".beer off"), CHAT, "Пиво")
    assert CHAT not in store.beer
    assert commands.execute(store, commands.parse(".beer"), None).is_error
