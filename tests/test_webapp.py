import asyncio
import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from urllib.parse import urlencode

from aiohttp.test_utils import TestClient, TestServer
from telethon import errors, types

from bot.journal import Journal
from bot.main import Assistant
from bot.store import Store
from bot.webapp import build_app, check_init_data

TOKEN, OWNER = "123:abc", 42


def signed(user_id=OWNER, auth_date=None, token=TOKEN):
    fields = {
        "auth_date": str(int(auth_date or time.time())),
        "query_id": "AAA",
        "user": json.dumps({"id": user_id, "first_name": "Я"}),
    }
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode(fields)


def test_init_data_must_be_signed_fresh_and_mine():
    assert check_init_data(signed(), TOKEN, OWNER)
    assert not check_init_data(signed(user_id=7), TOKEN, OWNER)
    assert not check_init_data(signed(token="999:other"), TOKEN, OWNER)
    assert not check_init_data(signed(auth_date=time.time() - 2 * 24 * 3600), TOKEN, OWNER)
    assert not check_init_data(signed().replace("query_id=AAA", "query_id=BBB"), TOKEN, OWNER)
    assert not check_init_data("", TOKEN, OWNER)


class FakeClient:
    async def get_entity(self, chat_id):
        raise ValueError("unknown")


def with_app(tmp_path, test):
    store = Store(tmp_path / "rules.json")
    journal = Journal(tmp_path / "assistant.db")
    assistant = Assistant(FakeClient(), store, journal, ai_available=False)

    async def go():
        async with TestClient(TestServer(build_app(assistant, TOKEN, OWNER))) as client:
            await test(client, store, journal)

    asyncio.run(go())


def auth(init_data=None):
    return {"Authorization": "tma " + (init_data or signed())}


def test_api_needs_my_init_data(tmp_path):
    async def test(client, store, journal):
        assert (await client.get("/api/state")).status == 401
        assert (await client.get("/api/state", headers=auth(signed(user_id=7)))).status == 401
        response = await client.get("/api/state", headers=auth())
        assert response.status == 200
        assert (await response.json())["ai_enabled"] is False
        # The page itself is open: it has no data, the API does.
        assert (await client.get("/")).status == 200

    with_app(tmp_path, test)


def test_commands_from_the_page(tmp_path):
    async def test(client, store, journal):
        response = await client.post("/api/command", headers=auth(), json={"name": "reply", "arg": "цена => в закрепе"})
        assert (await response.json()) == {"text": "Правило 1: отвечаю во всех личках на «цена»", "error": False}
        await client.post("/api/command", headers=auth(), json={"name": "mute", "chat_id": 5})
        state = await (await client.get("/api/state", headers=auth())).json()
        assert [r["keywords"] for r in state["rules"]] == [["цена"]]
        assert state["muted"] == [{"id": 5, "label": ""}]
        # Deleting messages isn't something the page does.
        response = await client.post("/api/command", headers=auth(), json={"name": "del", "arg": "5", "chat_id": 5})
        assert response.status == 400

    with_app(tmp_path, test)


def test_dropping_a_draft(tmp_path):
    async def test(client, store, journal):
        draft_id = journal.save_draft(5, "@vasya", "привет", None, 10)
        state = await (await client.get("/api/state", headers=auth())).json()
        assert state["drafts"][0]["text"] == "привет"
        response = await client.post(f"/api/drafts/{draft_id}/drop", headers=auth(), json={})
        assert (await response.json())["error"] is False
        assert journal.get_draft(draft_id) is None
        response = await client.post(f"/api/drafts/{draft_id}/send", headers=auth(), json={})
        assert (await response.json()) == {"text": "Этого черновика уже нет", "error": True}

    with_app(tmp_path, test)


class MembersClient(FakeClient):
    """The userbot: user 7 is in chat 5, nobody else is anywhere."""

    async def get_permissions(self, chat_id, user_id):
        if (chat_id, user_id) == (5, 7):
            return SimpleNamespace(participant=types.ChatParticipant(7, 1, 0))
        raise errors.UserNotParticipantError(None)


