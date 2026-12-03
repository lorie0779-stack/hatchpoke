"""家庭密碼、session、CORS、fail-closed、出題速率限制。"""

import time
from pathlib import Path

import pytest

import auth
from auth import (
    MAX_SESSION_TTL,
    issue_session_token,
    load_settings,
    verify_session_token,
)

ROOT = Path(__file__).resolve().parents[1]
PAGES = "https://lorie0779-stack.github.io"
# 曾經寫在公開 index.html 裡的靜態 Bearer。新程式必須拒絕它，原始碼也不該再出現。
LEAKED_PUBLIC_TOKEN = "d5iX3pDxbkE4NkNcxBcnWcpEZJ2p7rhWa_GJIBSrTXc"
ORIGIN = {"Origin": PAGES}
QUIZ = {"title": "小王子", "language": "zh"}


def _unlock(client, passcode="correct-horse", origin=PAGES):
    return client.post(
        "/api/unlock",
        json={"passcode": passcode},
        headers={"Origin": origin},
    )


def _quiz(client, token=None, *, origin=PAGES, cookie=None, extra_headers=None):
    headers = {"Origin": origin}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if cookie is not None:
        headers["Cookie"] = f"hatchpoke_session={cookie}"
    if extra_headers:
        headers.update(extra_headers)
    return client.post("/api/generate-quiz", json=QUIZ, headers=headers)


def _cookie_pair(response):
    header = response.headers["set-cookie"]
    lowered = header.lower()
    assert "httponly" in lowered
    assert "secure" in lowered
    assert "samesite=none" in lowered
    assert "partitioned" in lowered
    pair = header.split(";", 1)[0]
    name, value = pair.split("=", 1)
    assert name == "hatchpoke_session"
    if len(value) >= 2 and value[0] == value[-1] == '"':
        value = value[1:-1]
    return value


def test_quiz_rejects_anonymous(client, claude):
    response = _quiz(client)
    assert response.status_code == 401
    assert response.json()["detail"] == "請先由家長解鎖"
    assert claude["calls"] == 0


def test_invalid_passcode_rejected(client, claude):
    response = _unlock(client, "not-the-password")
    assert response.status_code == 401
    assert response.json()["detail"] == "密碼不對"
    assert "set-cookie" not in response.headers
    assert "not-the-password" not in response.text
    assert "correct-horse" not in response.text
    assert claude["calls"] == 0


def test_valid_login_issues_cookie_and_bearer(client, claude):
    response = _unlock(client)
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["expires_in"] == 12 * 60 * 60
    token = body["token"]
    assert _cookie_pair(response) == token

    by_bearer = _quiz(client, token)
    assert by_bearer.status_code == 200
    questions = by_bearer.json()["questions"]
    assert len(questions) == 1
    assert len(questions[0]["opts"]) == 4

    by_cookie = _quiz(client, cookie=token)
    assert by_cookie.status_code == 200
    assert claude["calls"] == 2


def test_stale_bearer_does_not_hide_valid_cookie(client, claude):
    token = _unlock(client).json()["token"]
    response = _quiz(client, token="not-a-session", cookie=token)
    assert response.status_code == 200
    assert claude["calls"] == 1


def test_leaked_static_token_is_not_a_session(client, claude, monkeypatch):
    monkeypatch.setenv("API_TOKEN", LEAKED_PUBLIC_TOKEN)
    response = _quiz(client, LEAKED_PUBLIC_TOKEN)
    assert response.status_code == 401
    assert claude["calls"] == 0


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("FAMILY_PASSCODE", None),
        ("SESSION_SECRET", None),
        ("FAMILY_PASSCODE", "   "),
        ("FAMILY_PASSCODE", "abc"),
        ("SESSION_SECRET", "too-short"),
        ("SESSION_SECRET", "   "),
    ],
)
def test_fail_closed_when_secret_unset(client, claude, monkeypatch, name, value):
    if value is None:
        monkeypatch.delenv(name, raising=False)
    else:
        monkeypatch.setenv(name, value)

    unlock = _unlock(client, "correct-horse")
    assert unlock.status_code == 503
    assert unlock.json()["detail"] == "出題服務尚未完成安全設定"
    assert "correct-horse" not in unlock.text
    assert "unit-test-session-secret" not in unlock.text

    quiz = _quiz(client, "anything")
    assert quiz.status_code == 503
    assert claude["calls"] == 0

    health = client.get("/health")
    assert health.status_code == 200
    assert health.json()["auth_configured"] is False


def test_fail_closed_log_does_not_include_secret(client, monkeypatch, caplog):
    monkeypatch.delenv("FAMILY_PASSCODE", raising=False)
    with caplog.at_level("WARNING"):
        response = _unlock(client)
    assert response.status_code == 503
    assert "correct-horse" not in caplog.text
    assert "unit-test-session-secret" not in caplog.text
    assert "FAMILY_PASSCODE" in caplog.text


