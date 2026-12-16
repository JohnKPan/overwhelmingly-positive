"""
Find every Steam game rated "Overwhelmingly Positive" and save it, with metadata, to a CSV.

Pipeline
  1. SteamSpy `request=all` (paged, 1000 apps/page, ~1 req/min)  -> candidate list with review counts
  2. Loose pre-filter on SteamSpy counts (they can lag Steam by a day or so)
  3. Steam IStoreBrowseService/GetItems (official, batched, no key) -> Steam's own review label
     Keep only games whose label is "Overwhelmingly Positive"
  4. Per confirmed game, in parallel:
       - Steam store appdetails  -> genres, categories, release date, price, metacritic, ...
       - SteamSpy appdetails     -> named user tags (with votes), owners, playtime, languages
  5. Write overwhelmingly_positive_games.csv

Every network response is cached under ./cache, so the script can be stopped and re-run
and it will pick up where it left off.  Delete ./cache to force a fresh pull.
"""

import csv
import json
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
CACHE = HERE / "cache"
OUT_CSV = HERE / "overwhelmingly_positive_games.csv"

UA = {"User-Agent": "steam-review-collector/1.0"}

# Pre-filter thresholds on SteamSpy counts. Steam's real rule is >=500 reviews and >=95% positive;
# we go looser here so games whose SteamSpy numbers are slightly stale are still checked against Steam.
PRE_MIN_REVIEWS = 400
PRE_MIN_PCT = 92.0

TARGET_LABEL = "Overwhelmingly Positive"

SPY_ALL_DELAY = 61      # SteamSpy: "all" is limited to 1 request / 60 s
SPY_DETAIL_DELAY = 1.05  # SteamSpy: 1 request / s for everything else
STORE_DELAY = 1.6       # Steam store appdetails: ~200 requests / 5 min
GETITEMS_BATCH = 50

session = requests.Session()
session.headers.update(UA)


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def cached_json(path: Path):
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            path.unlink()
    return None


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def get_json(url, params=None, tries=6, backoff=30):
    """GET with retries; backs off on 429/5xx and on non-JSON (rate-limit) pages."""
    for attempt in range(1, tries + 1):
        try:
            r = session.get(url, params=params, timeout=90)
            if r.status_code == 200:
                return r.json()
            log(f"  HTTP {r.status_code} from {url} (attempt {attempt})")
        except (requests.RequestException, ValueError) as e:
            log(f"  error from {url}: {e} (attempt {attempt})")
        time.sleep(backoff * attempt)
    return None


# ---------------------------------------------------------------- step 1: SteamSpy all
def steamspy_all():
    apps = {}
    page = 0
    while True:
        path = CACHE / "steamspy_all" / f"page_{page:04d}.json"
        data = cached_json(path)
        if data is None:
            log(f"SteamSpy all: fetching page {page}")
            data = get_json("https://steamspy.com/api.php", {"request": "all", "page": page}, backoff=65)
            if data is None:
                sys.exit(f"SteamSpy page {page} failed repeatedly; re-run later to resume.")
            save_json(path, data)
            if data:
                time.sleep(SPY_ALL_DELAY)
        if not data:
            break
        apps.update(data)
        page += 1
    log(f"SteamSpy all: {page} pages, {len(apps):,} apps")
    return apps


# ---------------------------------------------------------------- step 3: Steam GetItems
def steam_getitems(appids):
    out = {}
    todo = []
    for a in appids:
        c = cached_json(CACHE / "getitems" / f"{a}.json")
        if c is not None:
            out[a] = c
        else:
            todo.append(a)
    log(f"GetItems: {len(out):,} cached, {len(todo):,} to fetch")
    for i in range(0, len(todo), GETITEMS_BATCH):
        chunk = todo[i:i + GETITEMS_BATCH]
        inp = {
            "ids": [{"appid": a} for a in chunk],
            "context": {"language": "english", "country_code": "US"},
            "data_request": {
                "include_reviews": True,
                "include_basic_info": True,
                "include_release": True,
                "include_platforms": True,
                "include_tag_count": 20,
            },
        }
        data = get_json("https://api.steampowered.com/IStoreBrowseService/GetItems/v1/",
                        {"input_json": json.dumps(inp)})
        items = (data or {}).get("response", {}).get("store_items", [])
        got = {it.get("appid") or it.get("id"): it for it in items}
        for a in chunk:
            it = got.get(a, {"appid": a, "success": 0})
            save_json(CACHE / "getitems" / f"{a}.json", it)
            out[a] = it
        log(f"GetItems: {min(i + GETITEMS_BATCH, len(todo)):,}/{len(todo):,}")
        time.sleep(1.0)
    return out


# ---------------------------------------------------------------- step 4: per-game details
def fetch_store_details(appids, results):
    for n, a in enumerate(appids, 1):
        path = CACHE / "store_appdetails" / f"{a}.json"
        d = cached_json(path)
        if d is None:
            raw = get_json("https://store.steampowered.com/api/appdetails",
                           {"appids": a, "cc": "us", "l": "english"}, backoff=60)
            entry = (raw or {}).get(str(a), {})
            d = entry.get("data", {}) if entry.get("success") else {}
            save_json(path, d)
            time.sleep(STORE_DELAY)
        results[a] = d
        if n % 50 == 0 or n == len(appids):
            log(f"store appdetails: {n:,}/{len(appids):,}")


