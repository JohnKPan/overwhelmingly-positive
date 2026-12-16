"""
Find every Steam game rated "Overwhelmingly Positive" and write it, with metadata, to a CSV.

    python steam_op_search.py fast   ->  overwhelmingly_positive_fast.csv   (~2-3 min)
    python steam_op_search.py full   ->  overwhelmingly_positive_full.csv   (~45 min)

How it works
  1. Discovery: page through Steam's store search for games sorted by user reviews
     (100 results per request). The sort is not strictly by label, so it keeps going
     until EXTRA_EMPTY_PAGES pages in a row contain no "Overwhelmingly Positive" game.
  2. Confirmation + fast metadata: every game seen is checked with Steam's official
     IStoreBrowseService/GetItems endpoint (50 games per request). It returns Steam's
     own review labels, user tags, categories, developers, release date, price, etc.
     A game is kept when either label is "Overwhelmingly Positive":
       - all-languages label from GetItems (the "All Reviews" score), or
       - English-reviews label from the store search.
  3. Full mode only: per game, Steam's store appdetails (official genres, Metacritic,
     age rating, achievements, ...) and SteamSpy appdetails (owners, playtime, tag
     votes), fetched in parallel. These are cached under ./cache so an interrupted
     run resumes. Delete ./cache to force fresh data.
"""

import csv
import html
import json
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
CACHE = HERE / "cache"
TARGET = "Overwhelmingly Positive"

SEARCH_URL = "https://store.steampowered.com/search/results/"
GETITEMS_URL = "https://api.steampowered.com/IStoreBrowseService/GetItems/v1/"
TAGLIST_URL = "https://api.steampowered.com/IStoreService/GetTagList/v1/"
CATEGORIES_URL = "https://api.steampowered.com/IStoreBrowseService/GetStoreCategories/v1/"
APPDETAILS_URL = "https://store.steampowered.com/api/appdetails"
STEAMSPY_URL = "https://steamspy.com/api.php"

SEARCH_PAGE = 100
EXTRA_EMPTY_PAGES = 10   # stop after this many search pages in a row without an OP game
GETITEMS_BATCH = 50
STORE_DELAY = 1.6        # Steam store appdetails allows ~200 requests / 5 min
SPY_DELAY = 1.05         # SteamSpy allows 1 request / s

# Steam ELanguage ids (used by GetItems supported_languages)
LANGUAGES = {
    0: "English", 1: "German", 2: "French", 3: "Italian", 4: "Korean", 5: "Spanish - Spain",
    6: "Simplified Chinese", 7: "Traditional Chinese", 8: "Russian", 9: "Thai", 10: "Japanese",
    11: "Portuguese - Portugal", 12: "Polish", 13: "Danish", 14: "Dutch", 15: "Finnish",
    16: "Norwegian", 17: "Swedish", 18: "Hungarian", 19: "Czech", 20: "Romanian", 21: "Turkish",
    22: "Portuguese - Brazil", 23: "Bulgarian", 24: "Greek", 25: "Arabic", 26: "Ukrainian",
    27: "Spanish - Latin America", 28: "Vietnamese", 29: "Indonesian",
}
DECK = {0: "Unknown", 1: "Unsupported", 2: "Playable", 3: "Verified"}

session = requests.Session()
session.headers.update({"User-Agent": "steam-review-collector/1.0"})


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def get(url, params=None, tries=6, backoff=20, want_json=True):
    for attempt in range(1, tries + 1):
        try:
            r = session.get(url, params=params, timeout=90)
            if r.status_code == 200:
                return r.json() if want_json else r.text
            log(f"  HTTP {r.status_code} from {url} (attempt {attempt}/{tries})")
        except (requests.RequestException, ValueError) as e:
            log(f"  error from {url}: {e} (attempt {attempt}/{tries})")
        time.sleep(backoff * attempt)
    return None


