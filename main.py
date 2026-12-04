import json
import os
import secrets
import string
import uuid
from datetime import datetime, time, timedelta, timezone

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, EmailStr, Field, HttpUrl
from redis import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, literal_column
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from auth import create_access_token, get_current_user, hash_password, verify_password
from cache import CLICK_QUEUE, get_redis
from database import get_db
from models import ClickEvent, Link, User
from ratelimit import AUTH_LIMIT, SHORTEN_LIMIT, limit_by_ip, limit_by_user
from security import add_security_headers

app = FastAPI()
app.middleware("http")(add_security_headers)

ALPHABET = string.ascii_letters + string.digits
CODE_LENGTH = 7
CODE_RETRIES = 5
CACHE_TTL_SECONDS = int(os.getenv("CACHE_TTL_SECONDS", "3600"))
STATS_DAYS = 7
TOP_REFERRERS_LIMIT = 5


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class ShortenRequest(BaseModel):
    original_url: HttpUrl


def cache_key(short_code: str) -> str:
    return f"link:{short_code}"


def generate_code(length: int = CODE_LENGTH) -> str:
    """Return a random base62 string. Uses `secrets` so codes are not guessable."""
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


@app.get("/health")
def health() -> dict:
    return {"status": "ok"}


@app.post(
    "/auth/register",
    status_code=201,
    dependencies=[Depends(limit_by_ip("register", AUTH_LIMIT))],
)
def register(body: RegisterRequest, db: Session = Depends(get_db)) -> dict:
    """Create a user with a hashed password. Returns 409 if the email is taken."""
    email = body.email.lower()
    if db.query(User).filter_by(email=email).first():
        raise HTTPException(status_code=409, detail="Email already registered")

    user = User(email=email, password_hash=hash_password(body.password))
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="Email already registered")
    db.refresh(user)
    return {"id": str(user.id), "email": user.email, "created_at": user.created_at}


