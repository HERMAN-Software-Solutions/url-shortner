# URL Shortener with Analytics

A backend service that turns long URLs into short links, redirects visitors to the original page, and records every visit so link owners can see statistics.

**Live app:** https://url-shortner-2wif.onrender.com · **API docs:** https://url-shortner-2wif.onrender.com/docs

**Documentation:** [ARCHITECTURE.md](ARCHITECTURE.md) · [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md) (scaling to 1M redirects/day) · [RETROSPECTIVE.md](RETROSPECTIVE.md)


More diagrams and the endpoint table are in [ARCHITECTURE.md](ARCHITECTURE.md).

## What it does
- Users register and log in (JWT).
- Logged-in users create short links and list their own links.
- Anyone who opens a short link is redirected (302) to the original URL.
- Each visit is recorded, and the owner can see total clicks, clicks per day for the last 7 days, and the top referrers.
- Abuse is limited with Redis rate limits, and every response carries standard security headers.

## Architecture

```mermaid
flowchart LR
    Client([Client]) --> API[FastAPI API]
    API <--> Redis[(Redis: cache + click queue + rate limits)]
    API <--> PG[(PostgreSQL)]
    Redis --> Worker[Worker]
    Worker --> PG
```

## Local setup
1. Create and activate a virtual environment:
   ```
   python -m venv .venv
   source .venv/bin/activate
   pip install -r requirements.txt
   ```
2. Create two Postgres databases: `shortener` and `shortener_test`.
3. Create a `.env` file (never commit it):
   ```
   DATABASE_URL=postgresql+psycopg://USER:PASSWORD@localhost/shortener
   TEST_DATABASE_URL=postgresql+psycopg://USER:PASSWORD@localhost/shortener_test
   JWT_SECRET=<long random string>
   POSTGRES_PASSWORD=<password for the Docker database>
   ```
   Generate a secret with `python -c "import secrets; print(secrets.token_hex(32))"`.
4. Create the tables with Alembic migrations:
   ```
   alembic upgrade head
   ```
5. Start the API: `uvicorn main:app --reload`
6. Open `http://127.0.0.1:8000/docs`. After logging in, click **Authorize** and paste the token.

Without Redis the app still works locally: it falls back to Postgres, and rate limiting is switched off. To try caching, the click queue, and rate limits, use Docker (below).

### Environment variables
| Variable | Required | Default | Purpose |
|---|---|---|---|
| `DATABASE_URL` | Yes | none | Postgres connection (`postgresql+psycopg://...`) |
| `JWT_SECRET` | Yes | none | Key used to sign tokens |
| `REDIS_URL` | No | `redis://localhost:6379/0` | Redis connection |
| `ACCESS_TOKEN_MINUTES` | No | `60` | How long a login token is valid |
| `CACHE_TTL_SECONDS` | No | `3600` | How long a link stays cached in Redis |
| `WORKER_BATCH_SIZE` | No | `100` | Max click events saved per batch |
| `WORKER_BLOCK_SECONDS` | No | `5` | How long the worker waits on an empty queue |
| `RATE_LIMIT_AUTH_PER_MINUTE` | No | `5` | Register/login requests per minute per IP |
| `RATE_LIMIT_SHORTEN_PER_MINUTE` | No | `20` | Links a user can create per minute |
| `TRUST_PROXY_HEADERS` | No | `false` | Read the client IP from `X-Forwarded-For` (only behind a trusted proxy) |
| `TEST_DATABASE_URL` | Tests only | none | Database used by pytest |
| `POSTGRES_PASSWORD` | Docker only | none | Password for the Docker Postgres |

## Docker setup
Runs four services together: Postgres, Redis, the API, and the worker.

1. Create `.env` with `POSTGRES_PASSWORD` and `JWT_SECRET`.
2. `docker compose up --build`
3. Open `http://127.0.0.1:8000/docs`

The API container runs `alembic upgrade head` on every start, so the tables are created automatically. The worker uses the same image with the command `python worker.py`.

`python-dotenv` reads `.env` only when the file exists (local development). In containers there is no `.env` file (it is excluded by `.dockerignore`), so values come from real environment variables set by Docker Compose or the hosting provider. Secrets are never committed or baked into the image.

## Running the tests
```
pytest -v
```
Tests use the `shortener_test` database and `fakeredis` (a fake in-memory Redis), so no running Redis is needed. They cover registration and login, protected endpoints (401 without a token), redirects, caching, the click queue, the worker, stats, rate limiting, and security headers.