def cached(path, fetch):
    """Return JSON cached at path, or call fetch(), cache and return it. Returns (data, was_cached)."""
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8")), True
        except json.JSONDecodeError:
            pass
    data = fetch()
    if data is not None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(path)
    return data, False


# ------------------------------------------------------------------ step 1: discovery
ROW_RE = re.compile(r'<a [^>]*data-ds-appid="([\d,]+)"')
LABEL_RE = re.compile(r'data-tooltip-html="([^"&]+)&lt;br&gt;(\d+)% of the ([\d,]+) user reviews')


def discover():
    seen, order, english = set(), [], {}
    start, empty_run, total_op = 0, 0, 0
    while True:
        data = get(SEARCH_URL, {"sort_by": "Reviews_DESC", "category1": 998, "infinite": 1,
                                "start": start, "count": SEARCH_PAGE, "cc": "us", "l": "english"})
        if data is None:
            sys.exit(f"Search failed at offset {start}; try again later.")
        page = data.get("results_html", "")
        starts = [m for m in ROW_RE.finditer(page)]
        if not starts:
            break
        page_op = 0
        for i, m in enumerate(starts):
            ids = m.group(1)
            if "," in ids:          # bundle/package row, not a single game
                continue
            block = page[m.start(): starts[i + 1].start() if i + 1 < len(starts) else len(page)]
            lab = LABEL_RE.search(block)
            a = int(ids)
            if lab:
                english[a] = {"review_score_label": lab.group(1), "percent_positive": int(lab.group(2)),
                              "review_count": int(lab.group(3).replace(",", ""))}
                if lab.group(1) == TARGET:
                    page_op += 1
            if a not in seen:
                seen.add(a)
                order.append(a)
        total_op += page_op
        empty_run = 0 if page_op else empty_run + 1
        log(f"search offset {start:>5}: {page_op:>3} OP on page (running total {total_op})")
        if empty_run >= EXTRA_EMPTY_PAGES:
            break
        start += SEARCH_PAGE
        time.sleep(0.5)
    log(f"Discovery: scanned {len(order):,} games, {total_op:,} labelled '{TARGET}' in English search")
    return order, english


# ------------------------------------------------------------------ step 2: GetItems
def get_items(appids):
    out = {}
    for i in range(0, len(appids), GETITEMS_BATCH):
        chunk = appids[i:i + GETITEMS_BATCH]
        inp = {
            "ids": [{"appid": a} for a in chunk],
            "context": {"language": "english", "country_code": "US"},
            "data_request": {
                "include_reviews": True, "include_basic_info": True, "include_release": True,
                "include_platforms": True, "include_tag_count": 20,
                "include_supported_languages": True, "include_assets": True,
            },
        }
        data = get(GETITEMS_URL, {"input_json": json.dumps(inp)})
        for it in (data or {}).get("response", {}).get("store_items", []):
            out[it.get("appid") or it.get("id")] = it
        log(f"GetItems: {min(i + GETITEMS_BATCH, len(appids)):,}/{len(appids):,}")
        time.sleep(0.5)
    return out


def lookups():
    tags = get(TAGLIST_URL, {"language": "english"}) or {}
    tag_names = {t["tagid"]: t["name"] for t in tags.get("response", {}).get("tags", [])}
    cats = get(CATEGORIES_URL, {"input_json": json.dumps({"language": "english"})}) or {}
    cat_names = {c["categoryid"]: c["display_name"] for c in cats.get("response", {}).get("categories", [])}
    return tag_names, cat_names


def label(it, which):
    return ((it.get("reviews") or {}).get(which) or {})


def is_op(it, eng):
    return it.get("success") == 1 and it.get("type", 0) == 0 and (
        label(it, "summary_filtered").get("review_score_label") == TARGET
        or eng.get("review_score_label") == TARGET)


# ------------------------------------------------------------------ helpers
def ts_date(ts):
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d") if ts else ""
    except (TypeError, ValueError, OSError):
        return ""


