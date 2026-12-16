"""
Collect Steam's "AI Generated Content Disclosure" for every game in overwhelmingly_positive_full.csv.

    python fetch_ai_disclosures.py             ->  ai_disclosures.csv   (~1 hour the first time)
    python fetch_ai_disclosures.py --refresh   ->  re-check every game from scratch

Steam's APIs (store appdetails, IStoreBrowseService/GetItems) do not return this
disclosure; it only appears on the store page, in a section headed
"AI Generated Content Disclosure" followed by the developer's own text. So this script
downloads each store page and keeps just that section.

Saved results are reused, so a run only fetches games it has not checked yet:
  - every game is saved the moment it is checked, under ./cache/ai_disclosure
    (an interrupted run resumes there);
  - ai_disclosures.csv is rewritten every 50 games and at the end, and is read back on
    the next run, so the results survive even without ./cache (it is the copy kept in git).
After steam_op_search.py adds new games, a run checks only those. Use --refresh to
re-check everything, e.g. to catch disclosures developers added later.

ai_disclosures.csv columns:
  appid, name
  status         ok | unavailable (age-gated, region-locked or removed page)
  has_ai         True when the page has the disclosure section
  ai_disclosure  the developer's text (empty when there is none)

A game without the section has declared nothing; that is not proof that no AI was used.
"""

import csv
import html
import io
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

HERE = Path(__file__).resolve().parent
SRC = HERE / "overwhelmingly_positive_full.csv"
OUT = HERE / "ai_disclosures.csv"
CACHE = HERE / "cache" / "ai_disclosure"
PAGE_URL = "https://store.steampowered.com/app/{}/"
DELAY = 1.3  # seconds between store page requests

HEADING = re.compile(r"<h2>\s*AI Generated Content Disclosure\s*</h2>(.*?)</div>", re.S | re.I)
BOILERPLATE = re.compile(r"^The developers describe how their game uses AI Generated Content like this:\s*", re.I)

session = requests.Session()
session.headers.update({"User-Agent": "steam-review-collector/1.0"})
# Pass Steam's age gate so mature games show their full page.
session.cookies.update({"birthtime": "0", "lastagecheckage": "1-0-1990", "wants_mature_content": "1"})


def log(msg):
    print(f"{datetime.now():%H:%M:%S} {msg}", flush=True)


def clean(fragment):
    text = re.sub(r"<br\s*/?>|</p>", "\n", fragment, flags=re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    lines = [re.sub(r"[ \t ]+", " ", ln).strip() for ln in text.splitlines()]
    text = "\n".join(ln for ln in lines if ln)
    return BOILERPLATE.sub("", text).strip()


def parse(appid, page, final_url):
    if f"/app/{appid}" not in final_url or "agecheck" in final_url or "apphub_AppName" not in page:
        return {"status": "unavailable", "has_ai": False, "text": ""}
    m = HEADING.search(page)
    return {"status": "ok", "has_ai": bool(m), "text": clean(m.group(1)) if m else ""}


def fetch(appid):
    url = PAGE_URL.format(appid)
    for attempt in range(1, 6):
        try:
            r = session.get(url, params={"l": "english", "cc": "us"}, timeout=30)
            if r.status_code in (429, 403) or r.status_code >= 500:
                raise requests.HTTPError(f"HTTP {r.status_code}")
            return parse(appid, r.text, r.url)
        except requests.RequestException as e:
            wait = 60 * attempt
            log(f"  {appid}: {e} (attempt {attempt}), waiting {wait}s")
            time.sleep(wait)
    raise RuntimeError(f"giving up on {appid}")


FIELDS = ["appid", "name", "status", "has_ai", "ai_disclosure"]


def write_atomic(path, text, encoding="utf-8"):
    """Write to a temp file, then swap it in, so an interrupted run never leaves half a file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding=encoding, newline="")
    tmp.replace(path)


def load_saved():
    """Results from earlier runs: ai_disclosures.csv first, then the per-game cache on top."""
    saved = {}
    if OUT.exists():
        with OUT.open(encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                saved[r["appid"]] = {"status": r["status"], "has_ai": r["has_ai"] == "True",
                                     "text": r["ai_disclosure"]}
    for f in CACHE.glob("*.json"):
        try:
            saved[f.stem] = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            pass  # damaged file: that game is simply checked again
    return saved


def save_csv(games, results):
    """Write every game that has a result, in the same order as the games CSV."""
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(FIELDS)
    for appid, name in games:
        if appid in results:
            r = results[appid]
            w.writerow([appid, name, r["status"], r["has_ai"], r["text"]])
    write_atomic(OUT, buf.getvalue(), encoding="utf-8-sig")


def main():
    refresh = "--refresh" in sys.argv[1:]
    with SRC.open(encoding="utf-8-sig", newline="") as f:
        games = [(r["appid"], r["name"]) for r in csv.DictReader(f)]
    CACHE.mkdir(parents=True, exist_ok=True)
    results = {} if refresh else load_saved()
    todo = [(a, n) for a, n in games if a not in results]
    log(f"{len(games):,} games: {len(games) - len(todo):,} already saved, {len(todo):,} to check")
    try:
        for i, (appid, name) in enumerate(todo, 1):
            if i > 1:
                time.sleep(DELAY)
            results[appid] = fetch(appid)
            write_atomic(CACHE / f"{appid}.json", json.dumps(results[appid], ensure_ascii=False))
            if i % 50 == 0:
                save_csv(games, results)
                n_ai = sum(r["has_ai"] for r in results.values())
                log(f"checked {i:,}/{len(todo):,} this run, {n_ai} with AI disclosure so far (saved)")
    finally:
        save_csv(games, results)  # keep whatever is known, even if the run stops early
    mine = [results[a] for a, _ in games if a in results]
    n_ai = sum(r["has_ai"] for r in mine)
    n_na = sum(r["status"] != "ok" for r in mine)
    log(f"Wrote {len(mine):,} games to {OUT.name}: {n_ai} with AI disclosure, {n_na} pages unavailable")


if __name__ == "__main__":
    sys.exit(main())
