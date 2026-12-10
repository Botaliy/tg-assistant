"""Two clients in one process: the userbot (my account) does the work —
deletes messages and auto-replies — and the panel bot is how I control it."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from telethon import TelegramClient, events, functions, types, utils
from telethon.errors import RPCError

from bot import commands, monitor, panel
from bot import memes as memes_module
from bot.bets import Bets
from bot.coin import Coin
from bot.commands import Answer, error
from bot.config import Settings, get_settings
from bot.duel import Duels
from bot.fun import Writer
from bot.horoscope import Horoscope
from bot.journal import Journal, format_usage
from bot.memes import MemeRatings
from bot.quotes import Quotes
from bot.rules import Cooldown
from bot.store import Store

if TYPE_CHECKING:
    from bot.ai import AiResponder
    from bot.insults import InsultFilter
    from bot.journal import Draft

log = logging.getLogger("tg-assistant")



def build_client(settings: Settings) -> TelegramClient:
    return TelegramClient(str(settings.session_path), settings.api_id, settings.api_hash)


class Assistant:
    """What the userbot can do for me; used by both the userbot and the panel."""

    def __init__(self, client: TelegramClient, store: Store, journal: Journal, ai_available: bool):
        self.client = client
        self.store = store
        self.journal = journal
        self.ai_available = ai_available
        self.ai: AiResponder | None = None  # set once the AI is up
        self.memes: MemeRatings | None = None
        self.quotes: Quotes | None = None
        self.horoscope: Horoscope | None = None
        self.send_backup: Callable[[], Awaitable[None]] | None = None  # set once the panel is up
        self._tasks: set[asyncio.Task] = set()

    async def delete(self, chat_id: int, ids: list[int]) -> bool:
        # revoke=True removes the messages for the other side too. In groups
        # that only works for someone else's messages if I'm an admin there.
        try:
            await self.client.delete_messages(chat_id, ids, revoke=True)
            return True
        except (ValueError, RPCError) as e:
            log.warning("Can't delete %s in %s: %s", ids, chat_id, e)
            return False

    async def delete_last(self, chat_id: int, count: int, label: str) -> Answer:
        """Deletes the interlocutor's last `count` messages in a chat."""
        ids = []
        try:
            async for m in self.client.iter_messages(chat_id, limit=500):
                if not m.out:
                    ids.append(m.id)
                    if len(ids) == count:
                        break
        except (ValueError, RPCError) as e:
            return error(f"Не открыть чат {label}: {e}")
        if ids and not await self.delete(chat_id, ids):
            return error(f"Не получилось удалить сообщения ({label})")
        return Answer(f"Удалено сообщений: {len(ids)} ({label})")

    async def resolve(self, target: str) -> tuple[int, str]:
        """Chat id and a label for "@username", "+phone" or "#chat_id".

        Raises ValueError when there's no such chat.
        """
        if target.startswith("#"):
            chat_id = int(target[1:])
            return chat_id, await self.label_for(chat_id)
        try:
            entity = await self.client.get_entity(target)
        except RPCError as e:
            raise ValueError(str(e)) from e
        label = target if target.startswith("@") else utils.get_display_name(entity)
        return utils.get_peer_id(entity), label

    async def label_for(self, chat_id: int) -> str:
        try:
            entity = await self.client.get_entity(chat_id)
        except (ValueError, RPCError):
            return ""
        username = getattr(entity, "username", None)
        return f"@{username}" if username else utils.get_display_name(entity)

    def usage(self) -> str:
        """What the AI has cost, today and this month."""
        labels = {c: a.label for c, a in self.store.ai_chats.items()}
        return "💰 Расходы на ИИ\n" + format_usage(self.journal, labels)

    @property
    def deepseek_available(self) -> bool:
        return self.ai is not None and self.ai.deepseek is not None

    def answer_with_ai(
        self, chat_id: int, label: str, reply_to: int | None = None, context: int | None = None,
        draft: bool = False,
    ) -> Answer:
        """A one-off AI answer in a chat, in the background; with draft, a
        draft of it in the panel, from the last `context` messages."""
        if self.ai is None:
            return error(commands.NO_AI)
        if draft:
            self._background(self.ai.draft_now(chat_id, label, reply_to, context))
        else:
            self._background(self.ai.answer_now(chat_id, label, reply_to))
        return Answer(f"ИИ пишет черновик для {label or chat_id}" if draft else f"ИИ отвечает {label or chat_id}")

    def summarize(self, chat_id: int, label: str, count: int | None = None) -> Answer:
        """The gist of a chat to the panel, in the background."""
        if self.ai is None:
            return error(commands.NO_AI)
        self._background(self.ai.summarize(chat_id, label, count))
        return Answer(f"Пересказываю {label or chat_id}…")

    async def unread_chats(self, limit: int = 10) -> list[tuple[int, str, int]]:
        """Groups and channels with unread messages, the most recent first:
        chat id, title, how many unread."""
        found = []
        async for dialog in self.client.iter_dialogs(limit=200):
            if (dialog.is_group or dialog.is_channel) and dialog.unread_count:
                found.append((dialog.id, dialog.name, dialog.unread_count))
                if len(found) == limit:
                    break
        return found

    def redraft(self, draft_id: int) -> Answer:
        if self.ai is None:
            return error(commands.NO_AI)
        self._background(self.ai.redraft(draft_id))
        return Answer("Пишу другой вариант…")

    def draft(self, draft_id: int) -> "Draft | None":
        return self.journal.get_draft(draft_id)

    async def send_draft(self, draft_id: int, text: str | None = None) -> Answer:
        if self.ai is None:
            return error(commands.NO_AI)
        try:
            return Answer(await self.ai.send_draft(draft_id, text))
        except (ValueError, RPCError) as e:
            return error(f"Не получилось отправить: {e}")

    def _background(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)  # keep a reference until it's done
        task.add_done_callback(self._tasks.discard)

    async def run_command(
        self, cmd: commands.Command, chat_id: int | None, label: str,
        reply_to: int | None = None,
    ) -> Answer:
        """A text command for chat_id (None: every private chat).

        ".del" as a reply needs the conversation itself and is handled by the
        userbot; here ".del" is only ".del @user N".
        """
        if cmd.name == "joke":
            if self.memes is None:
                return error("Оценка мемов ещё не запустилась")
            # The text may start like a target ("@вася лох"): it's all text here.
            text = " ".join(part for part in (cmd.target, cmd.arg) if part)
            if not text:
                joke = self.memes.joke
                return Answer(f"Шуточная кнопка: «{joke}»" if joke else "Шуточной кнопки нет. Задать: .joke текст")
            return Answer(self.memes.set_joke(text))
        if cmd.target:
            try:
                chat_id, label = await self.resolve(cmd.target)
            except ValueError:
                return error(f"Не нашёл {cmd.target}")
        if cmd.name == "del":
            try:
                count = commands.parse_del_count(cmd.arg)
            except ValueError as e:
                return error(str(e))
            if chat_id is None or count is None:
                return error("Формат: .del @user N")
            return await self.delete_last(chat_id, count, label)
        if cmd.name == "ans":
            if chat_id is None:
                return error("Кому? Формат: .ans @user")
            return self.answer_with_ai(chat_id, label, None if cmd.target else reply_to)
        if cmd.name == "draft":
            if chat_id is None:
                return error("Кому? Формат: .draft @user [N]")
            try:
                context = commands.parse_draft_context(cmd.arg)
            except ValueError as e:
                return error(str(e))
            return self.answer_with_ai(chat_id, label, None if cmd.target else reply_to, context, draft=True)
        if cmd.name == "reset":
            if chat_id is None:
                return error("Кому? Формат: .reset @user")
            if self.ai is None:
                return error(commands.NO_AI)
            self.ai.reset_limit(chat_id)
            return Answer(f"Лимит ИИ для {label or chat_id} сброшен")
        if cmd.name == "usage":
            return Answer(self.usage())
        if cmd.name == "horo" and not cmd.arg.lower().startswith("style"):
            if chat_id is None:
                return error("Какой чат? Формат: .horo @чат")
            if not self.ai_available or self.horoscope is None:
                return error(commands.NO_AI)
            self._background(self.horoscope.test(chat_id, label))
            return Answer("🔮 Пишу пробный гороскоп, пришлю сюда")
        if cmd.name == "gold":
            if self.quotes is None:
                return error("Золотой фонд ещё не запустился")
            if chat_id is None or cmd.target:
                return error("Напиши .gold в чате, ответом на сообщение")
            return Answer(await self.quotes.add_gold(chat_id, reply_to))
        if cmd.name == "top":
            if chat_id is None:
                return error("Какой чат? Формат: .top @чат")
            if self.memes is None:
                return error("Оценка мемов ещё не запустилась")
            return Answer(self.memes.top(chat_id))
        if cmd.name == "stats":
            if chat_id is None:
                return error("Какой чат? Формат: .stats @чат")
            if self.memes is None:
                return error("Оценка мемов ещё не запустилась")
            return Answer(self.memes.stats(chat_id))
        if cmd.name == "sum":
            if chat_id is None:
                return error("Какой чат? Формат: .sum @чат [N]")
            try:
                count = commands.parse_sum_count(cmd.arg)
            except ValueError as e:
                return error(str(e))
            return self.summarize(chat_id, label, count)
        if cmd.name == "backup":
            if self.send_backup is None:
                return error("Бэкап пока недоступен")
            self._background(self.send_backup())
            return Answer("Собираю бэкап…")
        if cmd.name == "ai" and not self.ai_available:
            return error(commands.NO_AI)
        if cmd.name == "filter" and cmd.arg.lower() == "ai" and not self.ai_available:
            return error(commands.NO_AI)
        if cmd.name == "model" and commands.MODELS.get(cmd.arg.lower()) and not self.deepseek_available:
            return error(commands.NO_DEEPSEEK)
        return commands.execute(self.store, cmd, chat_id, label)