def clean(text):
    return " ".join(html.unescape(str(text or "")).split())


def names(ids, table):
    return "; ".join(table.get(i, str(i)) for i in ids or [])


def fast_row(a, it, eng, tag_names, cat_names):
    # English figures come from the store search (what an English-language store shows);
    # GetItems only returns a separate English summary for some games.
    allr, enr = label(it, "summary_filtered"), eng or label(it, "summary_language_specific")
    basic = it.get("basic_info") or {}
    plat = it.get("platforms") or {}
    cats = it.get("categories") or {}
    buy = it.get("best_purchase_option") or {}
    rel = it.get("release") or {}
    langs = it.get("supported_languages") or []
    tags = [t["tagid"] for t in sorted(it.get("tags") or [], key=lambda t: -t.get("weight", 0))]
    assets = it.get("assets") or {}
    fmt = assets.get("asset_url_format", "")
    header = ("https://shared.fastly.steamstatic.com/store_item_assets/" +
              fmt.replace("${FILENAME}", assets["header"])) if fmt and assets.get("header") else ""
    price = buy.get("formatted_final_price", "")
    if not price and it.get("is_free"):
        price = "Free"
    return {
        "appid": a,
        "name": it.get("name", ""),
        "review_label_all_languages": allr.get("review_score_label", ""),
        "percent_positive_all_languages": allr.get("percent_positive", ""),
        "review_count_all_languages": allr.get("review_count", ""),
        "review_label_english": enr.get("review_score_label", ""),
        "percent_positive_english": enr.get("percent_positive", ""),
        "review_count_english": enr.get("review_count", ""),
        "top_tags": "; ".join(tag_names.get(t, str(t)) for t in tags[:10]),
        "all_tags": "; ".join(tag_names.get(t, str(t)) for t in tags),
        "player_categories": names(cats.get("supported_player_categoryids"), cat_names),
        "feature_categories": names(cats.get("feature_categoryids"), cat_names),
        "controller_categories": names(cats.get("controller_categoryids"), cat_names),
        "developers": "; ".join(d.get("name", "") for d in basic.get("developers") or []),
        "publishers": "; ".join(p.get("name", "") for p in basic.get("publishers") or []),
        "franchises": "; ".join(f.get("name", "") for f in basic.get("franchises") or []),
        "release_date": ts_date(rel.get("steam_release_date") or rel.get("original_release_date")),
        "is_early_access": rel.get("is_early_access", False),
        "is_free": it.get("is_free", False),
        "price_usd": price,
        "discount_pct": buy.get("discount_pct", ""),
        "windows": plat.get("windows", False),
        "mac": plat.get("mac", False),
        "linux": plat.get("steamos_linux", False),
        "steam_deck": DECK.get(plat.get("steam_deck_compat_category"), ""),
        "vr_support": bool(plat.get("vr_support")),
        "languages": "; ".join(LANGUAGES.get(l.get("elanguage"), f"lang_{l.get('elanguage')}")
                               for l in langs if l.get("supported")),
        "full_audio_languages": "; ".join(LANGUAGES.get(l.get("elanguage"), f"lang_{l.get('elanguage')}")
                                          for l in langs if l.get("full_audio")),
        "short_description": clean(basic.get("short_description")),
        "store_url": f"https://store.steampowered.com/app/{a}/",
        "header_image": header,
    }


# ------------------------------------------------------------------ full-mode fetchers
def fetch_store(appids, out):
    for n, a in enumerate(appids, 1):
        def f():
            raw = get(APPDETAILS_URL, {"appids": a, "cc": "us", "l": "english"}, backoff=60)
            if raw is None:
                return None              # don't cache failures; a re-run will retry
            e = raw.get(str(a)) or {}
            return e.get("data", {}) if e.get("success") else {}
        d, hit = cached(CACHE / "store_appdetails" / f"{a}.json", f)
        out[a] = d or {}
        if not hit:
            time.sleep(STORE_DELAY)
        if n % 50 == 0 or n == len(appids):
            log(f"store appdetails: {n:,}/{len(appids):,}")