def fetch_spy_details(appids, results):
    for n, a in enumerate(appids, 1):
        path = CACHE / "steamspy_appdetails" / f"{a}.json"
        d = cached_json(path)
        if d is None:
            d = get_json("https://steamspy.com/api.php", {"request": "appdetails", "appid": a}) or {}
            save_json(path, d)
            time.sleep(SPY_DETAIL_DELAY)
        results[a] = d
        if n % 100 == 0 or n == len(appids):
            log(f"SteamSpy appdetails: {n:,}/{len(appids):,}")


# ---------------------------------------------------------------- helpers
def join(items, key="description"):
    return "; ".join(str(x.get(key, "")).strip() for x in (items or []) if x.get(key))


def ts_to_date(ts):
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d") if ts else ""
    except (TypeError, ValueError, OSError):
        return ""


def clean(text):
    return " ".join(str(text or "").split())


# ---------------------------------------------------------------- main
def main():
    spy = steamspy_all()

    candidates = []
    for k, v in spy.items():
        pos, neg = int(v.get("positive") or 0), int(v.get("negative") or 0)
        tot = pos + neg
        if tot >= PRE_MIN_REVIEWS and pos * 100.0 / tot >= PRE_MIN_PCT:
            candidates.append(int(k))
    log(f"Pre-filter: {len(candidates):,} candidates (>= {PRE_MIN_REVIEWS} reviews, >= {PRE_MIN_PCT}% on SteamSpy)")

    items = steam_getitems(candidates)

    confirmed = []
    for a in candidates:
        it = items.get(a, {})
        summ = (it.get("reviews") or {}).get("summary_filtered") or {}
        # item "type" 0 == game (excludes DLC, soundtracks, software, etc.)
        if it.get("success") == 1 and it.get("type", 0) == 0 and summ.get("review_score_label") == TARGET_LABEL:
            confirmed.append(a)
    log(f"Confirmed by Steam as '{TARGET_LABEL}': {len(confirmed):,} games")

    store, spyd = {}, {}
    t1 = threading.Thread(target=fetch_store_details, args=(confirmed, store))
    t2 = threading.Thread(target=fetch_spy_details, args=(confirmed, spyd))
    t1.start(); t2.start(); t1.join(); t2.join()

    rows = []
    for a in confirmed:
        it, st, sp = items[a], store.get(a, {}), spyd.get(a, {})
        summ = it["reviews"]["summary_filtered"]
        sp_base = spy.get(str(a), {})
        tags = sp.get("tags") or {}
        tag_names = list(tags.keys()) if isinstance(tags, dict) else []
        price = st.get("price_overview") or {}
        plat = st.get("platforms") or {}
        rel = st.get("release_date") or {}
        meta = st.get("metacritic") or {}
        basic = it.get("basic_info") or {}
        rows.append({
            "appid": a,
            "name": st.get("name") or it.get("name") or sp_base.get("name", ""),
            "review_label": summ.get("review_score_label", ""),
            "percent_positive": summ.get("percent_positive", ""),
            "review_count": summ.get("review_count", ""),
            "genres": join(st.get("genres")) or sp.get("genre", ""),
            "top_tags": "; ".join(tag_names[:10]),
            "all_tags": "; ".join(f"{k} ({v})" for k, v in tags.items()) if isinstance(tags, dict) else "",
            "categories": join(st.get("categories")),
            "developers": "; ".join(st.get("developers") or []) or sp_base.get("developer", ""),
            "publishers": "; ".join(st.get("publishers") or []) or sp_base.get("publisher", ""),
            "franchises": join(basic.get("franchises"), "name"),
            "release_date": rel.get("date") or ts_to_date((it.get("release") or {}).get("steam_release_date")),
            "coming_soon": rel.get("coming_soon", ""),
            "is_free": st.get("is_free", ""),
            "price_usd": price.get("final_formatted", "Free" if st.get("is_free") else ""),
            "initial_price_usd": price.get("initial_formatted", ""),
            "discount_pct": price.get("discount_percent", ""),
            "windows": plat.get("windows", ""),
            "mac": plat.get("mac", ""),
            "linux": plat.get("linux", ""),
            "metacritic_score": meta.get("score", ""),
            "required_age": st.get("required_age", ""),
            "controller_support": st.get("controller_support", ""),
            "achievements_total": (st.get("achievements") or {}).get("total", ""),
            "steam_recommendations": (st.get("recommendations") or {}).get("total", ""),
            "owners_estimate": sp.get("owners") or sp_base.get("owners", ""),
            "avg_playtime_hours": round(int(sp.get("average_forever") or 0) / 60, 1),
            "median_playtime_hours": round(int(sp.get("median_forever") or 0) / 60, 1),
            "current_players_ccu": sp.get("ccu", ""),
            "languages": sp.get("languages", ""),
            "content_descriptors": clean((st.get("content_descriptors") or {}).get("notes")),
            "website": st.get("website") or "",
            "short_description": clean(st.get("short_description") or basic.get("short_description")),
            "store_url": f"https://store.steampowered.com/app/{a}/",
            "header_image": st.get("header_image", ""),
        })

    rows.sort(key=lambda r: (-int(r["percent_positive"] or 0), -int(r["review_count"] or 0)))
    with OUT_CSV.open("w", newline="", encoding="utf-8-sig") as f:  # utf-8-sig so Excel reads it correctly
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()) if rows else ["appid"])
        w.writeheader()
        w.writerows(rows)
    log(f"Wrote {len(rows):,} games to {OUT_CSV}")


if __name__ == "__main__":
    main()
