# Architecture

## Components

```mermaid
flowchart LR
    Client([Client]) --> API[FastAPI API]
    API <--> Redis[(Redis: cache + click queue)]
    API <--> PG[(PostgreSQL)]
    Redis --> Worker[Worker]
    Worker --> PG
```

- **API (FastAPI):** handles registration, login, link creation, stats, and redirects.
- **Redis:** two jobs: a cache for short-code lookups, and a queue (a list) of click events waiting to be saved.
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

## Click event flow (redirect → Redis queue → worker → Postgres)

```mermaid
flowchart LR
    A[Redirect request] -->|push click JSON| Q[(Redis list: queue:clicks)]
    Q -->|BLPOP, batches of up to 100| W[Worker]
    W -->|INSERT batch| P[(Postgres: click_events)]
    P -->|read| S[GET /stats/code]
```

A click event looks like `{"link_id": "...", "referrer": "...", "clicked_at": "..."}`.

## Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| GET | `/health` | None | Health check |
| POST | `/auth/register` | None | Create an account (email + password) |
| POST | `/auth/login` | None | Returns a JWT access token |
| POST | `/shorten` | JWT | Create a short link owned by the caller |
| GET | `/links` | JWT | List the caller's own links |
| GET | `/stats/{short_code}` | JWT (owner only) | Total clicks, clicks per day (last 7 days), top referrers |
| GET | `/{short_code}` | None | Redirect (302) to the original URL and record a click |

## Data model

- `users` (id, email, password_hash, created_at)
- `links` (id, user_id → users, short_code, original_url, created_at, is_active)
- `click_events` (id, link_id → links, clicked_at, referrer)

Index highlights: unique `users(email)`, unique `links(short_code)`, `links(user_id)`, and `click_events(link_id, clicked_at)` for fast stats.