def test_missing_anthropic_key_does_not_call_upstream(client, claude, monkeypatch):
    token = _unlock(client).json()["token"]
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    response = _quiz(client, token)
    assert response.status_code == 503
    assert claude["calls"] == 0


def test_quiz_rate_limit(client, claude, monkeypatch):
    monkeypatch.setenv("QUIZ_RATE_LIMIT_COUNT", "2")
    token = _unlock(client).json()["token"]
    assert _quiz(client, token).status_code == 200
    assert _quiz(client, token).status_code == 200
    blocked = _quiz(client, token)
    assert blocked.status_code == 429
    assert blocked.json()["detail"] == "出題太頻繁，請稍後再試"
    assert int(blocked.headers["retry-after"]) >= 1
    assert claude["calls"] == 2


def test_anonymous_quiz_does_not_consume_rate_limit(client, claude, monkeypatch):
    monkeypatch.setenv("QUIZ_RATE_LIMIT_COUNT", "1")
    assert _quiz(client).status_code == 401
    token = _unlock(client).json()["token"]
    assert _quiz(client, token).status_code == 200
    assert claude["calls"] == 1


def test_quiz_rate_limit_is_per_fly_client_ip(client, claude, monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "hatchpoke-api")
    monkeypatch.setenv("QUIZ_RATE_LIMIT_COUNT", "1")
    monkeypatch.setenv("QUIZ_GLOBAL_LIMIT_COUNT", "10")
    token = _unlock(client).json()["token"]
    assert _quiz(client, token, extra_headers={"Fly-Client-IP": "203.0.113.1"}).status_code == 200
    assert _quiz(client, token, extra_headers={"Fly-Client-IP": "203.0.113.1"}).status_code == 429
    assert _quiz(client, token, extra_headers={"Fly-Client-IP": "203.0.113.2"}).status_code == 200


def test_fly_client_ip_header_is_ignored_off_fly(client, claude, monkeypatch):
    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    monkeypatch.setenv("QUIZ_RATE_LIMIT_COUNT", "1")
    monkeypatch.setenv("QUIZ_GLOBAL_LIMIT_COUNT", "10")
    token = _unlock(client).json()["token"]
    assert _quiz(client, token, extra_headers={"Fly-Client-IP": "203.0.113.1"}).status_code == 200
    # 同一條連線、不同的假 header，不能藉此重算每 IP 額度。
    assert _quiz(client, token, extra_headers={"Fly-Client-IP": "203.0.113.2"}).status_code == 429


def test_global_quiz_limit_bounds_spend_across_ips(client, claude, monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "hatchpoke-api")
    monkeypatch.setenv("QUIZ_RATE_LIMIT_COUNT", "10")
    monkeypatch.setenv("QUIZ_GLOBAL_LIMIT_COUNT", "2")
    token = _unlock(client).json()["token"]
    assert _quiz(client, token, extra_headers={"Fly-Client-IP": "203.0.113.1"}).status_code == 200
    assert _quiz(client, token, extra_headers={"Fly-Client-IP": "203.0.113.2"}).status_code == 200
    blocked = _quiz(client, token, extra_headers={"Fly-Client-IP": "203.0.113.3"})
    assert blocked.status_code == 429
    assert claude["calls"] == 2


def test_unlock_rate_limit_blocks_guessing(client, claude, monkeypatch):
    monkeypatch.setenv("UNLOCK_RATE_LIMIT_COUNT", "2")
    assert _unlock(client, "nope-1").status_code == 401
    assert _unlock(client, "nope-2").status_code == 401
    blocked = _unlock(client, "correct-horse")
    assert blocked.status_code == 429
    assert int(blocked.headers["retry-after"]) >= 1
    assert claude["calls"] == 0


def test_successful_unlock_clears_failure_budget(client, monkeypatch):
    monkeypatch.setenv("UNLOCK_RATE_LIMIT_COUNT", "2")
    assert _unlock(client, "nope").status_code == 401
    assert _unlock(client).status_code == 200
    # 成功後計數清掉，下一次猜錯不是 429。
    assert _unlock(client, "nope").status_code == 401


def test_passcode_and_secret_rotation_invalidate_sessions(client, claude, monkeypatch):
    token = _unlock(client).json()["token"]
    monkeypatch.setenv("FAMILY_PASSCODE", "another-pass-1")
    assert _quiz(client, token).status_code == 401
    rotated = _unlock(client, "another-pass-1")
    assert rotated.status_code == 200
    assert _quiz(client, rotated.json()["token"]).status_code == 200

    monkeypatch.setenv("SESSION_SECRET", "rotated-session-secret-value")
    assert _quiz(client, rotated.json()["token"]).status_code == 401
    assert claude["calls"] == 1


