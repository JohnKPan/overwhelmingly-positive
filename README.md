# Overwhelmingly Positive

A browsable catalogue of every Steam game rated **Overwhelmingly Positive** (at least 95% positive across 500+ reviews), with filters by genre, tag, price and features, search, sorting and shuffle.

Live site: https://johnkpan.github.io/overwhelmingly-positive/

## How it's made

1. `python steam_op_search.py full` collects the games and their metadata from the Steam store and SteamSpy into `overwhelmingly_positive_full.csv` (about 45 minutes; responses are cached in `./cache`).
2. `python build_site.py` turns the CSV into `site/data.js`.
3. `site/index.html` is the whole website. Open it straight from disk, or push to `main` and the GitHub Actions workflow publishes `site/` to GitHub Pages.

Not affiliated with Valve. Game names and images belong to their owners.