def setup_userbot(
    client: TelegramClient, assistant: Assistant, store: Store,
    cooldown: Cooldown, notify: Callable[[str], Awaitable[None]], panel_id: int,
    ai: "AiResponder | None", insults: "InsultFilter | None" = None,
    memes: MemeRatings | None = None, coin: Coin | None = None, games: list | None = None,
) -> None:
    # The chat games (bot.quotes, bot.bets, bot.duel, bot.horoscope): each takes a
    # message meant for it and answers from my account.
    games = games or []

    @client.on(events.NewMessage(outgoing=True))
    async def on_command(event) -> None:
        if event.chat_id == panel_id:
            return  # commands to the panel bot are its business
        if ai is not None and ai.is_own(event):
            return  # the AI's reply is never a command, whatever it says
        if memes is not None and memes.is_own(event):
            return  # a meme rating or the top, not me writing
        if coin is not None and coin.is_own(event):
            return  # the coin's answer
        if any(game.is_own(event) for game in games):
            return  # a game's answer
        # A forwarded message is someone else's text, even if it starts with a dot.
        cmd = None if event.fwd_from else commands.parse(event.raw_text)
        if cmd is None:
            if coin is not None and await coin.on_message(event.message):
                return
            for game in games:
                if await game.on_message(event.message):
                    return
            if memes is not None:
                await memes.on_message(event.message)  # my memes get rated too
            if ai is not None:
                await ai.on_outgoing(event)
            return
        log.info("Command %r in %s, reply to %s", event.raw_text, event.chat_id, event.reply_to_msg_id)
        # Typed in a conversation: hide it from the interlocutor right away.
        await assistant.delete(event.chat_id, [event.id])
        title = utils.get_display_name(await event.get_chat())

        try:
            if cmd.name == "del" and not cmd.target and not cmd.arg:
                if not event.is_reply:
                    answer = error("Напиши .del ответом на сообщение или .del N")
                elif await assistant.delete(event.chat_id, [event.reply_to_msg_id]):
                    answer = Answer("Удалено")
                else:
                    answer = error("Не получилось удалить сообщение")
            elif cmd.name == "top" and not cmd.target and memes is not None:
                # Typed in the chat: the top is for everyone there, not for the panel.
                await memes.send(event.chat_id, message=memes.top(event.chat_id), link_preview=False)
                return
            elif cmd.name == "stats" and not cmd.target and memes is not None:
                await memes.send(event.chat_id, message=memes.stats(event.chat_id), link_preview=False)
                return
            elif cmd.name == "del" and not cmd.target:
                count = commands.parse_del_count(cmd.arg)
                answer = await assistant.delete_last(event.chat_id, count, title)
            else:
                answer = await assistant.run_command(cmd, event.chat_id, title, event.reply_to_msg_id)
        except ValueError as e:
            answer = error(str(e))
        except Exception as e:
            log.exception("Command %r failed", event.raw_text)
            answer = error(f"Ошибка: {e}")
        log.info("Command .%s in %s: %s", cmd.name, event.chat_id, answer.text)

        # Silent in conversations: only errors and asked-for output, and
        # those go to the panel.
        if answer.is_error or cmd.name in commands.OUTPUT_COMMANDS:
            await notify(f"[{title}] {answer.text}")

    @client.on(events.NewMessage(incoming=True))
    async def on_incoming(event) -> None:
        if event.chat_id == panel_id:
            return
        text = event.raw_text or ""
        if store.should_delete(event.chat_id, event.is_private, text):
            await assistant.delete(event.chat_id, [event.id])
            log.info("Auto-deleted message %s in %s", event.id, event.chat_id)
            return
        # Claude reads every message there, so it goes first: nothing else
        # (the AI, auto-replies) should react to an insult.
        if (
            insults is not None and event.chat_id in store.insult_filter
            and await insults.is_insult(event.chat_id, text, store.insult_filter[event.chat_id])
        ):
            label = store.insult_filter[event.chat_id] or str(event.chat_id)
            if await assistant.delete(event.chat_id, [event.id]):
                log.info("Deleted an insult %s in %s", event.id, event.chat_id)
                await notify(f"🤬 [{label}] удалил оскорбление: {commands.short(text, 200)}")
            else:
                await notify(f"🤬 [{label}] оскорбление, но удалить не получилось: {commands.short(text, 200)}")
            return

        sender = await event.get_sender()
        if getattr(sender, "bot", False):
            return  # two auto-responders talking to each other never ends well
        if coin is not None and await coin.on_message(event.message):
            return  # "монетка, ...?" is for the coin, not the AI
        for game in games:
            if await game.on_message(event.message):
                return  # "в фонд", "дуэль @...", "ставлю, что", "гороскоп": not for the AI
        if memes is not None:
            await memes.on_message(event.message)
        mention_id = event.id if event.mentioned else None
        if ai is not None and await ai.on_incoming(event.chat_id, sender, mention_id, event.message):
            return  # the AI answers instead of keyword rules

        rule = store.reply_for(event.chat_id, event.is_private, text)
        if rule is not None and cooldown.ready((event.chat_id, rule.id)):
            await event.reply(rule.text)
            log.info("Auto-replied in %s by rule %s", event.chat_id, rule.id)