def test_unicode_passcode_and_surrounding_spaces(client, monkeypatch):
    monkeypatch.setenv("FAMILY_PASSCODE", "家庭密碼甲")
    assert _unlock(client, "  家庭密碼甲  ").status_code == 200
    assert _unlock(client, "家庭密碼乙").status_code == 401


def test_missing_or_foreign_origin_forbidden(client, claude):
    token = _unlock(client).json()["token"]
    missing = client.post("/api/generate-quiz", json=QUIZ, headers={"Authorization": f"Bearer {token}"})
    assert missing.status_code == 403
    foreign = _quiz(client, token, origin="https://evil.example")
    assert foreign.status_code == 403
    assert claude["calls"] == 0
    unlock = client.post("/api/unlock", json={"passcode": "correct-horse"})
    assert unlock.status_code == 403


@pytest.mark.parametrize(
    "origin",
    [
        PAGES,
        "http://localhost:5500",
        "http://127.0.0.1:8001",
        "http://[::1]:8080",
    ],
)
def test_cors_allows_pages_and_local_dev(client, origin):
    response = client.get("/health", headers={"Origin": origin})
    assert response.headers["access-control-allow-origin"] == origin
    assert response.headers["access-control-allow-credentials"] == "true"


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example",
        "https://lorie0779-stack.github.io.evil.example",
        "http://localhost.evil.com",
        "null",
    ],
)
def test_cors_does_not_reflect_other_origins(client, origin):
    response = client.get("/health", headers={"Origin": origin})
    assert response.headers.get("access-control-allow-origin") != origin


def test_preflight_allows_authorization_from_pages(client):
    response = client.options(
        "/api/generate-quiz",
        headers={
            "Origin": PAGES,
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        },
    )
    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == PAGES
    allowed = response.headers["access-control-allow-headers"].lower()
    assert "authorization" in allowed
    assert "content-type" in allowed


def test_preflight_rejects_foreign_origin(client):
    response = client.options(
        "/api/unlock",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert response.status_code == 400
    assert response.headers.get("access-control-allow-origin") != "https://evil.example"


def test_session_probe(client):
    anonymous = client.get("/api/session", headers=ORIGIN)
    assert anonymous.status_code == 200
    assert anonymous.json() == {"unlocked": False, "configured": True}

    token = _unlock(client).json()["token"]
    unlocked = client.get(
        "/api/session",
        headers={**ORIGIN, "Authorization": f"Bearer {token}"},
    )
    assert unlocked.json()["unlocked"] is True


def test_health_stays_public(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "auth_configured": True}


def test_session_token_expiry_and_tamper():
    secret = "unit-test-session-secret"
    passcode = "correct-horse"
    now = int(time.time())
    token = issue_session_token(secret, passcode, 60, now=now)
    assert verify_session_token(token, secret, passcode, now=now + 30)
    assert not verify_session_token(token, secret, passcode, now=now + 61)
    assert not verify_session_token(token, "other-session-secret-value", passcode, now=now)
    body, sig = token.split(".", 1)
    flipped = ("A" if sig[0] != "A" else "B") + sig[1:]
    assert not verify_session_token(f"{body}.{flipped}", secret, passcode, now=now)
    far = issue_session_token(secret, passcode, MAX_SESSION_TTL + 120, now=now)
    assert not verify_session_token(far, secret, passcode, now=now)


def test_rate_window_expires(monkeypatch):
    clock = {"now": 1_000.0}
    monkeypatch.setattr(auth.time, "monotonic", lambda: clock["now"])
    limiter = auth.SlidingWindowLimiter()
    checks = [("ip", 1, 10.0)]
    assert limiter.allow(checks)
    assert not limiter.allow(checks)
    clock["now"] = 1_011.0
    assert limiter.allow(checks)


def test_invalid_limit_env_keeps_a_ceiling(monkeypatch):
    monkeypatch.setenv("QUIZ_RATE_LIMIT_COUNT", "0")
    monkeypatch.setenv("QUIZ_GLOBAL_LIMIT_COUNT", "nope")
    monkeypatch.setenv("QUIZ_RATE_LIMIT_WINDOW", "-5")
    settings = load_settings()
    assert settings.quiz_limit == 8
    assert settings.quiz_global_limit == 30
    assert settings.quiz_window == 600

    monkeypatch.setenv("QUIZ_GLOBAL_LIMIT_COUNT", "999999")
    assert load_settings().quiz_global_limit == 500


def test_frontend_and_server_no_longer_embed_the_token():
    html = (ROOT / "index.html").read_text(encoding="utf-8")
    backend = (ROOT / "server.py").read_text(encoding="utf-8")
    assert "API_TOKEN" not in html
    assert LEAKED_PUBLIC_TOKEN not in html
    assert "API_TOKEN" not in backend
    assert LEAKED_PUBLIC_TOKEN not in backend
    assert "/api/unlock" in html
    assert "credentials:'include'" in html
    assert "sessionStorage" in html
