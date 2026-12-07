import asyncio
import json
from types import SimpleNamespace

from telethon import types

from bot import coin as coin_module
from bot import commands
from bot.coin import (
    BEER_FLAVOR,
    BEER_QUESTION,
    EDGE,
    NO,
    PLAIN,
    YES,
    Coin,
    normalize,
    options,
    parse,
)
from bot.journal import Journal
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

    async def send_file(self, chat_id, file, caption="", reply_to=None, parse_mode=None):
        if self.send_file_fails:
            raise ValueError("can't send")
        self.files.append((chat_id, file, caption, reply_to))
        return SimpleNamespace(id=100 + len(self.files))

    async def send_message(self, chat_id, text, reply_to=None, parse_mode=None):
        self.texts.append((chat_id, text, reply_to))
        return SimpleNamespace(id=200 + len(self.texts))


class FakeApi:
    """Claude: answers with the given JSON."""

    def __init__(self, answer=None, stop_reason="end_turn"):
        self.answer = answer if answer is not None else {
            "yes_caption": "Да — собирайся, работа ждёт", "no_caption": "Нет — работа подождёт 🛋",
            "yes_gifs": ["go to work", "office", " "], "no_gifs": ["stay home", "couch", "nope", "extra"],
        }
        self.stop_reason = stop_reason
        self.requests = []
        self.messages = self

    async def create(self, **kwargs):
        self.requests.append(kwargs)
        return SimpleNamespace(
            stop_reason=self.stop_reason,
            content=[SimpleNamespace(type="text", text=json.dumps(self.answer))],
            usage=SimpleNamespace(input_tokens=300, output_tokens=60),
        )


def make(tmp_path, on=True, api=None, **userbot):
    store = Store(tmp_path / "rules.json")
    if on:
        store.set_coin(CHAT, True, "Друзья")
    journal = Journal(tmp_path / "assistant.db")
    client = FakeUserbot(**userbot)
    return Coin(client, store, journal, api, "claude-haiku-5-5"), client, journal


def send(coin, text, msg_id=7):
    return asyncio.run(coin.on_message(SimpleNamespace(chat_id=CHAT, id=msg_id, raw_text=text)))


def rig(monkeypatch, outcome):
    monkeypatch.setattr(coin_module, "throw", lambda: outcome)


def test_parse():
    assert parse("Монетка, ехать ли на работу?") == "ехать ли на работу?"
    assert parse("монета: пить   ли сегодня?") == "пить ли сегодня?"
    assert parse("монетко — да или нет") == "да или нет"
    assert parse("Монетка") == "" and parse("монетка?") == ""
    assert parse("Пивная рулетка!!! 🍺") == BEER_QUESTION and parse("/beer@panel_bot") == BEER_QUESTION
    assert parse("монетками платил") is None
    assert parse("дай монетку") is None
    assert parse("кто за пивной рулеткой?") is None
    assert normalize("Пить ли сегодня пиво?") == "пить ли сегодня пиво"


def test_only_where_turned_on(tmp_path):
    coin, client, _ = make(tmp_path, on=False)
    assert not send(coin, "монетка, ехать ли на работу?")
    assert client.queries == client.files == client.texts == []


def test_a_question_is_dressed_up_by_claude(tmp_path, monkeypatch):
    rig(monkeypatch, NO)
    api = FakeApi()
    coin, client, journal = make(tmp_path, api=api)
    assert send(coin, "Монетка, ехать ли на работу?")
    request = api.requests[0]
    assert request["model"] == "claude-haiku-5-5"
    assert "ехать ли на работу?" in request["messages"][0]["content"]
    assert request["output_config"]["format"]["type"] == "json_schema"
    assert client.queries[0][1] in ("stay home", "couch", "nope")
    chat_id, _, caption, reply_to = client.files[0]
    assert (chat_id, caption, reply_to) == (CHAT, "🪙 Нет — работа подождёт 🛋", 7)
    assert coin.is_own(SimpleNamespace(chat_id=CHAT, id=101))
    assert journal.spend("2000-01-01")[0][1] == 1  # one request written down


def test_the_same_question_is_thrown_again(tmp_path, monkeypatch):
    rig(monkeypatch, YES)
    api = FakeApi()
    coin, client, _ = make(tmp_path, api=api)
    send(coin, "монетка, ехать ли на работу?")
    rig(monkeypatch, NO)
    send(coin, "Монетка: ехать ли на работу", msg_id=8)
    assert client.files[-1][2] == "🪙 Нет — работа подождёт 🛋" and len(api.requests) == 2


def test_beer_has_its_own_gifs_and_no_claude(tmp_path, monkeypatch):
    rig(monkeypatch, YES)
    api = FakeApi()
    coin, client, _ = make(tmp_path, api=api)
    send(coin, "Пивная рулетка!")
    assert api.requests == []
    assert client.queries[0][1] in BEER_FLAVOR.queries[YES] and client.files[0][2] in BEER_FLAVOR.captions[YES]


def test_bare_coin_is_plain_and_throws_every_time(tmp_path, monkeypatch):
    api = FakeApi()
    coin, client, _ = make(tmp_path, api=api)
    for outcome in (YES, NO):
        rig(monkeypatch, outcome)
        send(coin, "Монетка!")
        assert client.queries[-1][1] in PLAIN.queries[outcome] and client.files[-1][2] in PLAIN.captions[outcome]
    assert api.requests == []


def test_without_claude_the_answer_is_plain(tmp_path, monkeypatch):
    rig(monkeypatch, YES)
    for api in (None, FakeApi(stop_reason="refusal"), FakeApi(answer={"yes_caption": "", "no_caption": "x",
                                                                       "yes_gifs": [], "no_gifs": ["a"]})):
        coin, client, _ = make(tmp_path, api=api)
        send(coin, "монетка, вопрос номер " + str(id(api)))
        assert client.files[-1][2] in PLAIN.captions[YES]