async def run() -> None:
    settings = get_settings()
    store = Store(settings.rules_path)
    journal = Journal(settings.journal_path)
    client = build_client(settings)

    await client.connect()
    if not await client.is_user_authorized():
        raise SystemExit("Not logged in yet: run `python -m bot.login` first")
    me = await client.get_me()

    bot = TelegramClient(str(settings.panel_session_path), settings.api_id, settings.api_hash)
    await bot.start(bot_token=settings.bot_token)
    bot_me = await bot.get_me()

    assistant = Assistant(client, store, journal, ai_available=bool(settings.anthropic_api_key))

    async def notify(text: str) -> None:
        try:
            # Plain text: AI replies and reports quote strangers' messages.
            await bot.send_message(me.id, text, parse_mode=None, link_preview=False)
        except (RPCError, ValueError) as e:
            # ValueError: the panel bot hasn't seen me yet (no /start pressed).
            log.warning("Can't reach the panel: %s", e)

    async def show_draft(draft_id: int, warning: str | None) -> None:
        draft = journal.get_draft(draft_id)
        if draft is None:
            return
        text, buttons = panel.draft_screen(draft, warning)
        try:
            await bot.send_message(me.id, text, buttons=buttons, parse_mode=None, link_preview=False)
        except (RPCError, ValueError) as e:
            log.warning("Can't reach the panel: %s", e)

    ai = insults = api = None
    if settings.anthropic_api_key:
        # Imported only when needed: the SDK adds ~35 MB to a 60 MB process.
        import anthropic

        from bot.ai import AiResponder
        from bot.deepseek import DeepSeek
        from bot.insults import InsultFilter

        api = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
        insults = InsultFilter(api, settings.ai_filter_model, journal, settings.ai_filter_daily_per_chat, notify)
        ai = AiResponder(
            client, store, api,
            settings.ai_model, settings.ai_effort, settings.ai_daily_per_chat,
            settings.ai_daily_total, settings.ai_stranger_limit, utils.get_display_name(me), notify,
            journal, known_unlimited=settings.ai_known_unlimited,
            deepseek=DeepSeek(
                settings.deepseek_api_key, settings.deepseek_model, settings.deepseek_effort,
                prices=(settings.deepseek_price_input, settings.deepseek_price_cache_hit,
                        settings.deepseek_price_output),
            ) if settings.deepseek_api_key else None,
            show_draft=show_draft, media_reply=settings.ai_media_reply,
            takeover_seconds=settings.ai_takeover_minutes * 60,
        )
        ai.resume_reports()
    memes = MemeRatings(
        client, store, journal, bot_me.username, notify, settings.meme_joke_button.strip(),
        settings.meme_top_hour, ZoneInfo(settings.timezone), settings.meme_rich,
    )
    memes.setup_bot(bot, me.id)
    coin = Coin(
        client, store, journal, api, settings.ai_filter_model, ZoneInfo(settings.timezone),
    )
    tz = ZoneInfo(settings.timezone)
    quotes = Quotes(client, store, journal, memes, tz, settings.data_path / "fund")
    if settings.webapp_url:
        quotes.panel_bot = bot_me.username
    duels = Duels(
        client, store, journal, Writer(api, settings.ai_filter_model, journal, "duel", 50, tz=tz), tz,
    )
    duels.restore()
    bets = Bets(
        client, store, journal, Writer(api, settings.ai_filter_model, journal, "bet", 50, tz=tz), tz,
    )
    horoscope = Horoscope(
        client, store, journal,
        Writer(api, settings.horoscope_model, journal, "horoscope", settings.horoscope_daily_per_chat,
               settings.horoscope_effort, tz),
        notify, settings.horoscope_hour, tz,
    )
    if (store.memes or store.fun) and not bot_me.bot_inline_placeholder:
        await notify(memes_module.NO_INLINE)
    setup_userbot(
        client, assistant, store, Cooldown(settings.reply_cooldown_seconds), notify, bot_me.id, ai, insults,
        memes, coin, [quotes, bets, duels, horoscope],
    )
    assistant.ai = ai
    assistant.memes = memes
    assistant.quotes = quotes
    assistant.horoscope = horoscope
    panel.setup(bot, assistant, store, owner_id=me.id, webapp_url=settings.webapp_url)
    if settings.webapp_url:
        # Imported only when needed, like the AI: aiohttp is a few MB.
        from bot import webapp

        await webapp.serve(webapp.build_app(assistant, settings.bot_token, me.id), settings.webapp_port)
        try:
            # The "Пульт" button next to the message field, for me only.
            await bot(functions.bots.SetBotMenuButtonRequest(
                user_id=await bot.get_input_entity(me.id),
                button=types.BotMenuButton("Пульт", settings.webapp_url),
            ))
        except (RPCError, ValueError) as e:
            log.warning("Can't set the menu button: %s", e)

    async def send_backup() -> None:
        try:
            await monitor.send_backup(bot, me.id, journal, settings.rules_path)
        except (RPCError, ValueError, OSError) as e:
            log.warning("Backup failed: %s", e)
            await notify(f"Бэкап не получился: {e}")

    assistant.send_backup = send_backup

    if not store.panel_started:
        # A bot can't write first: press /start in it on my behalf, once.
        await client.send_message(bot_me.username, "/start")
        store.set_panel_started()

    log.info(
        "Running as %s (id %s), panel @%s, AI %s", utils.get_display_name(me), me.id,
        bot_me.username, settings.ai_model if ai else "off",
    )
    if ai is not None and ai.deepseek is not None:
        log.info("DeepSeek on: %s, effort %s", ai.deepseek.model, ai.deepseek.effort or "default")
    # A restart I didn't make (a crash, the server rebooting) shows up here.
    await notify("🟢 Бот запущен")
    jobs = [client.run_until_disconnected(), bot.run_until_disconnected(), memes.run(), horoscope.run()]
    if settings.healthcheck_url:
        jobs.append(monitor.heartbeat([client, bot], settings.healthcheck_url))
    if settings.backup_days > 0:
        jobs.append(monitor.backups(bot, me.id, journal, settings.rules_path, settings.backup_days))
    await asyncio.gather(*jobs)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(run())


if __name__ == "__main__":
    main()
