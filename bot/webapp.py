"""The panel as a Telegram Mini App: a web page inside Telegram, opened from
the panel bot's menu button.

It runs in the bot's own process and event loop (aiohttp), because the
settings live in memory in bot.store and a second process would race it.
nginx in front of it (expense-tracker's) serves it at WEBAPP_URL over HTTPS.

Every API request carries Telegram's initData, signed with the bot token:
only my account gets in, and only with initData under a day old. The API can
do what the panel can (it runs the same commands) — no "send anything" or
"read any chat".

One page is for the friends too: the golden quotes ("/fund", bot.quotes).
"золотой фонд" in a chat links to the panel bot's /start fund_<chat>, the
bot answers with a button that opens it. Its API lets anyone with Telegram's
initData in, but shows a chat's fund only to that chat's members (the
userbot checks), and only reads. Its memes and videos come from
/fund/media/<chat>/<file>: <img> and <video> can't send initData, so the
fund's answer gives each one a link signed with the bot token for a day.
"""

import asyncio
import datetime
import hashlib
import hmac
import json
import logging
import time
from pathlib import Path
from urllib.parse import parse_qsl

from aiohttp import web
from telethon import types
from telethon.errors import RPCError, UserNotParticipantError

from bot.commands import Command
from bot.memes import link

log = logging.getLogger("tg-assistant.webapp")

PAGE = Path(__file__).with_name("webapp.html")
FUND_PAGE = Path(__file__).with_name("fund.html")
MEMBER_CACHE_SECONDS = 600
MAX_AUTH_AGE_SECONDS = 24 * 3600
MEDIA_LINK_SECONDS = 24 * 3600
# What the page may run: the panel's commands, minus deleting messages.
COMMANDS = {
    "ai", "noai", "model", "persona", "reply", "filter", "unrule", "mute", "unmute",
    "reset", "ans", "draft", "sum", "backup", "memes", "coin", "beer", "fun", "horo",
}


def check_init_data(init_data: str, bot_token: str, owner_id: int, now: float | None = None) -> bool:
    """Whether initData is Telegram's, fresh and mine."""
    return init_data_user(init_data, bot_token, now) == owner_id


def init_data_user(init_data: str, bot_token: str, now: float | None = None) -> int | None:
    """Whose initData this is, if it's Telegram's and fresh; None otherwise.

    https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
    """
    fields = dict(parse_qsl(init_data, keep_blank_values=True))
    received = fields.pop("hash", "")
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(fields.items()))
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not received or not hmac.compare_digest(received, expected):
        return None
    try:
        age = (now or time.time()) - int(fields.get("auth_date", "0"))
        user_id = json.loads(fields.get("user", "{}")).get("id")
    except (ValueError, AttributeError):
        return None
    if not 0 <= age <= MAX_AUTH_AGE_SECONDS or not isinstance(user_id, int):
        return None
    return user_id


def media_signature(bot_token: str, chat_id: int, name: str, expires: int) -> str:
    key = hmac.new(b"FundMedia", bot_token.encode(), hashlib.sha256).digest()
    return hmac.new(key, f"{chat_id}/{name}/{expires}".encode(), hashlib.sha256).hexdigest()[:32]


