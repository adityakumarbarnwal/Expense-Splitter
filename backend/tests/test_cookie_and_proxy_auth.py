"""
Tests for production JWT httpOnly cookie configuration, SameSite=Lax, Secure flag,
Cache-Control no-store on /api/* responses, and cookie round-trip auth lifecycle.
"""

import pytest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
from bson import ObjectId
from httpx import AsyncClient, ASGITransport

from app.core.auth import hash_password
from app.core.config import Settings
from tests.test_otp_resend_and_limit import InMemoryAuthDB


def _make_cookie_settings(*, cookie_secure: bool, jwt_expires_minutes: int = 10080):
    s = MagicMock()
    s.cookie_secure = cookie_secure
    s.jwt_expires_minutes = jwt_expires_minutes
    s.jwt_secret = "test-jwt-secret-key"
    s.jwt_algorithm = "HS256"
    s.mail_enabled = False
    return s


class TestCookieSecurityConfig:
    def test_cookie_secure_defaults_false_and_reads_env(self, monkeypatch):
        s_default = Settings(_env_file=None)
        assert s_default.cookie_secure is False

        monkeypatch.setenv("COOKIE_SECURE", "true")
        s_prod = Settings(_env_file=None)
        assert s_prod.cookie_secure is True

    def test_cookie_max_age_matches_jwt_expires_minutes(self):
        from app.api.v1 import auth as auth_routes
        assert auth_routes.COOKIE_MAX_AGE == auth_routes.settings.jwt_expires_minutes * 60


class TestAuthCookieAttributesAndLifecycle:
    @pytest.mark.asyncio
    async def test_login_and_logout_production_secure_cookie_and_lifecycle(self):
        from app.main import app

        user_id = ObjectId()
        email = "produser@example.com"
        now = datetime.now(timezone.utc)
        fake_db = InMemoryAuthDB([{
            "_id": user_id,
            "name": "Prod User",
            "email": email,
            "password_hash": hash_password("password123"),
            "created_at": now,
            "updated_at": now,
        }])
        prod_settings = _make_cookie_settings(cookie_secure=True)

        with patch("app.api.v1.auth.get_database", return_value=fake_db), \
             patch("app.core.auth.get_database", return_value=fake_db), \
             patch("app.api.v1.auth.retry_db_read", new=lambda fn: fn()), \
             patch("app.core.auth.retry_db_read", new=lambda fn: fn()), \
             patch("app.api.v1.auth.settings", prod_settings), \
             patch("app.core.auth.settings", prod_settings):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="https://splitit-snowy.vercel.app") as client:
                # 1. Unauthenticated /auth/me -> 401
                r_unauth = await client.get("/api/v1/auth/me")
                assert r_unauth.status_code == 401
                assert "no-store" in r_unauth.headers.get("cache-control", "").lower()

                # 2. Login -> 200 OK with HttpOnly, Secure, SameSite=lax, Max-Age=604800, Path=/, host-only
                r_login = await client.post(
                    "/api/v1/auth/login",
                    json={"email": email, "password": "password123"},
                )
                assert r_login.status_code == 200
                set_cookie = r_login.headers.get("set-cookie", "")
                lower_sc = set_cookie.lower()
                assert "access_token=" in lower_sc
                assert "httponly" in lower_sc
                assert "secure" in lower_sc
                assert "samesite=lax" in lower_sc
                assert "max-age=604800" in lower_sc
                assert "path=/" in lower_sc
                assert "domain=" not in lower_sc  # Must remain host-only
                assert "no-store" in r_login.headers.get("cache-control", "").lower()
                assert "access_token" not in r_login.json()  # Token never exposed in JSON body

                # 3. Subsequent authenticated /auth/me -> 200 OK via cookie jar
                r_me = await client.get("/api/v1/auth/me")
                assert r_me.status_code == 200
                assert r_me.json()["email"] == email

                # 4. Logout -> clears cookie cleanly with matching Secure/SameSite/Path/HttpOnly
                r_logout = await client.post("/api/v1/auth/logout")
                assert r_logout.status_code == 200
                logout_sc = r_logout.headers.get("set-cookie", "").lower()
                assert "access_token=" in logout_sc
                assert "httponly" in logout_sc
                assert "secure" in logout_sc
                assert "samesite=lax" in logout_sc
                assert "path=/" in logout_sc

                # 5. /auth/me after logout -> 401
                r_after = await client.get("/api/v1/auth/me")
                assert r_after.status_code == 401

    @pytest.mark.asyncio
    async def test_register_respects_local_cookie_secure_false(self):
        from app.main import app

        fake_db = InMemoryAuthDB([])
        dev_settings = _make_cookie_settings(cookie_secure=False)

        with patch("app.api.v1.auth.get_database", return_value=fake_db), \
             patch("app.api.v1.auth.retry_db_read", new=lambda fn: fn()), \
             patch("app.api.v1.auth.settings", dev_settings), \
             patch("app.core.auth.settings", dev_settings):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost:5173") as client:
                r_reg = await client.post(
                    "/api/v1/auth/register",
                    json={"name": "Dev User", "email": "dev@example.com", "password": "password123"},
                )
                assert r_reg.status_code == 201
                sc = r_reg.headers.get("set-cookie", "").lower()
                assert "access_token=" in sc
                assert "httponly" in sc
                assert "samesite=lax" in sc
                assert "max-age=604800" in sc
                assert "path=/" in sc
                assert "; secure" not in sc
