import os

from fastapi import Depends, HTTPException, Request
from redis import Redis
from redis.exceptions import RedisError

from auth import get_current_user
from cache import get_redis
from models import User

WINDOW_SECONDS = 60
AUTH_LIMIT = int(os.getenv("RATE_LIMIT_AUTH_PER_MINUTE", "5"))
SHORTEN_LIMIT = int(os.getenv("RATE_LIMIT_SHORTEN_PER_MINUTE", "20"))
TRUST_PROXY_HEADERS = os.getenv("TRUST_PROXY_HEADERS", "false").lower() == "true"


def client_ip(request: Request) -> str:
    """Return the caller's IP address.

    Behind a reverse proxy (like Render) every request appears to come from the proxy,
    so set TRUST_PROXY_HEADERS=true to use the X-Forwarded-For header instead.
    Only do this behind a proxy you trust, because clients can forge that header.
    """
    if TRUST_PROXY_HEADERS:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def enforce_rate_limit(
    cache: Redis, key: str, limit: int, window: int = WINDOW_SECONDS
) -> None:
    """Count this request and raise 429 once more than `limit` arrive in the window.

    Fixed-window counter: the first request creates the key with an expiry of
    `window` seconds, and every request adds one. If Redis is down, requests are
    allowed through, so an outage does not lock everyone out.
    """
    try:
        pipe = cache.pipeline()
        pipe.set(key, 0, ex=window, nx=True)  # create with an expiry if missing
        pipe.incr(key)
        pipe.ttl(key)
        _, count, ttl = pipe.execute()
    except RedisError:
        return

    if count > limit:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please try again later.",
            headers={"Retry-After": str(max(ttl, 1))},
        )


def limit_by_ip(scope: str, limit: int, window: int = WINDOW_SECONDS):
    """Dependency factory: allow `limit` requests per window per IP address."""

    def dependency(request: Request, cache: Redis = Depends(get_redis)) -> None:
        enforce_rate_limit(cache, f"ratelimit:{scope}:ip:{client_ip(request)}", limit, window)

    return dependency


def limit_by_user(scope: str, limit: int, window: int = WINDOW_SECONDS):
    """Dependency factory: allow `limit` requests per window per logged-in user."""

    def dependency(
        user: User = Depends(get_current_user), cache: Redis = Depends(get_redis)
    ) -> None:
        enforce_rate_limit(cache, f"ratelimit:{scope}:user:{user.id}", limit, window)

    return dependency