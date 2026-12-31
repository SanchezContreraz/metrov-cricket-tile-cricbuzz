# metrov-cricket-tile-cricbuzz

Canary MetroV cricket tile feed backed by **Cricbuzz** (no CricketData API key / hit limit).

Keep [metrov-cricket-tile](https://github.com/SanchezContreraz/metrov-cricket-tile) pinned as the fallback tile.

```text
Cricbuzz (www.cricbuzz.com live + recent pages)
    → GitHub Actions every 5 minutes
    → docs/live.json on GitHub Pages
    → MetroV <data> + flip faces (MetroV poll still 15m)
```

## Why this repo

| | Old (`metrov-cricket-tile`) | This canary |
|---|---|---|
| Source | CricketData (100 hits/day) | Cricbuzz scrape (no key) |
| Actions cadence | Budget-limited skips | Every ~5 minutes |
| Rollback | — | Switch back to old MetroV tile |

MetroV still refreshes web data at most every **15 minutes**, so the tile will not become ball-by-ball live. Fresher Pages JSON mainly reduces Actions lag.

## Preference order

Same rules as the CricketData tile (`config/preferences.json`): India → MI → … LIVE first, else COMPLETED (intl → IPL; no domestic/WPL on front).

## One-time setup

### 1. Enable GitHub Pages

**Settings → Pages**

- Source: **Deploy from a branch**
- Branch: `main` / folder: `/docs`

Feed URL:

```text
https://sanchezcontreraz.github.io/metrov-cricket-tile-cricbuzz/live.json
```

### 2. Allow Actions

**Actions →** enable workflows if prompted. No repository secrets required.

### 3. Run once

**Actions → Update live.json → Run workflow**

Confirm `docs/live.json` updates (`"source": "cricbuzz"`).

### 4. MetroV tile

Paste `metrov/cricket-tile.xml` (URLs already point at this repo’s Pages feed).

Keep the old CricketData tile as backup.

## Local test

```bash
cd ~/Projects/metrov-cricket-tile-cricbuzz
python3 -m pip install -r requirements.txt
python3 scripts/build_live_json.py
cat docs/live.json
```

## Honest limits

- Unofficial Cricbuzz access; HTML/API shape can change and break the fetcher.
- GitHub Actions IPs may occasionally get blocked (403/429); the workflow leaves the last good `live.json` in place on failure.
- MetroV web refresh floor remains **15 minutes**.
- Preference matching is name/series heuristics — tune `config/preferences.json` if needed.

## Files

| Path | Role |
|------|------|
| `scripts/cricbuzz_fetch.py` | Cricbuzz live/recent fetch + normalize |
| `scripts/build_live_json.py` | Prefer, flatten, write `live.json` |
| `config/preferences.json` | Ranking rules |
| `docs/live.json` | Public flat feed |
| `metrov/cricket-tile.xml` | MetroV markup |
| `.github/workflows/update-live.yml` | Schedule + commit |