@app.post(
    "/auth/login",
    dependencies=[Depends(limit_by_ip("login", AUTH_LIMIT))],
)
def login(body: LoginRequest, db: Session = Depends(get_db)) -> dict:
    """Check the credentials and return a JWT. Same error for wrong email or password."""
    user = db.query(User).filter_by(email=body.email.lower()).first()
    if user is None or not verify_password(body.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Incorrect email or password")
    return {"access_token": create_access_token(user.id), "token_type": "bearer"}


@app.post(
    "/shorten",
    status_code=201,
    dependencies=[Depends(limit_by_user("shorten", SHORTEN_LIMIT))],
)
def shorten(
    body: ShortenRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Create a short link owned by the logged-in user.

    If a random code collides with an existing one (very rare), try a new code.
    """
    original_url = str(body.original_url)

    for _ in range(CODE_RETRIES):
        code = generate_code()
        db.add(Link(user_id=user.id, short_code=code, original_url=original_url))
        try:
            db.commit()
            return {"short_code": code, "original_url": original_url}
        except IntegrityError:
            db.rollback()

    raise HTTPException(status_code=500, detail="Could not generate a unique code")


@app.get("/links")
def my_links(
    user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> list[dict]:
    """List only the logged-in user's links, newest first."""
    links = (
        db.query(Link)
        .filter_by(user_id=user.id)
        .order_by(Link.created_at.desc())
        .all()
    )
    return [
        {
            "short_code": link.short_code,
            "original_url": link.original_url,
            "created_at": link.created_at,
            "is_active": link.is_active,
        }
        for link in links
    ]


def get_total_clicks(db: Session, link_id: uuid.UUID) -> int:
    return (
        db.query(func.count(ClickEvent.id))
        .filter(ClickEvent.link_id == link_id)
        .scalar()
    )


def get_clicks_per_day(
    db: Session, link_id: uuid.UUID, days: int = STATS_DAYS
) -> list[dict]:
    """Clicks for each of the last `days` days (UTC, today included), zeros filled in."""
    today = datetime.now(timezone.utc).date()
    first_day = today - timedelta(days=days - 1)
    window_start = datetime.combine(first_day, time.min, tzinfo=timezone.utc)

    day = func.date(func.timezone(literal_column("'UTC'"), ClickEvent.clicked_at))
    rows = (
        db.query(day, func.count(ClickEvent.id))
        .filter(ClickEvent.link_id == link_id, ClickEvent.clicked_at >= window_start)
        .group_by(day)
        .all()
    )
    counts = {str(d): c for d, c in rows}

    result = []
    for i in range(days):
        d = str(first_day + timedelta(days=i))
        result.append({"date": d, "clicks": counts.get(d, 0)})
    return result


def get_top_referrers(
    db: Session, link_id: uuid.UUID, limit: int = TOP_REFERRERS_LIMIT
) -> list[dict]:
    """Most common referrers. Direct visits (no referrer) are not counted."""
    rows = (
        db.query(ClickEvent.referrer, func.count(ClickEvent.id))
        .filter(ClickEvent.link_id == link_id, ClickEvent.referrer.isnot(None))
        .group_by(ClickEvent.referrer)
        .order_by(func.count(ClickEvent.id).desc())
        .limit(limit)
        .all()
    )
    return [{"referrer": referrer, "clicks": clicks} for referrer, clicks in rows]


@app.get("/stats/{short_code}")
def stats(
    short_code: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Click statistics for a link. Only the owner can see them (others get 404)."""
    link = db.query(Link).filter_by(short_code=short_code, user_id=user.id).first()
    if link is None:
        raise HTTPException(status_code=404, detail="Link not found")

    return {
        "short_code": link.short_code,
        "original_url": link.original_url,
        "total_clicks": get_total_clicks(db, link.id),
        "clicks_per_day": get_clicks_per_day(db, link.id),
        "top_referrers": get_top_referrers(db, link.id),
    }


def lookup_link(short_code: str, db: Session, cache: Redis) -> tuple[str, str]:
    """Return (link_id, original_url) for an active short code.

    Checks Redis first. On a miss it asks Postgres and caches the answer.
    Raises 404 if the link does not exist or is inactive.
    """
    try:
        cached = cache.get(cache_key(short_code))
    except RedisError:
        cached = None  # Redis is down: fall back to Postgres

    if cached:
        data = json.loads(cached)
        return data["link_id"], data["original_url"]

    link = db.query(Link).filter_by(short_code=short_code, is_active=True).first()
    if link is None:
        raise HTTPException(status_code=404, detail="Link not found")

    link_id, target = str(link.id), link.original_url
    try:
        cache.set(
            cache_key(short_code),
            json.dumps({"link_id": link_id, "original_url": target}),
            ex=CACHE_TTL_SECONDS,
        )
    except RedisError:
        pass
    return link_id, target


def record_click(
    link_id: str, referrer: str | None, db: Session, cache: Redis
) -> None:
    """Queue a click for the background worker.

    If Redis is down, write the click straight to Postgres so it is not lost.
    """
    click = {
        "link_id": link_id,
        "referrer": referrer,
        "clicked_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        cache.rpush(CLICK_QUEUE, json.dumps(click))
    except RedisError:
        db.add(ClickEvent(link_id=uuid.UUID(link_id), referrer=referrer))
        db.commit()


# This must stay LAST: it matches any path, so anything below it would be swallowed
@app.get("/{short_code}")
def redirect(
    short_code: str,
    request: Request,
    db: Session = Depends(get_db),
    cache: Redis = Depends(get_redis),
) -> RedirectResponse:
    """Redirect (302) to the original URL and queue a click event for the worker."""
    link_id, target = lookup_link(short_code, db, cache)
    record_click(link_id, request.headers.get("referer"), db, cache)
    return RedirectResponse(url=target, status_code=302)