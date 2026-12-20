# Deploying to the UAT server (MySQL)

You run every step yourself. Do them in order. Each step says what "done" looks like.

What ends up on the server:

| What | Where |
| --- | --- |
| Code + Python env | e.g. `/opt/compares-ingest` (`.venv` inside it) |
| Pipeline data (`product_ingest`, `product_images`, `ingest_runs`, `ai_calls`) | MySQL: new database `compares_ingest` |
| Upload record (which image files are already in the gallery) | `imagekit.db`, a small SQLite file in the project folder: keep it between deploys |
| Downloaded images waiting for upload, run locks | `data/` in the project folder |
| Logs | `logs/mobile.log` (each automatic run), `logs/scheduler.log` (cron checks) |

---

## 1. Check the server

```bash
python3 --version
```

You need 3.9 or newer (3.11 is best).

```bash
crontab -l
```

"no crontab for user" is fine. "command not found" means cron isn't installed: ask whoever runs the server.

```bash
curl -sI https://www.91mobiles.com/robots.txt | head -1
```

```bash
curl -sI https://uatapi.comparos.in | head -1
```

Done when both `curl` commands print an `HTTP/...` line, meaning the server can reach 91mobiles and the UAT API. If you use OpenAI or Gemini, the server also needs to reach `api.openai.com` or `generativelanguage.googleapis.com`.

## 2. Create the MySQL database and user

Use a **new database** inside the existing MySQL, separate from anything else on it. Log in as an admin:

```bash
mysql -u root -p
```

Then run this, replacing `CHANGE_ME` with a strong password:

```sql
CREATE DATABASE compares_ingest CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE USER 'ingest'@'localhost' IDENTIFIED BY 'CHANGE_ME';
GRANT SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX ON compares_ingest.* TO 'ingest'@'localhost';
FLUSH PRIVILEGES;
```

If MySQL runs on another machine, use `'ingest'@'<app server IP>'` instead of `'ingest'@'localhost'`.

Done when this logs in:

```bash
mysql -u ingest -p compares_ingest -e "SELECT 1"
```

MySQL 5.7.8 or newer is needed (for JSON columns). 8.x is best.

## 3. Copy the code

The project isn't a git repo, so copy it from your Mac. This leaves out the local env, local databases, secrets, temp images and logs. Run it on your Mac and replace `user@uat-server`:

```bash
rsync -av --exclude .venv --exclude '*.db' --exclude .env --exclude data --exclude logs --exclude __pycache__ --exclude .pytest_cache ~/Desktop/Shibu_dev/comparos-catalog/ user@uat-server:/opt/compares-ingest/
```

Done when `ls /opt/compares-ingest` on the server shows `core jobs categories imagetools requirements.txt ...`.

## 4. Install Python packages

On the server:

```bash
cd /opt/compares-ingest && python3 -m venv .venv && .venv/bin/pip install -U pip && .venv/bin/pip install -r requirements.txt
```

Done when this prints `ok`:

```bash
.venv/bin/python -c "import pymysql, imagekit, croniter; print('ok')"
```

## 5. Create `.env`

```bash
cp .env.example .env && chmod 600 .env && nano .env
```

Set these values. Copy the API and AI values from your Mac's `.env`; don't send them through chat or email.

```
DATABASE_URL=mysql+pymysql://ingest:CHANGE_ME@localhost:3306/compares_ingest?charset=utf8mb4
API_BASE_URL=https://uatapi.comparos.in
API_TOKEN=...            # UAT service token
AI_BASE_URL=...          # e.g. https://api.openai.com/v1/
AI_MODEL=...             # e.g. gpt-4.1-mini
AI_API_KEY=...
SCHEDULE_MOBILE="0 3 * * *"     # every day at 03:00 (UAT trial); every 3 days later: "0 3 */3 * *"
SCHEDULE_MOBILE_ARGS="--push-limit 5"
LOG_LEVEL=INFO
```

