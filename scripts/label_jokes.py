"""Labels old joke presses (saved before the button's text was) by when the
meme came: the joke changes from week to week, after the weekly top.

    python label_jokes.py assistant.db "TEXT1" 2026-11-08T14:00 "TEXT2" 2026-11-15T14:00 "TEXT3"

Each text holds until the next date (Europe/Berlin), the last one until now.
Presses that have a text already are left alone. On the server, after the
deploy (the bot adds the column), from the repo:

    docker compose exec -T bot python - data/assistant.db ... < scripts/label_jokes.py
"""
import datetime, sqlite3, sys
from zoneinfo import ZoneInfo

db, *rest = sys.argv[1:]
texts, dates = rest[0::2], rest[1::2]
tz = ZoneInfo("Europe/Berlin")
bounds = [0.0] + [datetime.datetime.fromisoformat(d).replace(tzinfo=tz).timestamp() for d in dates] + [1e12]
con = sqlite3.connect(db)
for text, start, end in zip(texts, bounds, bounds[1:]):
    n = con.execute(
        "UPDATE meme_votes SET joke_text = ? WHERE joke = 1 AND joke_text IS NULL AND token IN "
        "(SELECT token FROM memes WHERE ts >= ? AND ts < ?)", (text, start, end),
    ).rowcount
    print(f"{text!r}: {n} presses")
con.commit()
