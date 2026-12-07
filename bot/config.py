from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"), env_file_encoding="utf-8"
    )

    # From https://my.telegram.org -> API development tools.
    api_id: int
    api_hash: str
    # The panel bot with buttons, from @BotFather. It only listens to the
    # account the userbot is logged into.
    bot_token: str

    # Holds the login session (full access to the account — keep it private)
    # and the rules file.
    data_dir: str = "data"

    # The same auto-reply goes to the same chat at most once per this many
    # seconds, so a chatty interlocutor doesn't get the canned answer 10 times.
    reply_cooldown_seconds: int = 600

    # AI chats (see bot.ai): Claude answers for me. Empty key = turned off.
    anthropic_api_key: str = ""
    ai_model: str = "claude-haiku-5-5"
    # low | medium | high | xhigh | max. Chat replies don't need deep thinking.
    ai_effort: str = "low"
    # Spend caps: replies per chat and in total per day.
    ai_daily_per_chat: int = 20
    ai_daily_total: int = 200
    # A stranger gets at most this many AI replies, ever; then the AI hands
    # the chat over to me with a report.
    ai_stranger_limit: int = 10
    # Private chats with people I know (not strangers picked up on their own)
    # skip both daily caps. Set to false to put the caps back.
    ai_known_unlimited: bool = True
    # I wrote in an AI chat with someone I know: the AI keeps quiet there
    # until I've been silent this long.
    ai_takeover_minutes: int = 10
    # The answer to a voice message or a video in an AI chat (the AI only
    # reads text). Empty = say nothing.
    ai_media_reply: str = "голосовые и видео сейчас не могу послушать, напиши текстом"
    # Reads each incoming message in chats with ".filter @user ai": a cheap
    # model is enough for a yes/no.
    ai_filter_model: str = "claude-haiku-5-5"
    # Checks per chat per day, so a flood can't run up the bill; past it the
    # messages stay unchecked until tomorrow.
    ai_filter_daily_per_chat: int = 300
    # A joke button under every meme, under 1–5 (".memes"): its text,
    # with how many pressed it. Empty = no such button.
    meme_joke_button: str = ""
    # The rating as a rich message (bold average, a collapsible table of
    # votes); false = plain text. Falls back to plain text by itself when
    # Telegram won't take a rich one.
    meme_rich: bool = True
    # Every Sunday from this hour the week's top goes to each meme chat by
    # itself (only where memes got scores); -1 = never.
    meme_top_hour: int = 14
    # For meme_top_hour: an IANA name like Europe/Berlin.
    timezone: str = "Europe/Berlin"
    # The horoscope (".fun", bot.horoscope): Sonnet writes it, Haiku's
    # sarcasm comes out flat. A request reads a week of the chat: a few cents.
    horoscope_model: str = "claude-sonnet-5-5"
    horoscope_effort: str = "medium"
    horoscope_daily_per_chat: int = 20
    # Every Monday from this hour (TIMEZONE) each fun chat gets the week's
    # horoscope by itself; -1 = never.
    horoscope_hour: int = 10
    # DeepSeek for chats switched to it (".model deepseek"), from
    # https://platform.deepseek.com. Empty key = only Claude.
    deepseek_api_key: str = ""
    # "deepseek-chat" is an old alias for deepseek-flash with thinking off,
    # the weakest option.
    deepseek_model: str = "deepseek-flash"
    # low | high | max; empty = the model's default (high). Short chat
    # replies don't need it to think long.
    deepseek_effort: str = "low"
    # DeepSeek's prices, $ per 1M tokens, for ".usage": input, input served from
    # its cache, output. 0 = not counted (tokens are still shown).
    deepseek_price_input: float = 0.0
    deepseek_price_cache_hit: float = 0.0
    deepseek_price_output: float = 0.0

    # Pinged every 5 minutes while the bot is alive, e.g. a healthchecks.io
    # check URL. Empty = no heartbeat.
    healthcheck_url: str = ""
    # The panel gets a copy of the rules and the database this often; 0 = never.
    backup_days: int = 7

    # The Mini App (bot.webapp): its public HTTPS address, e.g.
    # https://expense-tracker.site/tg/ (nginx proxies it to webapp_port).
    # Empty = no Mini App, no port.
    webapp_url: str = ""
    webapp_port: int = 8080

    @property
    def data_path(self) -> Path:
        path = (BASE_DIR / self.data_dir).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def session_path(self) -> Path:
        # Telethon appends ".session" itself.
        return self.data_path / "assistant"

    @property
    def panel_session_path(self) -> Path:
        return self.data_path / "panel"

    @property
    def rules_path(self) -> Path:
        return self.data_path / "rules.json"

    @property
    def journal_path(self) -> Path:
        return self.data_path / "assistant.db"


@lru_cache
def get_settings() -> Settings:
    return Settings()