def media_link(bot_token: str, chat_id: int, name: str, now: float | None = None) -> str:
    """A link to a fund file, relative to the page, good for a day or so (the
    expiry is rounded to the hour, so the browser's cache keeps working)."""
    if not name:
        return ""
    expires = (int(now or time.time()) // 3600 + 1) * 3600 + MEDIA_LINK_SECONDS
    return f"fund/media/{chat_id}/{name}?e={expires}&s={media_signature(bot_token, chat_id, name, expires)}"


def build_app(assistant, bot_token: str, owner_id: int) -> web.Application:
    # `assistant` is bot.main.Assistant (not imported: main imports this module).
    store, journal = assistant.store, assistant.journal

    members: dict[tuple[int, int], tuple[bool, float]] = {}  # (chat, user) -> member?, checked at
    checking: dict[tuple[int, int], asyncio.Future] = {}  # checks under way
    fetched: dict[int, float] = {}  # chat -> when its members were last listed

    @web.middleware
    async def auth(request: web.Request, handler):
        if request.path.startswith("/api/"):
            scheme, _, init_data = request.headers.get("Authorization", "").partition(" ")
            user_id = init_data_user(init_data, bot_token) if scheme == "tma" else None
            if request.path.startswith("/api/fund"):
                if user_id is None:
                    return web.json_response({"error": "Открой фонд из Telegram"}, status=401)
            elif user_id != owner_id:
                return web.json_response({"error": "Это не твой пульт"}, status=401)
            request["user_id"] = user_id
        return await handler(request)

    async def page(request: web.Request) -> web.Response:
        return web.FileResponse(PAGE, headers={"Cache-Control": "no-cache"})

    async def fund_page(request: web.Request) -> web.Response:
        return web.FileResponse(FUND_PAGE, headers={"Cache-Control": "no-cache"})

    async def check_member(chat_id: int, user_id: int) -> bool | None:
        """Whether they're in the chat; None when Telegram didn't say (not cached)."""
        client = assistant.client
        for attempt in range(2):
            try:
                permissions = await client.get_permissions(chat_id, user_id)
            except UserNotParticipantError:
                return False
            except ValueError:
                # Someone the userbot never met: once in a while, meet the whole chat.
                if attempt or time.time() - fetched.get(chat_id, 0) < MEMBER_CACHE_SECONDS:
                    return False
                fetched[chat_id] = time.time()
                try:
                    await client.get_participants(chat_id)
                except (RPCError, ValueError, TypeError, AttributeError) as e:
                    log.info("Fund: can't list %s: %s", chat_id, e)
                    return False
                continue
            except (RPCError, TypeError, AttributeError) as e:
                log.warning("Fund: can't check %s in %s: %s", user_id, chat_id, e)
                return None
            participant = permissions.participant
            if isinstance(participant, types.ChannelParticipantLeft):
                return False
            # "Banned" is also how Telegram describes a member with restrictions.
            return not (isinstance(participant, types.ChannelParticipantBanned) and participant.left)
        return False

    async def is_member(chat_id: int, user_id: int) -> bool:
        if user_id == owner_id:
            return True
        key = (chat_id, user_id)
        cached = members.get(key)
        if cached is not None and time.time() - cached[1] < MEMBER_CACHE_SECONDS:
            return cached[0]
        future = checking.get(key)
        if future is None:  # one check at a time for the same person and chat
            future = checking[key] = asyncio.ensure_future(check_member(chat_id, user_id))
            future.add_done_callback(lambda _: checking.pop(key, None))
        member = await asyncio.shield(future)
        if member is not None:
            members[key] = (member, time.time())
        return bool(member)

    async def fund_chats(request: web.Request) -> web.Response:
        """The chats with a fund this person is in."""
        user_id = request["user_id"]
        chats = []
        for chat_id, chat_label in sorted(store.fun.items(), key=lambda item: item[1].lower()):
            if await is_member(chat_id, user_id):
                chats.append({"id": chat_id, "label": chat_label, "count": sum(journal.fund_kinds(chat_id).values())})
        return web.json_response({"chats": chats})

    async def fund(request: web.Request) -> web.Response:
        """One chat's fund, every quote: the page searches and sorts it."""
        chat_id = int(request.match_info["chat_id"])
        if chat_id not in store.fun or not await is_member(chat_id, request["user_id"]):
            return web.json_response({"error": "Этот фонд не для тебя"}, status=403)
        return web.json_response({
            "id": chat_id,
            "label": store.fun[chat_id],
            "quotes": [
                {
                    "number": q["number"], "text": q["text"], "context": q["context"],
                    "context_author": q["context_author"], "author": q["author"], "author_id": q["author_id"],
                    "said_at": q["said_at"], "score": q["score"], "voters": q["voters"],
                    "nominator": q["nominator"], "url": link(chat_id, q["msg_id"]),
                    "media": q["media"], "src": media_link(bot_token, chat_id, q["file"]),
                    "poster": media_link(bot_token, chat_id, q["thumb"]),
                }
                for q in journal.gold_quotes(chat_id)
            ],
        })

    async def fund_media(request: web.Request) -> web.StreamResponse:
        """A meme or a video of the fund, by a link the fund's answer signed."""
        chat_id, name = int(request.match_info["chat_id"]), request.match_info["name"]
        try:
            expires = int(request.query.get("e", ""))
        except ValueError:
            expires = 0
        expected = media_signature(bot_token, chat_id, name, expires)
        if expires < time.time() or not hmac.compare_digest(request.query.get("s", ""), expected):
            return web.Response(status=403, text="Ссылка устарела, открой фонд заново")
        folder = getattr(assistant.quotes, "media_dir", None)
        path = folder / str(chat_id) / name if folder is not None else None
        if path is None or not path.is_file():
            return web.Response(status=404, text="Файла нет")
        return web.FileResponse(path, headers={
            "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        })

    def label(chat_id: int) -> str:
        chat = store.ai_chats.get(chat_id)
        return (chat.label if chat else "") or store.muted.get(chat_id, "") or store.insult_filter.get(chat_id, "") or store.memes.get(chat_id, "")

    async def state(request: web.Request) -> web.Response:
        ai = assistant.ai
        day = datetime.date.today()

        def spend(since: str) -> dict:
            rows = journal.spend(since)
            return {
                "total": sum(r[4] for r in rows),
                "models": [
                    {"model": m, "requests": n, "input": i, "output": o, "cost": c}
                    for m, n, i, o, c in rows
                ],
            }

        return web.json_response({
            "ai_available": assistant.ai_available,
            "deepseek_available": assistant.deepseek_available,
            "ai_enabled": store.ai_enabled,
            "persona": store.persona,
            "replies_today": journal.replies_today(),
            "daily_limit": ai.total_limit if ai else 0,
            "takeover_minutes": ai.takeover_seconds // 60 if ai else 0,
            "chats": [
                {
                    "id": c, "label": a.label, "auto": a.auto, "drafts": a.drafts, "replies": a.replies,
                    "paused_until": a.paused_until if a.pause_left() else 0,
                    "model": store.chat_models.get(c) or "claude", "persona": store.chat_personas.get(c, ""),
                }
                for c, a in sorted(store.ai_chats.items(), key=lambda item: item[1].label.lower())
            ],
            "rules": [r.to_dict() for r in store.rules],
            "muted": [{"id": c, "label": lbl} for c, lbl in sorted(store.muted.items())],
            "insult_filter": [{"id": c, "label": lbl} for c, lbl in sorted(store.insult_filter.items())],
            "memes": [{"id": c, "label": lbl} for c, lbl in sorted(store.memes.items())],
            "usage": {
                "today": spend(day.isoformat()),
                "month": spend(day.replace(day=1).isoformat()),
                "top": [
                    {"id": c, "label": label(c), "requests": n, "cost": cost}
                    for c, n, cost in journal.top_chats(day.replace(day=1).isoformat())
                ],
            },
            "drafts": [
                {"id": d.id, "chat_id": d.chat_id, "label": d.label, "text": d.text, "context": d.context}
                for d in journal.list_drafts()
            ],
            "reports": [
                {"ts": ts, "chat_id": c, "label": lbl, "reason": reason, "text": text}
                for ts, c, lbl, reason, text in journal.recent_reports()
            ],
        })

    async def command(request: web.Request) -> web.Response:
        """{"name": "ai", "arg": "draft", "chat_id": 123} or with "target": "@user"."""
        body = await request.json()
        name = str(body.get("name", ""))
        if name not in COMMANDS:
            return web.json_response({"error": f"Нет такой команды: {name}"}, status=400)
        target = str(body.get("target") or "").strip() or None
        chat_id = body.get("chat_id")
        chat_id = int(chat_id) if chat_id is not None else None
        cmd = Command(name, str(body.get("arg", "")).strip(), target)
        name_for = label(chat_id) if chat_id is not None else ""
        if chat_id is not None and not name_for:
            name_for = await assistant.label_for(chat_id)
        answer = await assistant.run_command(cmd, chat_id, name_for)
        log.info("Mini App: .%s %s %s: %s", name, target or chat_id or "", cmd.arg[:40], answer.text[:80])
        return web.json_response({"text": answer.text, "error": answer.is_error})

    async def draft_action(request: web.Request) -> web.Response:
        draft_id = int(request.match_info["id"])
        action = request.match_info["action"]
        if assistant.draft(draft_id) is None:
            return web.json_response({"text": "Этого черновика уже нет", "error": True})
        if action == "send":
            body = await request.json() if request.can_read_body else {}
            answer = await assistant.send_draft(draft_id, (body.get("text") or "").strip() or None)
        elif action == "redo":
            answer = assistant.redraft(draft_id)
        else:
            journal.drop_draft(draft_id)
            return web.json_response({"text": "Черновик отброшен", "error": False})
        return web.json_response({"text": answer.text, "error": answer.is_error})

    app = web.Application(middlewares=[auth], client_max_size=64 * 1024)
    app.router.add_get("/", page)
    app.router.add_get("/fund", fund_page)
    app.router.add_get("/api/fund", fund_chats)
    app.router.add_get(r"/api/fund/{chat_id:-?\d{1,20}}", fund)
    app.router.add_get(r"/fund/media/{chat_id:-?\d{1,20}}/{name:\d{1,20}(?:_t)?\.[a-z0-9]{1,5}}", fund_media)
    app.router.add_get("/api/state", state)
    app.router.add_post("/api/command", command)
    app.router.add_post(r"/api/drafts/{id:\d+}/{action:send|redo|drop}", draft_action)
    return app


async def serve(app: web.Application, port: int) -> web.AppRunner:
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("Mini App listening on :%s", port)
    return runner