- If the password has `@ : / # ?` or `%` in it, URL-encode it in `DATABASE_URL`. For example, `@` becomes `%40`.
- The schedule uses the **server's** clock. Check its timezone with `timedatectl` or `date`. `0 3 * * *` means every day at 03:00 server time.

## 6. Create the tables

```bash
.venv/bin/python -m jobs.run init-db
```

Done when this lists `ai_calls`, `ingest_runs`, `product_images` and `product_ingest`:

```bash
mysql -u ingest -p compares_ingest -e "SHOW TABLES"
```

(If your DB user may not create tables, a DBA can run `migrations/001_product_ingest.mysql.sql` instead. It's the same SQL.)

## 7. First test runs (small)

Every command now prints timestamped log lines, so you can see each page read, each phone checked, each CMS call and each AI call.

```bash
.venv/bin/python -m jobs.run status --category mobile
```

The first log line shows which database and CMS the run uses. Make sure it says `mysql+pymysql://ingest:***@...` and the UAT URL.

```bash
.venv/bin/python -m jobs.run run --category mobile --push-limit 1
```

The first run is slow (it reads the sitemaps and checks hundreds of phones against the CMS). Later runs are quick because those phones are already in MySQL. Afterwards, open the new draft in the UAT CMS and check its specs and image.

## 8. Dashboard (optional)

The dashboard has **no login**, so keep it on `127.0.0.1` and reach it through an SSH tunnel. Never open its port to the internet.

On the server:

```bash
nohup .venv/bin/python -m jobs.dashboard --host 127.0.0.1 --port 8765 >> logs/dashboard.log 2>&1 &
```

On your Mac:

```bash
ssh -N -L 8765:127.0.0.1:8765 user@uat-server
```

Then open http://127.0.0.1:8765/mobiles on your Mac.

## 9. Turn on automatic runs

```bash
.venv/bin/python -m jobs.scheduler install
```

```bash
.venv/bin/python -m jobs.scheduler status
```

Done when `status` shows the mobile schedule, the next run time, and "cron: installed". From then on, cron checks every 10 minutes and starts a run when the `.env` schedule says it's due. To change the schedule, edit `.env`; there's no need to reinstall.

To stop automatic runs:

```bash
.venv/bin/python -m jobs.scheduler uninstall
```

## 10. Watching logs

```bash
tail -f logs/mobile.log
```

```bash
tail -f logs/scheduler.log
```

- `LOG_LEVEL=DEBUG` in `.env` also shows every CMS search and image check. It's noisy; use it only while debugging.
- `logs/mobile.log` grows with every run. Clear it now and then, or add it to the server's logrotate.

## 11. Deploying a new version later

1. Run the same `rsync` from step 3. It doesn't touch `.env`, `imagekit.db`, `data/` or `logs/` on the server.
2. Install packages again:

   ```bash
   .venv/bin/pip install -r requirements.txt
   ```

3. Add any new columns to MySQL:

   ```bash
   .venv/bin/python -m jobs.run init-db
   ```

Don't deploy while a run is going. Check `jobs.scheduler status` or the dashboard first.

## Problems you might see

| Message | Meaning / fix |
| --- | --- |
| `Access denied for user 'ingest'` | Wrong password or host in `DATABASE_URL`, or the GRANT was for a different host. |
| `Can't connect to MySQL server` | Wrong host or port, or MySQL only listens on another interface or socket. |
| `ModuleNotFoundError: imagekit` | Step 4 wasn't run from the project folder (`requirements.txt` installs `./imagetools`). |
| `another run for this category is in progress` | A run is still going (cron or manual). Wait for it to finish. |
| `discover: ... is blocking us` | 91mobiles refused the server's IP. Try again later; don't lower `HTTP_DELAY_SECONDS`. |
| `AI ... FAILED (HTTP 429)` | AI rate limit or quota. Phones wait and are retried next run. |
| `CMS ... HTTP 401` | `API_TOKEN` is wrong or expired. |