def test_the_fund_is_for_the_chat_members(tmp_path):
    store = Store(tmp_path / "rules.json")
    store.set_fun(5, True, "Друзья")
    store.set_fun(6, True, "Работа")
    journal = Journal(tmp_path / "assistant.db")
    journal.add_quote(1, 5, 10, 7, "Вася", "vasya", "шутка", "Петя", "вопрос", 1_700_000_000, "Петя", True)
    journal.make_gold(1, 4.5, 3)
    assistant = Assistant(MembersClient(), store, journal, ai_available=False)

    async def go():
        async with TestClient(TestServer(build_app(assistant, TOKEN, OWNER))) as client:
            assert (await client.get("/api/fund")).status == 401
            friend = auth(signed(user_id=7))
            assert (await (await client.get("/api/fund", headers=friend)).json()) == {
                "chats": [{"id": 5, "label": "Друзья", "count": 1}],
            }
            fund = await (await client.get("/api/fund/5", headers=friend)).json()
            assert [(q["number"], q["text"], q["author"], q["score"]) for q in fund["quotes"]] == [(1, "шутка", "Вася", 4.5)]
            assert (await client.get("/api/fund/6", headers=friend)).status == 403
            assert (await client.get("/api/fund/-5", headers=friend)).status == 403
            # The friend gets only the fund, not the panel; I get every fund.
            assert (await client.get("/api/state", headers=friend)).status == 401
            mine = await (await client.get("/api/fund", headers=auth())).json()
            assert [c["id"] for c in mine["chats"]] == [5, 6]
            assert (await client.get("/fund")).status == 200

    asyncio.run(go())


def test_fund_media_needs_a_signed_link(tmp_path):
    store = Store(tmp_path / "rules.json")
    store.set_fun(5, True, "Друзья")
    journal = Journal(tmp_path / "assistant.db")
    journal.add_quote(1, 5, 10, 7, "Вася", "", "", gold=True, media="photo", file="1.jpg")
    journal.add_quote(2, 5, 11, 7, "Вася", "", "", gold=True, media="video", file="", thumb="")
    (tmp_path / "fund" / "5").mkdir(parents=True)
    (tmp_path / "fund" / "5" / "1.jpg").write_bytes(b"meme")
    assistant = Assistant(MembersClient(), store, journal, ai_available=False)
    assistant.quotes = SimpleNamespace(media_dir=tmp_path / "fund")

    async def go():
        async with TestClient(TestServer(build_app(assistant, TOKEN, OWNER))) as client:
            fund = await (await client.get("/api/fund/5", headers=auth(signed(user_id=7)))).json()
            photo, video = fund["quotes"]
            assert photo["media"] == "photo" and photo["src"].startswith("fund/media/5/1.jpg?e=")
            assert video["media"] == "video" and video["src"] == "" and video["poster"] == ""
            response = await client.get("/" + photo["src"])
            assert response.status == 200 and await response.read() == b"meme"
            # Tampered with, or for another file: no.
            assert (await client.get("/" + photo["src"][:-1] + "x")).status == 403
            assert (await client.get("/" + photo["src"].replace("1.jpg", "2.jpg"))).status == 403
            assert (await client.get("/fund/media/5/1.jpg")).status == 403
            assert (await client.get("/fund/media/5/..%2Frules.json?e=1&s=x")).status == 404

    asyncio.run(go())


class FlakyClient(FakeClient):
    """A blip first; then user 8 is unknown until the chat's members are listed."""

    def __init__(self):
        self.calls, self.listed = 0, False

    async def get_permissions(self, chat_id, user_id):
        self.calls += 1
        if self.calls == 1:
            raise errors.FloodWaitError(None, 5)
        if user_id == 8 and not self.listed:
            raise ValueError("never met")
        return SimpleNamespace(participant=types.ChannelParticipantBanned(
            types.PeerUser(user_id), 1, 0, types.ChatBannedRights(0, send_messages=True),
        ))

    async def get_participants(self, chat_id):
        self.listed = True


def test_a_blip_isnt_a_no_and_strangers_get_met(tmp_path):
    store = Store(tmp_path / "rules.json")
    store.set_fun(5, True, "Друзья")
    journal = Journal(tmp_path / "assistant.db")
    userbot = FlakyClient()
    assistant = Assistant(userbot, store, journal, ai_available=False)

    async def go():
        async with TestClient(TestServer(build_app(assistant, TOKEN, OWNER))) as client:
            friend = auth(signed(user_id=7))
            assert (await (await client.get("/api/fund", headers=friend)).json()) == {"chats": []}
            # Not cached: a read-only member gets in on the next try.
            assert (await client.get("/api/fund/5", headers=friend)).status == 200
            assert (await client.get("/api/fund/5", headers=auth(signed(user_id=8)))).status == 200
            assert userbot.listed
            assert (await client.get("/api/fund/" + "9" * 30, headers=friend)).status == 404

    asyncio.run(go())
