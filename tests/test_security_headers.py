def check_common_headers(response):
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert "referrer-policy" in response.headers
    assert "strict-transport-security" in response.headers


def test_headers_on_normal_response(client):
    r = client.get("/health")
    assert r.status_code == 200
    check_common_headers(r)


def test_headers_on_error_response(client):
    r = client.get("/doesnotexist", follow_redirects=False)
    assert r.status_code == 404
    check_common_headers(r)


def test_headers_on_unauthorized_response(client):
    r = client.get("/links")
    assert r.status_code == 401
    check_common_headers(r)


def test_headers_on_redirect(client, auth_headers):
    code = client.post(
        "/shorten", json={"original_url": "https://example.com/x"}, headers=auth_headers
    ).json()["short_code"]
    r = client.get(f"/{code}", follow_redirects=False)
    assert r.status_code == 302
    check_common_headers(r)


def test_json_responses_have_csp(client):
    r = client.get("/health")
    assert "default-src 'none'" in r.headers["content-security-policy"]


def test_docs_page_is_not_broken_by_csp(client):
    r = client.get("/docs")
    assert r.status_code == 200
    assert "content-security-policy" not in r.headers
    assert r.headers["x-content-type-options"] == "nosniff"
    