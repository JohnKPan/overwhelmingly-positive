"""
Turn overwhelmingly_positive_full.csv into site/data.js for the static website in ./site.

    python build_site.py

data.js sets window.GAMES (an array, one compact record per game) and window.BUILT
(the CSV's modified date). Each game's first trailer comes from the store appdetails
cache that `steam_op_search.py full` leaves in ./cache; without it, games get no video.
It is a script rather than JSON so index.html also works
when opened straight from disk (file://), where fetch() is blocked.
"""

import csv
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
SRC = HERE / "overwhelmingly_positive_full.csv"
OUT = HERE / "site" / "data.js"
STORE_CACHE = HERE / "cache" / "store_appdetails"  # written by steam_op_search.py full

ADULT_TAGS = {"Sexual Content", "Hentai", "Nudity", "NSFW"}


def split(s):
    return [t.strip() for t in (s or "").split(";") if t.strip()]


def num(s, cast=float):
    try:
        return cast(s)
    except (TypeError, ValueError):
        return None


def price(row):
    if row["is_free"] == "True" or row["price_usd"] == "Free":
        return 0
    p = row["price_usd"].replace("$", "").replace(",", "")
    return num(p)


def first_movie(appid):
    """First trailer from the cached store appdetails: (HLS stream URL, thumbnail URL)."""
    f = STORE_CACHE / f"{appid}.json"
    if not f.exists():
        return None, None
    try:
        d = json.loads(f.read_text(encoding="utf-8"))
    except ValueError:
        return None, None
    if isinstance(d, dict) and len(d) == 1 and isinstance(next(iter(d.values())), dict):
        d = next(iter(d.values()))
    data = d.get("data", d) if isinstance(d, dict) else {}
    movies = data.get("movies") or [] if isinstance(data, dict) else []
    for m in movies:
        if m.get("hls_h264"):
            return m["hls_h264"], m.get("thumbnail")
    return None, None


def record(row):
    tags = split(row["all_tags"]) or split(row["top_tags"])
    video, poster = first_movie(row["appid"])
    players = split(row["player_categories"])
    return {
        "id": int(row["appid"]),
        "n": row["name"],
        "p": num(row["percent_positive_all_languages"], int),
        "r": num(row["review_count_all_languages"], int),
        "t": tags[:20],
        "g": split(row["genres"]),
        "d": row["release_date"],
        "$": price(row),
        "o": num(row["discount_pct"], int),
        "ea": row["is_early_access"] == "True",
        "sd": row["steam_deck"],
        "vr": row["vr_support"] == "True",
        "mp": "Multi-player" in players,
        "co": "Co-op" in players,
        "os": [k for k, c in (("win", "windows"), ("mac", "mac"), ("linux", "linux")) if row[c] == "True"],
        "dev": split(row["developers"]),
        "pub": split(row["publishers"]),
        "s": row["short_description"],
        "img": row["header_image"],
        "mc": num(row["metacritic_score"], int),
        "pt": num(row["median_playtime_hours"]),
        "ow": row["owners_estimate"],
        "x": bool(ADULT_TAGS & set(tags)),
        "v": video,
        "vp": poster,
    }


def main():
    with SRC.open(encoding="utf-8-sig", newline="") as f:
        games = [record(r) for r in csv.DictReader(f)]
    built = datetime.fromtimestamp(SRC.stat().st_mtime).strftime("%Y-%m-%d")
    OUT.parent.mkdir(exist_ok=True)
    body = ",\n".join(json.dumps(g, ensure_ascii=False, separators=(",", ":")) for g in games)
    OUT.write_text(f'window.BUILT="{built}";\nwindow.GAMES=[\n{body}\n];\n', encoding="utf-8")
    print(f"Wrote {len(games):,} games to {OUT} ({OUT.stat().st_size / 1e6:.1f} MB)")

    # Version the data.js URL in index.html so browsers don't keep a stale cached copy.
    version = hashlib.sha1(OUT.read_bytes()).hexdigest()[:10]
    page = OUT.parent / "index.html"
    html = page.read_text(encoding="utf-8")
    new = re.sub(r'src="data\.js(\?v=[^"]*)?"', f'src="data.js?v={version}"', html)
    if new != html:
        page.write_text(new, encoding="utf-8")
        print(f"index.html now loads data.js?v={version}")


if __name__ == "__main__":
    main()