def test_claude_daily_limit(tmp_path, monkeypatch):
    rig(monkeypatch, YES)
    monkeypatch.setattr(coin_module, "AI_DAILY_PER_CHAT", 2)
    api = FakeApi()
    coin, client, _ = make(tmp_path, api=api)
    for i in range(3):
        send(coin, f"монетка, вопрос {i}?", msg_id=i)
    assert len(api.requests) == 2 and client.files[-1][2] in PLAIN.captions[YES]


def test_the_edge(tmp_path, monkeypatch):
    rig(monkeypatch, EDGE)
    coin, client, _ = make(tmp_path, api=FakeApi())
    send(coin, "монетка, ехать ли на работу?")
    assert "на ребро" in client.files[-1][2]


def test_options():
    assert options("пицца, шаурма или суши?") == ["пицца", "шаурма", "суши"]
    assert options("Пиво или вино") == ["Пиво", "вино"]
    assert options("ехать или не ехать") == ["ехать", "не ехать"]
    assert options("ехать ли на работу или нет?") == []  # yes or no
    assert options("да или нет") == []
    assert options("ехать ли на работу?") == []
    assert options("пицца, суши") == []  # no "или": a yes/no question with a comma
    assert options("пиво или пиво") == []
    assert options("Пиво, «вино» или пиво?") == ["Пиво", "вино"]
    assert options("или") == []
    assert options("идти ли на встречу с Олей или Машей") == []  # "ли": a yes/no question
    assert len(options(", ".join(str(i) for i in range(20)) + " или 21")) == coin_module.MAX_OPTIONS


def choice_api():
    return FakeApi(answer={"options": [
        {"caption": "Пицца! Суши подождут 🍕", "gifs": ["pizza", "pizza time"]},
        {"caption": "Суши! Палочки к бою 🍣", "gifs": ["sushi"]},
    ]})


def test_a_choice_picks_an_option(tmp_path, monkeypatch):
    monkeypatch.setattr(coin_module.secrets, "randbelow", lambda n: 1 if n == 2 else 5)
    api = choice_api()
    coin, client, _ = make(tmp_path, api=api)
    assert send(coin, "монетка, пицца или суши?")
    assert "<options>\nпицца\nсуши\n</options>" in api.requests[0]["messages"][0]["content"]
    assert client.queries[0][1] == "sushi" and client.files[0][2] == "🪙 Суши! Палочки к бою 🍣"


def test_a_choice_without_claude_is_plain(tmp_path, monkeypatch):
    monkeypatch.setattr(coin_module.secrets, "randbelow", lambda n: 0 if n == 3 else 5)
    for api in (None, choice_api()):  # Claude's two options don't fit three
        coin, client, _ = make(tmp_path, api=api)
        send(coin, "монетка: пицца, шаурма или суши")
        assert client.files[-1][2] == "🪙 Монетка выбрала: пицца"
        assert client.queries[0][1] in ("пицца", *coin_module.CHOICE_QUERIES)


def test_a_choice_can_land_on_its_edge(tmp_path, monkeypatch):
    monkeypatch.setattr(coin_module.secrets, "randbelow", lambda n: 0)
    coin, client, _ = make(tmp_path)
    send(coin, "монетка, пицца или суши?")
    assert client.files[-1][2] in coin_module.CHOICE_EDGE_CAPTIONS


def test_without_a_gif_the_verdict_is_text(tmp_path, monkeypatch):
    rig(monkeypatch, NO)
    for kwargs in ({"inline_fails": True}, {"gifs": 0}, {"send_file_fails": True}):
        coin, client, _ = make(tmp_path, **kwargs)
        assert send(coin, "монетка")
        assert client.files == []
        assert client.texts[0][0] == CHAT and client.texts[0][1] in PLAIN.captions[NO]


def test_gifs_dont_repeat_in_a_chat(tmp_path, monkeypatch):
    rig(monkeypatch, YES)
    coin, client, _ = make(tmp_path, gifs=3)
    for msg_id in range(3):
        send(coin, "монетка", msg_id=msg_id)
    assert sorted(f[1].id for f in client.files) == [0, 1, 2]
    # Every query brings only seen ones: tries a few, then sends a seen one anyway.
    queries = len(client.queries)
    send(coin, "монетка", msg_id=9)
    assert len(client.queries) - queries == coin_module.QUERY_TRIES
    assert client.files[-1][1].id in (0, 1, 2)


def test_the_coin_is_fair_enough():
    outcomes = [coin_module.throw() for _ in range(2000)]
    assert 800 < outcomes.count(YES) < 1200 and 800 < outcomes.count(NO) < 1200


def test_old_beer_setting_is_kept(tmp_path):
    (tmp_path / "rules.json").write_text(json.dumps({"beer": {str(CHAT): "Друзья"}}), encoding="utf-8")
    assert Store(tmp_path / "rules.json").coin == {CHAT: "Друзья"}


def test_coin_command_turns_it_on_and_off(tmp_path):
    store = Store(tmp_path / "rules.json")
    on = commands.execute(store, commands.parse(".coin"), CHAT, "Друзья")
    assert not on.is_error and CHAT in store.coin
    assert "Монетка: Друзья" in commands.format_rules(store, CHAT)
    commands.execute(store, commands.parse(".beer off"), CHAT, "Друзья")
    assert CHAT not in store.coin
    assert commands.execute(store, commands.parse(".coin"), None).is_error
