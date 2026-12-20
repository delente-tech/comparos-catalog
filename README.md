# compares-ingest

Product ingestion pipeline for compares.in. A standalone Python project that talks to the NestJS backend only through its API.

## Setup

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env          # set DATABASE_URL, API_*, AI_* and SCHEDULE_* values
.venv/bin/python -m jobs.run init-db
```

On a server, see [DEPLOY.md](DEPLOY.md) (UAT with MySQL). `init-db` creates every table there too; `migrations/001_product_ingest.mysql.sql` is the same SQL if a DBA must run it by hand.

Logs: every command prints timestamped log lines to the terminal (stderr). `LOG_LEVEL=DEBUG` in `.env` shows every request.

## Commands

```bash
python -m jobs.run init-db
python -m jobs.run status --category mobile
python -m jobs.run run --category mobile     # Phase 2+
python -m pytest -q
```

## Status flow

```
discovered → exists (skip) / needs_update / new
new → raw → clean → published
any step → failed / needs_review
```

## Dashboard

```bash
python -m jobs.dashboard          # http://127.0.0.1:8765
```

Read-only page showing the next scheduled run (from `.env`), the last and current run, alerts, status counts, run history, and every product
with its cleaned specs. Every `jobs.run` command records itself in the `ingest_runs` table
(`--trigger cron` for scheduled runs). It binds to localhost only; if you expose it on a server
with `--host 0.0.0.0`, put a login in front of it.

## Automatic runs (Phase 8)

Each category has its own schedule, set **only in `.env`** as a cron expression:

```
SCHEDULE_MOBILE="0 3 */3 * *"          # 03:00 every 3rd day (server-local time)
SCHEDULE_MOBILE_ARGS="--push-limit 20" # optional extra args for that run
SCHEDULE_TV="0 4 * * 1"                # later categories: their own line
```

One crontab line checks every `SCHEDULER_TICK_MINUTES` (default 10) what is due and starts it;
it reads `.env` each time, so changing an interval needs no crontab edit.

```bash
python -m jobs.scheduler status      # schedules, next run, last automatic run
python -m jobs.scheduler install     # add the crontab line (once per machine)
python -m jobs.scheduler uninstall   # remove it
```

Runs log to `logs/<category>.log`. A lock per category (`data/locks/`) stops two runs of the
same category overlapping, manual or automatic; a run killed mid-way is marked failed.

## Progress

- [x] Phase 1: Foundation (`core/db.py`, `core/normalize.py`, migrations)
- [x] Phase 2: Discovery (`core/fetcher.py`, `sources/listing_page.py`, `categories/mobile/sources.yaml` + `brands.yaml`)
  - Full catalogue from 91mobiles' sitemaps (~1,100 launched + ~330 upcoming phones, 2 requests). Storage-variant
    pages (`-256gb`) fold into one product; 4G and 5G versions are separate phones ("5G" is the default
    and dropped from names; a plain page with a `-5g` sibling is the 4G phone); launched wins when a phone is in both lists; moving from the
    upcoming to the launched sitemap re-checks it against the CMS; phones no longer listed are reported only.
    Per-run caps in `config.yaml` (`limits:`) spread the first catch-up over several runs.
- [x] Phase 3: DB check (`core/cms.py`, `core/matcher.py`). Tested on mocked CMS; needs API_BASE_URL to run for real
- [x] Phase 4: Raw spec fetch (`sources/brand_page.py`). Mobiles: 91mobiles product page first (specs, images, price), official brand site as fallback (`categories/mobile/config.yaml` spec_sources)
- [x] Phase 5: Cleaning (`core/cleaner.py` rules + `categories/mobile/label_map.yaml`; `core/ai.py` + `core/ai_fill.py` AI for leftovers, provider fallback). Not yet compared with editor-entered products
- [x] Phase 6: Validation (`core/validator.py` + `categories/mobile/rules.yaml`): types/units, ranges, required keys, keySpecs consistency, ppi check, price, images reachable. Errors -> needs_review, warnings stay clean. `jobs.run validate` re-checks after rule changes
- [ ] Phase 7: Push to CMS
- [ ] Phase 8: Schedule and monitor
