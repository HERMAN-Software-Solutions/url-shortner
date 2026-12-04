from redis.exceptions import ConnectionError as RedisConnectionError

from cache import get_redis
from conftest import login_headers
from main import app

URL = "https://example.com/very/long/link"
BAD_LOGIN = {"email": "someone@example.com", "password": "wrongpassword"}


def test_register_is_limited_to_5_per_minute(client):
    for i in range(5):
        r = client.post(
            "/auth/register", json={"email": f"user{i}@example.com", "password": "password123"}
        )
        assert r.status_code == 201

    r = client.post(
        "/auth/register", json={"email": "user5@example.com", "password": "password123"}
    )
    assert r.status_code == 429
    assert "retry-after" in r.headers


def test_login_is_limited_to_5_per_minute(client):
    for _ in range(5):
        assert client.post("/auth/login", json=BAD_LOGIN).status_code == 401

    assert client.post("/auth/login", json=BAD_LOGIN).status_code == 429


def test_shorten_is_limited_to_20_per_minute(client):
    headers = login_headers(client)
    for _ in range(20):
        r = client.post("/shorten", json={"original_url": URL}, headers=headers)
        assert r.status_code == 201

    r = client.post("/shorten", json={"original_url": URL}, headers=headers)
    assert r.status_code == 429


def test_shorten_limit_is_per_user(client):
    first = login_headers(client, "first@example.com")
    second = login_headers(client, "second@example.com")

    for _ in range(20):
        client.post("/shorten", json={"original_url": URL}, headers=first)
    assert client.post("/shorten", json={"original_url": URL}, headers=first).status_code == 429

    # A different user is not affected
    assert client.post("/shorten", json={"original_url": URL}, headers=second).status_code == 201


def test_rate_limit_counter_expires(client, redis_client):
    client.post("/auth/login", json=BAD_LOGIN)
    keys = redis_client.keys("ratelimit:login:*")
    assert len(keys) == 1
    assert 0 < redis_client.ttl(keys[0]) <= 60


def test_requests_still_work_when_redis_is_down(client):
    class BrokenRedis:
        def pipeline(self, *args, **kwargs):
            raise RedisConnectionError("down")

    app.dependency_overrides[get_redis] = lambda: BrokenRedis()
    r = client.post("/auth/login", json=BAD_LOGIN)
    assert r.status_code == 401  # not blocked, not a crash
    