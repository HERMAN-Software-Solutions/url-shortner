# System Design: Scaling to 1 Million Redirects per Day

## 1. Start with the numbers
- 1,000,000 redirects per day is about **12 per second** on average. Assuming traffic peaks at 10 times the average, plan for about **120 per second**.
- Reads dominate. Assume about 100 redirects per link created, so about 10,000 new links per day.
- Every redirect becomes one click event: 1 million rows per day, about 365 million per year. At roughly 100 bytes per row including indexes, that is about 35 to 60 GB per year (an estimate).

**Takeaway:** 1 million redirects per day is a small load for Postgres and Redis. The current design already handles the average. The work is about reliability, growing another 100 times, and fixing a few weak spots. Section 7 lists them.

| Area | Today | At 1M/day | If traffic grows 100x |
|---|---|---|---|
| Database | One Postgres | One primary plus a read replica for stats, connection pooling | Monthly partitions, daily rollups; sharding only if one primary cannot keep up |
| Cache | One Redis, 1-hour TTL | Separate cache Redis, invalidation, negative caching | Redis with replicas and failover |
| Workers | One container | 2 containers (1 needed, 1 for safety) | Scale on queue depth; Redis Streams |
| Rate limits | Fixed window in Redis | Same, plus the real client IP from the load balancer | Sliding window in Lua, plus limits at the edge |
| Deployment | One API container | 3 stateless API copies behind a load balancer | Autoscaling, multiple zones |

## 2. Database
**Indexes.** The hot path is the redirect lookup, and it already uses the unique index on `links(short_code)`, a few index page reads even with 100 million rows. `click_events(link_id, clicked_at)` serves the stats queries. I would add `links(user_id, created_at DESC)` so listing a user's newest links stays fast. I would not add more indexes on `click_events`, because every index slows the batch inserts.

**Would I shard? Not at 1M/day.** Steps to take first, in order:
1. **Connection pooling (PgBouncer).** Several API copies and workers each keep connections open, and Postgres connections are expensive.
2. **A read replica** for `/stats`, so analytics queries never compete with writes.
3. **Monthly partitions on `click_events`**, by `clicked_at`. Indexes stay small, and removing old data becomes dropping a partition.
4. **A daily rollup table** (clicks per link per day), so `/stats` reads small summaries instead of scanning raw events.

Sharding comes only when one primary cannot handle the write rate (roughly tens of thousands of rows per second) or the data no longer fits comfortably on one machine. Then I would shard `links` by a hash of `short_code`, and `click_events` by `link_id`, so all clicks for one link live together. The cost is that "list all links of a user" needs a fan-out or a separate user-to-links index.

## 3. Caching (Redis)
Changes I would make:
- **Invalidate on delete or deactivate.** Delete the key `link:<code>`, so a switched-off link stops working immediately instead of up to one hour later.
- **Cache "not found" for 60 seconds.** Scanners that try random codes would otherwise hit Postgres every time.
- **Add jitter to the TTL.** Hot keys should not all expire together. For very popular links, let one request refill the cache while the others wait (this avoids a stampede).
- **Split Redis by job.** The cache uses a memory limit with `allkeys-lru` eviction. The click queue and rate limits use a separate instance that never evicts. Today they share one Redis, and eviction could silently delete queued clicks.
- **Memory:** about 200 to 300 bytes per cached link, so even 1 million links is only 200 to 300 MB.
- **High availability:** a replica with automatic failover. The app already falls back to Postgres when Redis is down, but a cold cache after an outage can flood the database, so refill gradually.

## 4. Workers
- **How many?** At a peak of 120 clicks per second, one worker saving batches of 100 is plenty, since it can write hundreds to thousands of rows per second. I would run **2 containers**: one needed, one for redundancy. `BLPOP` lets several workers share one queue, and each event goes to exactly one worker.
- **When to add more:** scale on **queue length and the age of the oldest event**, not CPU. Alert when events wait longer than about a minute.
- **The real limit is Postgres writes**, not workers. Past a few thousand events per second, use bigger batches, `COPY`, and partitions.
- **Reliability upgrade:** replace the Redis list with **Redis Streams** and consumer groups. An event is acknowledged only after it is committed, so a worker crash between taking and saving an event cannot lose it. Today the worker puts events back on database errors, but not after a hard crash.

## 5. Rate limiting across many servers
- **It is already distributed.** The counters live in Redis, shared by every API copy. Counters kept in each server's memory would multiply the limit by the number of servers.
- **Improvements:**
  - Use a **sliding window or token bucket** in an atomic Lua script. A fixed window allows up to twice the limit around a window boundary.
  - Take the **real client IP from the load balancer's forwarded header**, trusting only the hop our own load balancer adds. This is what `TRUST_PROXY_HEADERS` is for.
  - Add **edge limits** (a WAF or CDN) so floods are stopped before reaching the app.
  - Decide **per endpoint** what happens when Redis is down. Today every limit fails open. For login I would fall back to a small in-memory limiter instead.

## 6. Deployment
```mermaid
flowchart LR
    U([Clients]) --> LB[Load balancer + TLS]
    LB --> A1[API 1]
    LB --> A2[API 2]
    LB --> A3[API 3]
    A1 --> RC[(Redis cache)]
    A2 --> RC
    A3 --> RC
    A1 --> RQ[(Redis: queue + rate limits)]
    A2 --> RQ
    A3 --> RQ
    A1 --> PGB[PgBouncer]
    A2 --> PGB
    A3 --> PGB
    RQ --> W1[Worker 1]
    RQ --> W2[Worker 2]
    W1 --> PGB
    W2 --> PGB
    PGB --> PG[(Postgres primary)]
    PG --> RR[(Read replica for stats)]
```

- **The API is stateless** (JWT tokens, no server-side sessions), so any copy can serve any request and no sticky sessions are needed.
- **3 API copies in at least 2 zones.** One copy could carry the load, but extra copies give redundancy and rolling deploys. Autoscale on latency or CPU, and use `/health` for health checks.
- **Managed Postgres** with automatic backups, point-in-time recovery, and failover.
- **Monitor:** p95 latency, cache hit ratio, queue length and lag, number of 429 responses, error rate.

## 7. Weak spots in the current code to fix first
1. **Migrations run in every container at startup.** With many copies they could race. Run migrations once, as a separate release step.
2. **One Redis does three jobs.** A cache eviction could delete queued clicks. Split it as described in section 3.
3. **The click queue is not crash-safe.** Move to Redis Streams with acknowledgements.
4. **`/stats` scans raw click events.** Add daily rollups.
5. **Cached links are not invalidated** when a link is deleted or deactivated.

*All traffic and size numbers above are estimates for planning, not measurements.*