def fetch_spy(appids, out):
    for n, a in enumerate(appids, 1):
        d, hit = cached(CACHE / "steamspy_appdetails" / f"{a}.json",
                        lambda: get(STEAMSPY_URL, {"request": "appdetails", "appid": a}))
        out[a] = d or {}
        if not hit:
            time.sleep(SPY_DELAY)
        if n % 100 == 0 or n == len(appids):
            log(f"SteamSpy appdetails: {n:,}/{len(appids):,}")


def full_extra(st, sp):
    meta = st.get("metacritic") or {}
    price = st.get("price_overview") or {}
    tags = sp.get("tags") if isinstance(sp.get("tags"), dict) else {}
    return {
        "genres": "; ".join(g.get("description", "") for g in st.get("genres") or []) or sp.get("genre", ""),
        "store_categories": "; ".join(dict.fromkeys(c.get("description", "") for c in st.get("categories") or [])),
        "tag_votes": "; ".join(f"{k} ({v})" for k, v in tags.items()),
        "release_date_store": (st.get("release_date") or {}).get("date", ""),
        "initial_price_usd": price.get("initial_formatted", ""),
        "metacritic_score": meta.get("score", ""),
        "metacritic_url": meta.get("url", ""),
        "required_age": st.get("required_age", ""),
        "controller_support": st.get("controller_support", ""),
        "achievements_total": (st.get("achievements") or {}).get("total", ""),
        "dlc_count": len(st.get("dlc") or []),
        "content_descriptors": clean((st.get("content_descriptors") or {}).get("notes")),
        "website": st.get("website") or "",
        "owners_estimate": sp.get("owners", ""),
        "avg_playtime_hours": round(int(sp.get("average_forever") or 0) / 60, 1),
        "median_playtime_hours": round(int(sp.get("median_forever") or 0) / 60, 1),
        "avg_playtime_2weeks_hours": round(int(sp.get("average_2weeks") or 0) / 60, 1),
        "current_players_ccu": sp.get("ccu", ""),
        "about_the_game": clean(re.sub(r"<[^>]+>", " ", st.get("about_the_game") or ""))[:2000],
    }


# ------------------------------------------------------------------ main
def write_csv(path, rows):
    rows.sort(key=lambda r: (-int(r["percent_positive_all_languages"] or 0),
                             -int(r["review_count_all_languages"] or 0)))
    with path.open("w", newline="", encoding="utf-8-sig") as f:   # utf-8-sig: opens cleanly in Excel
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    log(f"Wrote {len(rows):,} games to {path.name}")


def main():
    mode = (sys.argv[1] if len(sys.argv) > 1 else "fast").lower()
    if mode not in ("fast", "full"):
        sys.exit("usage: python steam_op_search.py [fast|full]")

    scanned, english = discover()
    items = get_items(scanned)
    tag_names, cat_names = lookups()
    games = [a for a in scanned if a in items and is_op(items[a], english.get(a, {}))]
    log(f"Confirmed '{TARGET}' (all-language or English label): {len(games):,} games")

    rows = {a: fast_row(a, items[a], english.get(a), tag_names, cat_names) for a in games}

    if mode == "full":
        store, spy = {}, {}
        t1 = threading.Thread(target=fetch_store, args=(games, store))
        t2 = threading.Thread(target=fetch_spy, args=(games, spy))
        t1.start(); t2.start(); t1.join(); t2.join()
        for a in games:
            rows[a].update(full_extra(store.get(a, {}), spy.get(a, {})))

    write_csv(HERE / f"overwhelmingly_positive_{mode}.csv", list(rows.values()))


if __name__ == "__main__":
    main()
