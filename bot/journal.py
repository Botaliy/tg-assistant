"""What happens over time, in SQLite (data/assistant.db): daily AI reply
counters, reports waiting to be sent, past reports, drafts waiting for my
decision, tokens spent and memes with their votes.

Settings stay in rules.json (bot.store); this is the part that grows or used
to be lost on a restart. Calls are synchronous: each is a tiny local query.
"""

import datetime
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS replies (
    day TEXT NOT NULL, chat_id INTEGER NOT NULL, count INTEGER NOT NULL,
    PRIMARY KEY (day, chat_id)
);
CREATE TABLE IF NOT EXISTS pending_reports (
    chat_id INTEGER PRIMARY KEY, due_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS reports (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, chat_id INTEGER NOT NULL,
    label TEXT NOT NULL, reason TEXT NOT NULL, text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, day TEXT NOT NULL, chat_id INTEGER,
    model TEXT NOT NULL, kind TEXT NOT NULL,
    input INTEGER NOT NULL, output INTEGER NOT NULL,
    cache_read INTEGER NOT NULL, cache_write INTEGER NOT NULL, cost REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS usage_day ON usage (day);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, chat_id INTEGER NOT NULL, label TEXT NOT NULL,
    text TEXT NOT NULL, reply_to INTEGER, context INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS memes (
    token INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, meme_id INTEGER NOT NULL,
    author_id INTEGER, author TEXT NOT NULL, ts REAL NOT NULL,
    rich INTEGER NOT NULL DEFAULT 0, media_id INTEGER, repeat_of INTEGER,
    inline_id BLOB, closed INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS memes_chat_ts ON memes (chat_id, ts);
CREATE TABLE IF NOT EXISTS quotes (
    token INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, msg_id INTEGER NOT NULL,
    author_id INTEGER, author TEXT NOT NULL, author_username TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL, context_author TEXT NOT NULL DEFAULT '', context TEXT NOT NULL DEFAULT '',
    ts REAL NOT NULL, said_at REAL NOT NULL, nominator TEXT NOT NULL DEFAULT '',
    gold INTEGER NOT NULL DEFAULT 0, gold_ts REAL, score REAL, voters INTEGER NOT NULL DEFAULT 0,
    UNIQUE (chat_id, msg_id)
);
CREATE INDEX IF NOT EXISTS quotes_gold ON quotes (chat_id, gold);
CREATE TABLE IF NOT EXISTS duels (
    id INTEGER PRIMARY KEY, ts REAL NOT NULL, chat_id INTEGER NOT NULL,
    challenger_id INTEGER NOT NULL, challenger TEXT NOT NULL,
    target_id INTEGER NOT NULL, target TEXT NOT NULL,
    winner_id INTEGER, outcome TEXT NOT NULL, weapon TEXT NOT NULL DEFAULT '',
    challenger_roll INTEGER, target_roll INTEGER
);
CREATE INDEX IF NOT EXISTS duels_chat_ts ON duels (chat_id, ts);
CREATE TABLE IF NOT EXISTS duel_pending (
    chat_id INTEGER PRIMARY KEY, challenger_id INTEGER NOT NULL, challenger TEXT NOT NULL,
    target_id INTEGER NOT NULL, target TEXT NOT NULL, weapon TEXT NOT NULL,
    message_id INTEGER NOT NULL, since REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bets (
    id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL, number INTEGER NOT NULL, ts REAL NOT NULL,
    author_id INTEGER NOT NULL, author TEXT NOT NULL, text TEXT NOT NULL,
    stake TEXT NOT NULL DEFAULT '', remark TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open', locked INTEGER NOT NULL DEFAULT 0,
    closed_ts REAL, closed_by TEXT NOT NULL DEFAULT '', owner_judged INTEGER NOT NULL DEFAULT 0,
    card_id INTEGER, card_ts REAL, odds_yes REAL, odds_no REAL,
    UNIQUE (chat_id, number)
);
CREATE INDEX IF NOT EXISTS bets_chat_status ON bets (chat_id, status);
CREATE TABLE IF NOT EXISTS bet_votes (
    bet_id INTEGER NOT NULL, user_id INTEGER NOT NULL, name TEXT NOT NULL,
    side INTEGER NOT NULL, ts REAL NOT NULL, points REAL,
    PRIMARY KEY (bet_id, user_id)
);
CREATE TABLE IF NOT EXISTS bet_messages (
    chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, bet_id INTEGER NOT NULL,
    PRIMARY KEY (chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS meme_votes (
    token INTEGER NOT NULL, user_id INTEGER NOT NULL, score INTEGER, joke INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (token, user_id)
);
"""

# $ per 1M tokens: input, output. Cache reads cost a tenth of input (Opus 5.5:
# a twentieth), 5-minute cache writes 1.25x. Haiku 5.5 doubles past 100K
# tokens of prompt, which a 10-message chat never gets near.
CLAUDE_PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-sonnet-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
    "claude-opus-5": (5.00, 25.00),
    "claude-fable-5-1": (10.00, 50.00),
}
CACHE_READ_SHARE = {"claude-opus-5-5": 0.05, "claude-fable-5-1": 0.025}


@dataclass
class Usage:
    """Tokens of one request. input is the uncached part only."""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0


@dataclass
class Draft:
    """An AI answer waiting in the panel for me to send, redo or drop."""

    id: int
    chat_id: int
    label: str
    text: str
    reply_to: int | None  # the message it answers, as a reply
    context: int  # how many messages it read


@dataclass
class Bet:
    """A bet (bot.bets): "Тимофей напьётся на выходных", and who believes it."""

    id: int
    chat_id: int
    number: int  # in its chat: "ставка №7"
    ts: float
    author_id: int
    author: str
    text: str
    stake: str  # "сотку" in "ставлю сотку, что ..."
    remark: str  # the bookmaker's comment
    status: str  # open | won | lost | cancelled
    locked: bool  # "ставки сделаны": no more votes
    closed_ts: float | None
    card_id: int | None  # the bet's card, the latest one
    card_ts: float | None
    owner_judged: bool  # I gave the verdict: only I can turn it over
    odds_yes: float | None  # the line: what "сбудется" pays
    odds_no: float | None  # and what "не сбудется" pays

    @property
    def odds(self) -> tuple[float, float]:
        """The line, or the house's even one for a bet that has none."""
        return (self.odds_yes or DEFAULT_ODDS, self.odds_no or DEFAULT_ODDS)


BET_COLUMNS = (
    "id, chat_id, number, ts, author_id, author, text, stake, remark, status, locked, closed_ts, card_id, card_ts, "
    "owner_judged, odds_yes, odds_no"
)
DEFAULT_ODDS = 1.9


def claude_cost(model: str, usage: Usage) -> float | None:
    """In $; None for a model without a known price."""
    prices = next((p for m, p in CLAUDE_PRICES.items() if model.startswith(m)), None)
    if prices is None:
        return None
    price_in, price_out = prices
    read_share = next((s for m, s in CACHE_READ_SHARE.items() if model.startswith(m)), 0.1)
    return (
        usage.input * price_in + usage.cache_read * price_in * read_share
        + usage.cache_write * price_in * 1.25 + usage.output * price_out
    ) / 1_000_000


def today() -> str:
    return datetime.date.today().isoformat()


class Journal:
    def __init__(self, path: Path | str):
        self.db = sqlite3.connect(str(path), isolation_level=None)  # autocommit
        self.db.executescript(SCHEMA)
        # Columns added after a table was first made.
        for table, column in (
            ("memes", "rich INTEGER NOT NULL DEFAULT 0"),
            ("memes", "media_id INTEGER"),
            ("memes", "repeat_of INTEGER"),
            ("memes", "inline_id BLOB"),
            ("memes", "closed INTEGER NOT NULL DEFAULT 0"),
            ("meme_votes", "name TEXT NOT NULL DEFAULT ''"),
            ("meme_votes", "joke_text TEXT"),
            # "meme", or "quote": a joke up for the golden quotes (bot.quotes).
            ("memes", "kind TEXT NOT NULL DEFAULT 'meme'"),
            # The bookmaker's line Claude gives a bet (bot.bets).
            ("bets", "odds_yes REAL"),
            ("bets", "odds_no REAL"),
            # The fund keeps memes and videos too (bot.quotes): what it is
            # ("photo", "video", "gif", "round"; "" for text), its file and the
            # video's cover under data/fund/<chat>/ ("" when it's too big to keep).
            ("quotes", "media TEXT NOT NULL DEFAULT ''"),
            ("quotes", "file TEXT NOT NULL DEFAULT ''"),
            ("quotes", "thumb TEXT NOT NULL DEFAULT ''"),
            ("quotes", "nominator_id INTEGER"),
            # A video's size and length, to send it back without reading the file.
            ("quotes", "width INTEGER"),
            ("quotes", "height INTEGER"),
            ("quotes", "duration REAL"),
        ):
            try:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column}")
            except sqlite3.OperationalError:
                pass  # already there
        # The coin remembered one answer a day per question; it doesn't any more.
        self.db.execute("DROP TABLE IF EXISTS coin")
        # Memes were rated 1–10 before; now 1–5: 9–10 -> 5, 7–8 -> 4, ...
        if self.get_meta("meme_scale") != "5":
            self.db.execute("UPDATE meme_votes SET score = (score + 1) / 2 WHERE score IS NOT NULL")
            self.set_meta("meme_scale", "5")

    # Daily AI reply counters: what the limits are checked against.

    def replies_today(self, chat_id: int | None = None) -> int:
        """In one chat, or in all of them together."""
        if chat_id is None:
            row = self.db.execute("SELECT SUM(count) FROM replies WHERE day = ?", (today(),)).fetchone()
        else:
            row = self.db.execute(
                "SELECT count FROM replies WHERE day = ? AND chat_id = ?", (today(), chat_id),
            ).fetchone()
        return (row[0] if row else 0) or 0

    def count_reply(self, chat_id: int) -> None:
        self.db.execute(
            "INSERT INTO replies (day, chat_id, count) VALUES (?, ?, 1) "
            "ON CONFLICT (day, chat_id) DO UPDATE SET count = count + 1",
            (today(), chat_id),
        )

    def reset_replies(self, chat_id: int) -> None:
        self.db.execute("DELETE FROM replies WHERE day = ? AND chat_id = ?", (today(), chat_id))

    # Reports waiting for a conversation to go quiet: survive a restart.

    def set_report_due(self, chat_id: int, due_at: float) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO pending_reports (chat_id, due_at) VALUES (?, ?)", (chat_id, due_at),
        )

    def drop_report_due(self, chat_id: int) -> None:
        self.db.execute("DELETE FROM pending_reports WHERE chat_id = ?", (chat_id,))

    def reports_due(self) -> list[tuple[int, float]]:
        return self.db.execute("SELECT chat_id, due_at FROM pending_reports").fetchall()

    def add_report(self, chat_id: int, label: str, reason: str, text: str) -> None:
        self.db.execute(
            "INSERT INTO reports (ts, chat_id, label, reason, text) VALUES (?, ?, ?, ?, ?)",
            (time.time(), chat_id, label, reason, text),
        )

    # Small things to remember, e.g. when the last backup went out.

    def get_meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))

    # Drafts.

    def save_draft(
        self, chat_id: int, label: str, text: str, reply_to: int | None, context: int,
        draft_id: int | None = None,
    ) -> int:
        """A new draft, or another version of draft_id. Returns its id."""
        if draft_id is not None:
            self.db.execute("DELETE FROM drafts WHERE id = ?", (draft_id,))
        cursor = self.db.execute(
            "INSERT INTO drafts (id, ts, chat_id, label, text, reply_to, context) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (draft_id, time.time(), chat_id, label, text, reply_to, context),
        )
        return cursor.lastrowid

    def get_draft(self, draft_id: int) -> Draft | None:
        row = self.db.execute(
            "SELECT id, chat_id, label, text, reply_to, context FROM drafts WHERE id = ?", (draft_id,),
        ).fetchone()
        return Draft(*row) if row else None

    def drop_draft(self, draft_id: int) -> None:
        self.db.execute("DELETE FROM drafts WHERE id = ?", (draft_id,))

    def list_drafts(self) -> list[Draft]:
        rows = self.db.execute(
            "SELECT id, chat_id, label, text, reply_to, context FROM drafts ORDER BY id DESC",
        ).fetchall()
        return [Draft(*row) for row in rows]

    def recent_reports(self, limit: int = 30) -> list[tuple[float, int, str, str, str]]:
        """ts, chat id, label, reason, text; the newest first."""
        return self.db.execute(
            "SELECT ts, chat_id, label, reason, text FROM reports ORDER BY id DESC LIMIT ?", (limit,),
        ).fetchall()

    # Memes and their votes: a score from 1 to 10 and the joke button, one
    # of each per person; a new click changes the score.

    def add_meme(
        self, token: int, chat_id: int, meme_id: int, author_id: int | None, author: str,
        ts: float | None = None, media_id: int | None = None, repeat_of: int | None = None, kind: str = "meme",
    ) -> None:
        """media_id: the photo's or the file's id, to spot the same meme again;
        repeat_of: the token of the meme this one repeats; kind: "meme", or
        "quote" for a joke up for the golden quotes."""
        self.db.execute(
            "INSERT OR REPLACE INTO memes (token, chat_id, meme_id, author_id, author, ts, media_id, repeat_of, kind) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (token, chat_id, meme_id, author_id, author, time.time() if ts is None else ts, media_id, repeat_of, kind),
        )

    def meme_kind(self, token: int) -> str | None:
        """"meme" or "quote"; None: no such rating."""
        row = self.db.execute("SELECT kind FROM memes WHERE token = ?", (token,)).fetchone()
        return row[0] if row else None

    def first_meme_with(self, chat_id: int, media_id: int) -> int | None:
        """The token of the first meme in a chat with this photo or file."""
        row = self.db.execute(
            "SELECT token FROM memes WHERE kind = 'meme' AND chat_id = ? AND media_id = ? ORDER BY ts LIMIT 1", (chat_id, media_id),
        ).fetchone()
        return row[0] if row else None

    def get_meme(self, token: int) -> tuple[int | None, float, int | None] | None:
        """Author id, when, the token it repeats; None: no such meme."""
        return self.db.execute("SELECT author_id, ts, repeat_of FROM memes WHERE token = ?", (token,)).fetchone()

    def set_meme_rich(self, token: int, rich: bool) -> None:
        """Whether the rating went out as a rich message (or as plain text)."""
        self.db.execute("UPDATE memes SET rich = ? WHERE token = ?", (int(rich), token))

    def meme_is_rich(self, token: int) -> bool | None:
        """None: no such meme."""
        row = self.db.execute("SELECT rich FROM memes WHERE token = ?", (token,)).fetchone()
        return None if row is None else bool(row[0])

    def set_meme_inline(self, token: int, inline_id: bytes) -> None:
        """The rating message's inline id (serialized), to edit it later."""
        self.db.execute("UPDATE memes SET inline_id = ? WHERE token = ?", (inline_id, token))

    def memes_to_close(self, before: float) -> list[tuple[int, bytes]]:
        """Open ratings older than a time whose message I can edit: token, inline id."""
        return self.db.execute(
            "SELECT token, inline_id FROM memes WHERE closed = 0 AND ts < ? AND inline_id IS NOT NULL", (before,),
        ).fetchall()

    def close_meme(self, token: int) -> None:
        self.db.execute("UPDATE memes SET closed = 1 WHERE token = ?", (token,))

    def meme_scores(self, token: int) -> dict[int, list[tuple[int, str]]]:
        """Score -> who gave it (user id, name), in the order they voted."""
        scores: dict[int, list[tuple[int, str]]] = {}
        for score, user_id, name in self.db.execute(
            "SELECT score, user_id, name FROM meme_votes WHERE token = ? AND score IS NOT NULL ORDER BY rowid",
            (token,),
        ):
            scores.setdefault(score, []).append((user_id, name or "кто-то"))
        return scores

    def vote_meme(self, token: int, user_id: int, score: int, name: str = "") -> None:
        self.db.execute(
            "INSERT INTO meme_votes (token, user_id, score, name) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (token, user_id) DO UPDATE SET score = excluded.score, name = excluded.name",
            (token, user_id, score, name),
        )

    def toggle_meme_joke(self, token: int, user_id: int, name: str = "", text: str = "") -> bool:
        """Returns whether the joke is now pressed by this person. text: what
        the button said, the joke changes from week to week."""
        self.db.execute(
            "INSERT INTO meme_votes (token, user_id, joke, name, joke_text) VALUES (?, ?, 1, ?, NULLIF(?, '')) "
            "ON CONFLICT (token, user_id) DO UPDATE SET joke = 1 - joke, "
            "name = CASE WHEN excluded.name != '' THEN excluded.name ELSE name END, "
            "joke_text = COALESCE(excluded.joke_text, joke_text)",
            (token, user_id, name, text),
        )
        row = self.db.execute(
            "SELECT joke FROM meme_votes WHERE token = ? AND user_id = ?", (token, user_id),
        ).fetchone()
        return bool(row[0])

    def meme_tally(self, token: int) -> tuple[float | None, int, int]:
        """The average score (None: no scores yet), how many scored, how many pressed the joke."""
        avg, voters, jokes = self.db.execute(
            "SELECT AVG(score), COUNT(score), COALESCE(SUM(joke), 0) FROM meme_votes WHERE token = ?", (token,),
        ).fetchone()
        return avg, voters, jokes

    def best_memes(
        self, chat_id: int, since: float, limit: int = 3, min_voters: int = 1,
    ) -> list[tuple[int, str, float, int]]:
        """Memes scored by at least min_voters since a time, the best first:
        meme id, author, average, voters."""
        return self.db.execute(
            "SELECT m.meme_id, m.author, AVG(v.score), COUNT(v.score) FROM memes m "
            "JOIN meme_votes v ON v.token = m.token AND v.score IS NOT NULL "
            "WHERE m.kind = 'meme' AND m.chat_id = ? AND m.ts >= ? GROUP BY m.token HAVING COUNT(v.score) >= ? "
            "ORDER BY AVG(v.score) DESC, COUNT(v.score) DESC, m.ts LIMIT ?",
            (chat_id, since, min_voters, limit),
        ).fetchall()

    def best_meme_authors(self, chat_id: int, since: float, limit: int = 3) -> list[tuple[str, float, int]]:
        """Authors by the average of their memes' averages: author, average, scored memes."""
        return self.db.execute(
            "SELECT MAX(author), AVG(score), COUNT(*) FROM ("
            "  SELECT m.author_id, m.author, AVG(v.score) AS score FROM memes m "
            "  JOIN meme_votes v ON v.token = m.token AND v.score IS NOT NULL "
            "  WHERE m.kind = 'meme' AND m.chat_id = ? AND m.ts >= ? GROUP BY m.token"
            ") GROUP BY COALESCE(author_id, author) ORDER BY AVG(score) DESC, COUNT(*) DESC LIMIT ?",
            (chat_id, since, limit),
        ).fetchall()

    # Nominations for the weekly top.

    def meme_voters(self, chat_id: int, since: float, min_votes: int = 3) -> list[tuple[str, float, int]]:
        """Who scored at least min_votes memes: name, the average they give, how many."""
        return self.db.execute(
            "SELECT MAX(v.name), AVG(v.score), COUNT(*) FROM meme_votes v JOIN memes m ON m.token = v.token "
            "WHERE m.kind = 'meme' AND m.chat_id = ? AND m.ts >= ? AND v.score IS NOT NULL "
            "GROUP BY v.user_id HAVING COUNT(*) >= ? ORDER BY AVG(v.score)",
            (chat_id, since, min_votes),
        ).fetchall()

    def joke_magnet(self, chat_id: int, since: float) -> tuple[str, int] | None:
        """The author whose memes got the joke button the most: author, presses."""
        return self.db.execute(
            "SELECT MAX(m.author), SUM(v.joke) FROM memes m JOIN meme_votes v ON v.token = m.token "
            "WHERE m.kind = 'meme' AND m.chat_id = ? AND m.ts >= ? GROUP BY COALESCE(m.author_id, m.author) "
            "HAVING SUM(v.joke) > 0 ORDER BY SUM(v.joke) DESC LIMIT 1",
            (chat_id, since),
        ).fetchone()

    def top_reposter(self, chat_id: int, since: float) -> tuple[str, int] | None:
        """Who posted the most memes the chat had already seen: author, how many."""
        return self.db.execute(
            "SELECT MAX(author), COUNT(*) FROM memes WHERE kind = 'meme' AND chat_id = ? AND ts >= ? AND repeat_of IS NOT NULL "
            "GROUP BY COALESCE(author_id, author) ORDER BY COUNT(*) DESC LIMIT 1",
            (chat_id, since),
        ).fetchone()

    # All-time stats (".stats").

    def meme_totals(self, chat_id: int, since: float = 0) -> tuple[int, int, int, int]:
        """Memes, repeats among them, scores given, joke presses."""
        memes, repeats = self.db.execute(
            "SELECT COUNT(*), COUNT(repeat_of) FROM memes WHERE kind = 'meme' AND chat_id = ? AND ts >= ?", (chat_id, since),
        ).fetchone()
        scores, jokes = self.db.execute(
            "SELECT COUNT(v.score), COALESCE(SUM(v.joke), 0) FROM meme_votes v JOIN memes m ON m.token = v.token "
            "WHERE m.kind = 'meme' AND m.chat_id = ? AND m.ts >= ?",
            (chat_id, since),
        ).fetchone()
        return memes, repeats, scores, jokes

    def joke_pressers(
        self, chat_id: int, since: float = 0, until: float = float("inf"),
    ) -> list[tuple[str, str, int]]:
        """Who pressed the joke button and how many times, for each text it had:
        text ("": not saved), name, presses; the oldest text first, the most
        presses first within it. The name comes from any vote of theirs: old
        presses were saved without one."""
        return self.db.execute(
            "SELECT text, name, presses FROM ("
            "  SELECT COALESCE(v.joke_text, '') AS text, "
            "  COALESCE(NULLIF((SELECT MAX(name) FROM meme_votes n WHERE n.user_id = v.user_id), ''), 'кто-то') AS name, "
            "  SUM(v.joke) AS presses, MIN(MIN(m.ts)) OVER (PARTITION BY COALESCE(v.joke_text, '')) AS first "
            "  FROM meme_votes v JOIN memes m ON m.token = v.token "
            "  WHERE m.kind = 'meme' AND m.chat_id = ? AND m.ts >= ? AND m.ts < ? AND v.joke = 1 GROUP BY text, v.user_id"
            ") ORDER BY first, text, presses DESC, name",
            (chat_id, since, until),
        ).fetchall()

    def meme_authors(self, chat_id: int, since: float = 0, limit: int = 10) -> list[tuple[str, int, float | None]]:
        """Authors by how many memes they posted: author, memes, the average of
        their memes' averages (None: nobody scored them)."""
        return self.db.execute(
            "SELECT MAX(author), COUNT(*), AVG(score) FROM ("
            "  SELECT m.author_id, m.author, AVG(v.score) AS score FROM memes m "
            "  LEFT JOIN meme_votes v ON v.token = m.token AND v.score IS NOT NULL "
            "  WHERE m.kind = 'meme' AND m.chat_id = ? AND m.ts >= ? GROUP BY m.token"
            ") GROUP BY COALESCE(author_id, author) ORDER BY COUNT(*) DESC, AVG(score) DESC LIMIT ?",
            (chat_id, since, limit),
        ).fetchall()

    def meme_raters(self, chat_id: int, since: float = 0, limit: int = 10) -> list[tuple[str, int, float]]:
        """Who scored memes the most: name, scores given, the average they give."""
        return self.db.execute(
            "SELECT COALESCE(NULLIF(MAX(v.name), ''), 'кто-то'), COUNT(*), AVG(v.score) "
            "FROM meme_votes v JOIN memes m ON m.token = v.token "
            "WHERE m.kind = 'meme' AND m.chat_id = ? AND m.ts >= ? AND v.score IS NOT NULL "
            "GROUP BY v.user_id ORDER BY COUNT(*) DESC, AVG(v.score) DESC LIMIT ?",
            (chat_id, since, limit),
        ).fetchall()

    # Tokens and money.

    # The golden quotes (bot.quotes): jokes nominated in a chat, rated like a
    # meme (the same token), and the ones that made it.

    def add_quote(
        self, token: int, chat_id: int, msg_id: int, author_id: int | None, author: str, author_username: str,
        text: str, context_author: str = "", context: str = "", said_at: float | None = None,
        nominator: str = "", gold: bool = False, nominator_id: int | None = None,
        media: str = "", file: str = "", thumb: str = "", video: tuple | None = None,
    ) -> bool:
        """False: this message is already nominated (or in the fund)."""
        now = time.time()
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO quotes (token, chat_id, msg_id, author_id, author, author_username, text, "
            "context_author, context, ts, said_at, nominator, gold, gold_ts, nominator_id, media, file, thumb, "
            "width, height, duration) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (token, chat_id, msg_id, author_id, author, author_username, text, context_author, context, now,
             now if said_at is None else said_at, nominator, int(gold), now if gold else None,
             nominator_id, media, file, thumb, *(video or (None, None, None))),
        )
        return cursor.rowcount > 0

    def quote_by_message(self, chat_id: int, msg_id: int) -> tuple[int, bool] | None:
        """Token, whether it's in the fund; None: never nominated."""
        row = self.db.execute(
            "SELECT token, gold FROM quotes WHERE chat_id = ? AND msg_id = ?", (chat_id, msg_id),
        ).fetchone()
        return (row[0], bool(row[1])) if row else None

    def make_gold(self, token: int, score: float | None = None, voters: int = 0, gold: bool = True) -> None:
        """A rated quote's verdict: into the fund or not, with its score."""
        # A quote keeps the time it first went in: that's its number in the fund.
        self.db.execute(
            "UPDATE quotes SET gold = ?, gold_ts = CASE WHEN ? THEN COALESCE(gold_ts, ?) END, score = ?, voters = ? "
            "WHERE token = ?",
            (int(gold), int(gold), time.time(), score, voters, token),
        )

    def quote(self, token: int) -> dict | None:
        """One quote by its token, every column by name (no number)."""
        cursor = self.db.execute("SELECT * FROM quotes WHERE token = ?", (token,))
        row = cursor.fetchone()
        return dict(zip([c[0] for c in cursor.description], row, strict=True)) if row else None

    def drop_quote(self, token: int) -> None:
        """A nomination whose vote never started: as if it never happened."""
        self.db.execute("DELETE FROM quotes WHERE token = ?", (token,))
        self.db.execute("DELETE FROM memes WHERE token = ?", (token,))

    def is_gold(self, token: int) -> bool:
        row = self.db.execute("SELECT gold FROM quotes WHERE token = ?", (token,)).fetchone()
        return bool(row and row[0])

    def gold_quotes(self, chat_id: int, since: float = 0) -> list[dict]:
        """The chat's fund, the oldest first: every column by name, plus its number in the fund."""
        cursor = self.db.execute(
            "SELECT * FROM quotes WHERE chat_id = ? AND gold = 1 ORDER BY gold_ts, token", (chat_id,),
        )
        names = [c[0] for c in cursor.description]
        rows = [dict(zip(names, row, strict=True)) | {"number": n} for n, row in enumerate(cursor.fetchall(), 1)]
        return [r for r in rows if r["gold_ts"] >= since]

    def fund_kinds(self, chat_id: int) -> dict[str, int]:
        """What the fund holds: kind ("" for text) -> how many."""
        return dict(self.db.execute(
            "SELECT media, COUNT(*) FROM quotes WHERE chat_id = ? AND gold = 1 GROUP BY media", (chat_id,),
        ).fetchall())

    def quote_authors(self, chat_id: int, since: float = 0, limit: int = 10) -> list[tuple[str, int]]:
        """Who has the most quotes in the fund: name, quotes."""
        return self.db.execute(
            "SELECT MAX(author), COUNT(*) FROM quotes WHERE chat_id = ? AND gold = 1 AND gold_ts >= ? "
            "GROUP BY COALESCE(author_id, author) ORDER BY COUNT(*) DESC, MAX(author) LIMIT ?",
            (chat_id, since, limit),
        ).fetchall()

    def person_quotes(self, chat_id: int, user_id: int) -> int:
        """How many of this person's quotes are in the fund."""
        return self.db.execute(
            "SELECT COUNT(*) FROM quotes WHERE chat_id = ? AND author_id = ? AND gold = 1", (chat_id, user_id),
        ).fetchone()[0]

    def person_memes(self, chat_id: int, user_id: int, since: float) -> tuple[int, float | None]:
        """This person's memes since a time: how many, the average of their averages."""
        return self.db.execute(
            "SELECT COUNT(*), AVG(score) FROM ("
            "  SELECT AVG(v.score) AS score FROM memes m "
            "  LEFT JOIN meme_votes v ON v.token = m.token AND v.score IS NOT NULL "
            "  WHERE m.kind = 'meme' AND m.chat_id = ? AND m.author_id = ? AND m.ts >= ? GROUP BY m.token"
            ")",
            (chat_id, user_id, since),
        ).fetchone()

    # Duels (bot.duel).

    def add_duel(
        self, chat_id: int, challenger_id: int, challenger: str, target_id: int, target: str,
        winner_id: int | None, outcome: str, weapon: str = "",
        challenger_roll: int | None = None, target_roll: int | None = None, ts: float | None = None,
    ) -> None:
        """outcome: "shot" (fought with dice), "draw" (no winner), "coward" (the
        target never answered) or "refused" (the target backed out): the
        challenger wins both."""
        self.db.execute(
            "INSERT INTO duels (ts, chat_id, challenger_id, challenger, target_id, target, winner_id, outcome, "
            "weapon, challenger_roll, target_roll) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (time.time() if ts is None else ts, chat_id, challenger_id, challenger, target_id, target,
             winner_id, outcome, weapon, challenger_roll, target_roll),
        )

    def save_pending_duel(
        self, chat_id: int, challenger_id: int, challenger: str, target_id: int, target: str,
        weapon: str, message_id: int, since: float,
    ) -> None:
        """A challenge waiting for an answer, so a restart doesn't lose it."""
        self.db.execute(
            "INSERT OR REPLACE INTO duel_pending (chat_id, challenger_id, challenger, target_id, target, weapon, "
            "message_id, since) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (chat_id, challenger_id, challenger, target_id, target, weapon, message_id, since),
        )

    def drop_pending_duel(self, chat_id: int) -> None:
        self.db.execute("DELETE FROM duel_pending WHERE chat_id = ?", (chat_id,))

    def pending_duels(self) -> list[tuple[int, int, str, int, str, str, int, float]]:
        """chat id, challenger id and name, target id and name, weapon, the
        challenge's message id, when it was made."""
        return self.db.execute(
            "SELECT chat_id, challenger_id, challenger, target_id, target, weapon, message_id, since "
            "FROM duel_pending",
        ).fetchall()

    def duel_table(self, chat_id: int, since: float = 0) -> list[tuple[int, str, int, int, int]]:
        """Each duelist: user id, name, wins, losses, times they chickened out;
        the most wins first."""
        rows: dict[int, list] = {}
        for c_id, c_name, t_id, t_name, winner_id, outcome in self.db.execute(
            "SELECT challenger_id, challenger, target_id, target, winner_id, outcome FROM duels "
            "WHERE chat_id = ? AND ts >= ? ORDER BY ts",
            (chat_id, since),
        ):
            for user_id, name in ((c_id, c_name), (t_id, t_name)):
                row = rows.setdefault(user_id, [user_id, name, 0, 0, 0])
                row[1] = name  # the latest name
                if winner_id is None:
                    continue  # a draw: nobody won, nobody lost
                if winner_id == user_id:
                    row[2] += 1
                else:
                    row[3] += 1
                    if outcome in ("coward", "refused"):
                        row[4] += 1
        return sorted(
            (tuple(r) for r in rows.values()), key=lambda r: (-r[2], r[3], r[1]),
        )

    def duel_streak(self, chat_id: int, user_id: int) -> int:
        """Wins in a row of this person's latest duels (draws don't count); 0
        if the latest was a loss."""
        streak = 0
        for (winner_id,) in self.db.execute(
            "SELECT winner_id FROM duels WHERE chat_id = ? AND ? IN (challenger_id, target_id) "
            "AND winner_id IS NOT NULL ORDER BY ts DESC, id DESC",
            (chat_id, user_id),
        ):
            if winner_id != user_id:
                break
            streak += 1
        return streak

    # Bets (bot.bets).

    def _bet(self, where: str, args: tuple) -> Bet | None:
        row = self.db.execute(f"SELECT {BET_COLUMNS} FROM bets WHERE {where}", args).fetchone()
        if row is None:
            return None
        bet = Bet(*row)
        bet.locked, bet.owner_judged = bool(bet.locked), bool(bet.owner_judged)
        return bet

    def add_bet(
        self, chat_id: int, author_id: int, author: str, text: str, stake: str, source_id: int,
        ts: float | None = None,
    ) -> Bet:
        """A new bet with the next number in its chat; its author believes in it."""
        ts = time.time() if ts is None else ts
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            (number,) = self.db.execute(
                "SELECT COALESCE(MAX(number), 0) + 1 FROM bets WHERE chat_id = ?", (chat_id,),
            ).fetchone()
            bet_id = self.db.execute(
                "INSERT INTO bets (chat_id, number, ts, author_id, author, text, stake) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (chat_id, number, ts, author_id, author, text, stake),
            ).lastrowid
            self.db.execute(
                "INSERT INTO bet_votes (bet_id, user_id, name, side, ts) VALUES (?, ?, ?, 1, ?)",
                (bet_id, author_id, author, ts),
            )
            self.db.execute(
                "INSERT OR REPLACE INTO bet_messages (chat_id, message_id, bet_id) VALUES (?, ?, ?)",
                (chat_id, source_id, bet_id),
            )
        return self.get_bet(bet_id)

    def drop_bet(self, bet_id: int) -> None:
        with self.db:
            self.db.execute("BEGIN")
            for table, column in (("bet_votes", "bet_id"), ("bet_messages", "bet_id"), ("bets", "id")):
                self.db.execute(f"DELETE FROM {table} WHERE {column} = ?", (bet_id,))

    def get_bet(self, bet_id: int) -> Bet | None:
        return self._bet("id = ?", (bet_id,))

    def bet_by_number(self, chat_id: int, number: int) -> Bet | None:
        return self._bet("chat_id = ? AND number = ?", (chat_id, number))

    def bet_by_message(self, chat_id: int, message_id: int) -> Bet | None:
        """The bet a message belongs to: the bet itself or one of its cards."""
        return self._bet(
            "id = (SELECT bet_id FROM bet_messages WHERE chat_id = ? AND message_id = ?)", (chat_id, message_id),
        )

    def link_bet_message(self, chat_id: int, message_id: int, bet_id: int) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO bet_messages (chat_id, message_id, bet_id) VALUES (?, ?, ?)",
            (chat_id, message_id, bet_id),
        )

    def set_bet_card(self, bet_id: int, message_id: int, ts: float) -> None:
        """The bet's latest card: the one to edit."""
        row = self.db.execute("SELECT chat_id FROM bets WHERE id = ?", (bet_id,)).fetchone()
        if row is None:
            return
        self.db.execute("UPDATE bets SET card_id = ?, card_ts = ? WHERE id = ?", (message_id, ts, bet_id))
        self.link_bet_message(row[0], message_id, bet_id)

    def set_bet_remark(
        self, bet_id: int, remark: str, odds: tuple[float, float] | None = None,
    ) -> None:
        """The bookmaker's comment and line."""
        yes, no = odds or (None, None)
        self.db.execute(
            "UPDATE bets SET remark = ?, odds_yes = ?, odds_no = ? WHERE id = ?", (remark, yes, no, bet_id),
        )

    def vote_bet(self, bet_id: int, user_id: int, name: str, side: bool) -> bool:
        """False: the bet takes no votes (closed, locked) or the vote is the same."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.db.execute("SELECT status, locked FROM bets WHERE id = ?", (bet_id,)).fetchone()
            if row is None or row[0] != "open" or row[1]:
                return False
            old = self.db.execute(
                "SELECT side FROM bet_votes WHERE bet_id = ? AND user_id = ?", (bet_id, user_id),
            ).fetchone()
            if old is not None and bool(old[0]) == side:
                return False
            self.db.execute(
                "INSERT OR REPLACE INTO bet_votes (bet_id, user_id, name, side, ts) VALUES (?, ?, ?, ?, ?)",
                (bet_id, user_id, name, int(side), time.time()),
            )
        return True

    def bet_votes(self, bet_id: int) -> list[tuple[int, str, bool, float | None]]:
        """user id, name, side (True: believes), points once it's settled; in order."""
        return [
            (user_id, name, bool(side), points)
            for user_id, name, side, points in self.db.execute(
                "SELECT user_id, name, side, points FROM bet_votes WHERE bet_id = ? ORDER BY ts, rowid", (bet_id,),
            )
        ]

    def lock_bet(self, bet_id: int) -> bool:
        cursor = self.db.execute(
            "UPDATE bets SET locked = 1 WHERE id = ? AND status = 'open' AND locked = 0", (bet_id,),
        )
        return cursor.rowcount > 0

    def close_bet(
        self, bet_id: int, status: str, closed_by: str, rejudge: bool = False, owner: bool = False,
        ts: float | None = None,
    ) -> bool:
        """status: won, lost or cancelled. With rejudge, turns a settled bet
        the other way (it keeps the day it was settled). False: nothing to
        change (lost a race, the same verdict).

        Points as at a bookmaker's, a stake of one: a winner gets the odds of
        their side less the stake, a loser loses the stake. Only a bet both
        sides were in pays: one nobody argued with counts for nobody."""
        ts = time.time() if ts is None else ts
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if rejudge:
                cursor = self.db.execute(
                    "UPDATE bets SET status = ?, closed_by = ?, owner_judged = owner_judged OR ? "
                    "WHERE id = ? AND status IN ('won', 'lost') AND status != ?",
                    (status, closed_by, int(owner), bet_id, status),
                )
            else:
                cursor = self.db.execute(
                    "UPDATE bets SET status = ?, closed_ts = ?, closed_by = ?, owner_judged = ? "
                    "WHERE id = ? AND status = 'open'",
                    (status, ts, closed_by, int(owner), bet_id),
                )
            if cursor.rowcount == 0:
                return False
            if status == "cancelled":
                self.db.execute("UPDATE bet_votes SET points = NULL WHERE bet_id = ?", (bet_id,))
                return True
            won = status == "won"
            yes, no = self.db.execute(
                "SELECT COALESCE(SUM(side), 0), COUNT(*) - COALESCE(SUM(side), 0) FROM bet_votes WHERE bet_id = ?",
                (bet_id,),
            ).fetchone()
            if not yes or not no:
                self.db.execute("UPDATE bet_votes SET points = NULL WHERE bet_id = ?", (bet_id,))
                return True
            odds = self.get_bet(bet_id).odds[0 if won else 1]
            self.db.execute(
                "UPDATE bet_votes SET points = CASE WHEN side = ? THEN ? ELSE -1 END WHERE bet_id = ?",
                (int(won), round(odds - 1, 2), bet_id),
            )
        return True

    def open_bets(self, chat_id: int, limit: int = 15) -> list[tuple[Bet, int, int]]:
        """The chat's bets waiting for a verdict, the oldest first: the bet,
        how many believe, how many don't."""
        found = []
        for (bet_id,) in self.db.execute(
            "SELECT id FROM bets WHERE chat_id = ? AND status = 'open' ORDER BY number LIMIT ?", (chat_id, limit),
        ).fetchall():
            yes, no = self.db.execute(
                "SELECT COALESCE(SUM(side), 0), COUNT(*) - COALESCE(SUM(side), 0) FROM bet_votes WHERE bet_id = ?",
                (bet_id,),
            ).fetchone()
            found.append((self.get_bet(bet_id), yes, no))
        return found

    def bet_prophets(self, chat_id: int, since: float = 0.0) -> list[tuple[int, str, int, int, float]]:
        """Who guessed the settled bets: user id, the latest name, right, wrong,
        points; the most points first."""
        rows = self.db.execute(
            "SELECT v.user_id, "
            "  (SELECT v2.name FROM bet_votes v2 JOIN bets b2 ON b2.id = v2.bet_id "
            "   WHERE v2.user_id = v.user_id AND b2.chat_id = ? ORDER BY v2.ts DESC LIMIT 1), "
            "  SUM(v.points > 0), SUM(v.points < 0), ROUND(SUM(v.points), 2) "
            "FROM bet_votes v JOIN bets b ON b.id = v.bet_id "
            "WHERE b.chat_id = ? AND b.status IN ('won', 'lost') AND b.closed_ts >= ? AND v.points IS NOT NULL "
            "GROUP BY v.user_id",
            (chat_id, chat_id, since),
        ).fetchall()
        return sorted(rows, key=lambda r: (-r[4], -r[2], r[1]))

    def bet_counts(self, chat_id: int, since: float = 0.0) -> tuple[int, int]:
        """Bets made since then, bets open now."""
        made = self.db.execute("SELECT COUNT(*) FROM bets WHERE chat_id = ? AND ts >= ?", (chat_id, since)).fetchone()
        waiting = self.db.execute(
            "SELECT COUNT(*) FROM bets WHERE chat_id = ? AND status = 'open'", (chat_id,),
        ).fetchone()
        return made[0], waiting[0]

    def add_usage(
        self, model: str, kind: str, usage: Usage, cost: float, chat_id: int | None = None,
    ) -> None:
        """kind: what the request was for, e.g. "reply" or "report"."""
        self.db.execute(
            "INSERT INTO usage (ts, day, chat_id, model, kind, input, output, cache_read, cache_write, cost) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (time.time(), today(), chat_id, model, kind, usage.input, usage.output,
             usage.cache_read, usage.cache_write, cost),
        )

    def spend(self, since: str) -> list[tuple[str, int, int, int, float]]:
        """Per model since a day (inclusive): model, requests, input tokens
        (cached ones included), output tokens, $."""
        return self.db.execute(
            "SELECT model, COUNT(*), SUM(input + cache_read + cache_write), SUM(output), SUM(cost) "
            "FROM usage WHERE day >= ? GROUP BY model ORDER BY SUM(cost) DESC",
            (since,),
        ).fetchall()

    def top_chats(self, since: str, limit: int = 5) -> list[tuple[int, int, float]]:
        """The chats that cost the most: chat id, requests, $."""
        return self.db.execute(
            "SELECT chat_id, COUNT(*), SUM(cost) FROM usage WHERE day >= ? AND chat_id IS NOT NULL "
            "GROUP BY chat_id ORDER BY SUM(cost) DESC LIMIT ?",
            (since, limit),
        ).fetchall()


def format_usage(journal: Journal, labels: dict[int, str]) -> str:
    """The ".usage" answer: today and this month, by model, plus the costliest chats."""
    day = datetime.date.today()
    lines = []
    for title, since in (("Сегодня", day.isoformat()), ("С начала месяца", day.replace(day=1).isoformat())):
        rows = journal.spend(since)
        if not rows:
            lines.append(f"{title}: ничего")
            continue
        total = sum(r[4] for r in rows)
        lines.append(f"{title}: ${total:.4f}")
        for model, requests, tokens_in, tokens_out, cost in rows:
            lines.append(f"  {model}: {requests} запр., {tokens_in} / {tokens_out} ток., ${cost:.4f}")
    top = journal.top_chats(day.replace(day=1).isoformat())
    if top:
        lines.append("Дороже всех в этом месяце:")
        for chat_id, requests, cost in top:
            name = f"{labels.get(chat_id, '')} #{chat_id}".strip()
            lines.append(f"  {name}: {requests} запр., ${cost:.4f}")
    return "\n".join(lines)