## Rate limiting and security headers
**Rate limits** are stored in Redis and counted per minute. Going over a limit returns `429 Too Many Requests` with a `Retry-After` header.

| Endpoint | Limit | Counted per |
|---|---|---|
| `POST /auth/register` | 5 per minute | IP address |
| `POST /auth/login` | 5 per minute | IP address |
| `POST /shorten` | 20 per minute | logged-in user |

Each limit is a fixed-window counter. The first request in a window creates a Redis key that expires after 60 seconds, and every request adds one to it. Register and login each have their own counter. The `/shorten` limit follows the logged-in user, so one user cannot use up another user's allowance. If Redis is down, requests are allowed through instead of locking everyone out.

Behind a reverse proxy (such as Render), every request appears to come from the proxy's IP address. Set `TRUST_PROXY_HEADERS=true` to read the client IP from the `X-Forwarded-For` header instead, but only behind a proxy you trust, because clients can forge that header.

**Security headers** are added to every response by middleware:
- `X-Content-Type-Options: nosniff` stops browsers from guessing content types.
- `X-Frame-Options: DENY` stops the API from being shown inside a frame.
- `Referrer-Policy: strict-origin-when-cross-origin` limits what is shared in the Referer header.
- `Strict-Transport-Security` tells browsers to use HTTPS.
- `Content-Security-Policy` (JSON responses only) blocks loading anything from a JSON response. The `/docs` page is excluded, because the interactive docs need to load scripts.

## How the click queue and worker work (in plain English)
Imagine a busy shop. If the cashier had to write every sale in the big accounting book before serving the next customer, the line would grow. Instead, the cashier drops a slip into a tray and serves the next person right away. A second person (the worker) takes slips from the tray every so often and writes them in the book.

Here it works the same way:
1. When someone opens a short link, the API puts a small message about the click (which link, who referred them, what time) into a Redis list called `queue:clicks`, and immediately sends the redirect. The visitor never waits for the database.
2. The worker is a separate program that waits on that list. When it is empty, it sleeps and uses almost no resources. When messages arrive, it takes up to 100 at once and saves them to Postgres in one batch, which is much cheaper than 100 separate saves.
3. If Postgres is unavailable, the worker puts the messages back and retries. Broken messages, or messages for a link that no longer exists, are dropped with a warning so they can't block the line.
4. If Redis itself is down, the API writes the click directly to Postgres so it is not lost.

The trade-offs: clicks show up in `/stats` a moment after the visit (usually under a second), and clicks waiting in the queue could be lost if Redis crashes before the worker saves them, because Redis keeps data in memory by default.

## Why 302 (and not 301), and the caching trade-off
**302 vs 301.** A 301 tells browsers "this move is permanent", so browsers remember the destination and skip our server on later visits. That makes repeat visits faster, but those visits never reach us, so they are not counted, and we couldn't deactivate or change the link for people who already visited. A 302 means "temporary", so the browser asks us every time. Every click is counted and links can be switched off, at the cost of one request to our server per visit.

**Making 302 fast with Redis.** Because every click reaches the server, the lookup must be quick. The API caches each short code in Redis for one hour: the first visit asks Postgres, and later visits are answered from Redis. The cost is that a cached link can keep working for up to an hour after it is deactivated or changed. Fixing this is a known improvement: when a delete/deactivate endpoint is added, it should also delete the Redis key.

## Deployment
The app is deployed on Render as a Docker web service, with a permanent PostgreSQL database on Supabase. Migrations run automatically on every start.

**Live app:** https://url-shortner-2wif.onrender.com
**API docs:** https://url-shortner-2wif.onrender.com/docs

The live demo runs the API and Postgres only. Redis and the worker are not deployed there, so on the live app redirects read from Postgres, clicks are written straight to Postgres (the built-in fallback), and rate limiting is off. The complete system (API, worker, Redis, Postgres) runs with `docker compose up --build`. See [SYSTEM_DESIGN.md](SYSTEM_DESIGN.md) for how it would be deployed at larger scale.

Render's free tier puts the service to sleep after 15 minutes without traffic, so the first request can take about a minute.


## Design notes
- Passwords are hashed with Argon2 and never stored or returned in plain text.
- Login returns the same error for a wrong email and a wrong password.
- Rate limits fail open: if Redis is unavailable, requests are not blocked.
- Not built yet: `DELETE /links/{code}` and cache invalidation.