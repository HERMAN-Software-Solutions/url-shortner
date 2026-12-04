# Architecture

## Components

```mermaid
flowchart LR
    Client([Client]) --> MW[Security headers middleware]
    MW --> API[FastAPI API]
    API <--> Redis[(Redis: cache, click queue, rate limits)]
    API <--> PG[(PostgreSQL)]
    Redis --> Worker[Worker]
    Worker --> PG
```

- **Security headers middleware:** adds standard security headers to every response.
- **API (FastAPI):** handles registration, login, link creation, stats, and redirects.
- **Redis:** three jobs: a cache for short-code lookups, a queue (a list) of click events waiting to be saved, and counters for rate limiting.
- **PostgreSQL:** the permanent record: users, links, and click events.
- **Worker:** a separate process that moves click events from the Redis queue into Postgres.

## Request flow (client → API → Redis → Postgres)

What happens on `GET /{short_code}`:

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant R as Redis
    participant P as Postgres
    C->>A: GET /abc1234
    A->>R: GET link:abc1234
    alt cache hit
        R-->>A: link_id + original_url
    else cache miss
        R-->>A: nothing
        A->>P: find active link by short_code
        P-->>A: link row
        A->>R: SET link:abc1234 (expires in 1 hour)
    end
    A->>R: RPUSH queue:clicks (click event)
    A-->>C: 302 redirect to original URL
```

Redirects are not rate limited, because they are the main public traffic of the service.

## Click event flow (redirect → Redis queue → worker → Postgres)

```mermaid
flowchart LR
    A[Redirect request] -->|push click JSON| Q[(Redis list: queue:clicks)]
    Q -->|BLPOP, batches of up to 100| W[Worker]
    W -->|INSERT batch| P[(Postgres: click_events)]
    P -->|read| S[GET /stats/code]
```

A click event looks like `{"link_id": "...", "referrer": "...", "clicked_at": "..."}`.

## Rate limiting flow

Applies to `POST /auth/register`, `POST /auth/login` (per IP address) and `POST /shorten` (per logged-in user):

```mermaid
sequenceDiagram
    participant C as Client
    participant A as API
    participant R as Redis
    C->>A: POST /auth/login
    A->>R: create counter with 60s expiry if missing, then add 1
    R-->>A: current count
    alt count is within the limit
        A-->>C: normal response (200, or 401 for wrong credentials)
    else count is over the limit
        A-->>C: 429 Too Many Requests with Retry-After
    end
```

- **Method:** a fixed-window counter. The first request creates a Redis key that expires after 60 seconds, and every request adds one to it.
- **Keys:** `ratelimit:register:ip:<IP>`, `ratelimit:login:ip:<IP>`, and `ratelimit:shorten:user:<user id>`.
- **If Redis is down:** requests are allowed through (the limiter "fails open"), so an outage does not lock users out.
- **Behind a proxy:** the IP comes from `X-Forwarded-For` only when `TRUST_PROXY_HEADERS=true`.

## Security headers

A middleware adds these headers to every response, including errors and redirects:

| Header | Value | Why |
|---|---|---|
| `X-Content-Type-Options` | `nosniff` | Browsers must not guess content types |
| `X-Frame-Options` | `DENY` | The API cannot be shown inside a frame |
| `Referrer-Policy` | `strict-origin-when-cross-origin` | Limits what is shared in the Referer header |
| `Strict-Transport-Security` | `max-age=31536000; includeSubDomains` | Tells browsers to use HTTPS |
| `Content-Security-Policy` | `default-src 'none'; frame-ancestors 'none'` | JSON responses only. Skipped for `/docs`, `/redoc` and `/openapi.json`, because the interactive docs need to load scripts |

## Endpoints

| Method | Path | Auth | Rate limit | Purpose |
|---|---|---|---|---|
| GET | `/health` | None | None | Health check |
| POST | `/auth/register` | None | 5/min per IP | Create an account (email + password) |
| POST | `/auth/login` | None | 5/min per IP | Returns a JWT access token |
| POST | `/shorten` | JWT | 20/min per user | Create a short link owned by the caller |
| GET | `/links` | JWT | None | List the caller's own links |
| GET | `/stats/{short_code}` | JWT (owner only) | None | Total clicks, clicks per day (last 7 days), top referrers |
| GET | `/{short_code}` | None | None | Redirect (302) to the original URL and record a click |

Requests over a limit get `429 Too Many Requests`.

## Data model

- `users` (id, email, password_hash, created_at)
- `links` (id, user_id → users, short_code, original_url, created_at, is_active)
- `click_events` (id, link_id → links, clicked_at, referrer)

Index highlights: unique `users(email)`, unique `links(short_code)`, `links(user_id)`, and `click_events(link_id, clicked_at)` for fast stats. Week 8 did not change the database schema.