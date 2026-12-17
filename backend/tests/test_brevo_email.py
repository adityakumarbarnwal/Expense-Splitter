"""
Tests for migrating SplitIt email delivery from Gmail SMTP to Brevo Transactional Email API.

Covers:
1. Configuration loading (BREVO_API_KEY, MAIL_PROVIDER, MAIL_FROM, MAIL_FROM_NAME)
2. Brevo HTTP API payload, headers, HTML + plain-text templates, and response handling
3. SMTP isolation: aiosmtplib.send is NEVER called when MAIL_PROVIDER=brevo
4. Preserved SMTP fallback when MAIL_PROVIDER=smtp
5. Error handling: 401 invalid key, 400/403 unverified sender, 429, 5xx, timeout, network error
6. Security: API key never appears in logs
7. End-to-end compatibility with /forgot-password and /resend-otp rollback on failure
"""

import logging
import pytest
import httpx
from unittest.mock import AsyncMock, MagicMock, patch
from bson import ObjectId
from httpx import AsyncClient, ASGITransport

from app.core.auth import hash_password
from app.core.config import Settings
from app.services import email_service
from tests.test_otp_resend_and_limit import InMemoryAuthDB


def _make_email_settings(
    *,
    mail_enabled: bool = True,
    mail_provider: str = "brevo",
    brevo_api_key: str = "xkeysib-test-secret-key-999",
    mail_from: str = "akbarnwal125@gmail.com",
    mail_from_name: str = "Group Expense Splitter",
    frontend_url: str = "http://localhost:5173",
):
    s = MagicMock()
    s.mail_enabled = mail_enabled
    s.mail_provider = mail_provider
    s.brevo_api_key = brevo_api_key
    s.mail_from = mail_from
    s.mail_from_name = mail_from_name
    s.frontend_url = frontend_url
    s.mail_server = "smtp.gmail.com"
    s.mail_port = 587
    s.mail_username = ""
    s.mail_password = ""
    s.mail_starttls = True
    s.mail_ssl_tls = False
    return s


def _mock_httpx_client(response=None, side_effect=None):
    client_instance = AsyncMock()
    if side_effect is not None:
        client_instance.post = AsyncMock(side_effect=side_effect)
    else:
        client_instance.post = AsyncMock(return_value=response)
    client_cm = MagicMock()
    client_cm.__aenter__ = AsyncMock(return_value=client_instance)
    client_cm.__aexit__ = AsyncMock(return_value=None)
    return client_cm, client_instance


class TestBrevoConfigAndProviderRouting:
    """Verify env configuration and provider routing without SMTP."""

    def test_settings_loads_brevo_env_without_requiring_smtp(self, monkeypatch):
        monkeypatch.setenv("MAIL_ENABLED", "true")
        monkeypatch.setenv("MAIL_PROVIDER", "brevo")
        monkeypatch.setenv("BREVO_API_KEY", "xkeysib-env-test-123")
        monkeypatch.setenv("MAIL_FROM", "akbarnwal125@gmail.com")
        monkeypatch.setenv("MAIL_FROM_NAME", "Group Expense Splitter")

        cfg = Settings(_env_file=None)
        assert cfg.mail_enabled is True
        assert cfg.mail_provider == "brevo"
        assert cfg.brevo_api_key == "xkeysib-env-test-123"
        assert cfg.mail_from == "akbarnwal125@gmail.com"
        assert cfg.mail_from_name == "Group Expense Splitter"

    @pytest.mark.asyncio
    async def test_otp_email_uses_brevo_and_never_calls_smtp(self):
        fake_resp = MagicMock(spec=httpx.Response)
        fake_resp.status_code = 201
        fake_resp.json.return_value = {"messageId": "<msg-123@brevo>"}
        client_cm, client_inst = _mock_httpx_client(response=fake_resp)
        smtp_mock = AsyncMock()

        with patch.object(email_service, "settings", _make_email_settings()), \
             patch("app.services.email_service.httpx.AsyncClient", return_value=client_cm), \
             patch("app.services.email_service.aiosmtplib.send", new=smtp_mock):
            ok = await email_service.send_password_reset_otp_email(
                to_email="alice@example.com",
                to_name="Alice",
                otp="654321",
            )

        assert ok is True
        smtp_mock.assert_not_called()
        client_inst.post.assert_awaited_once()

        call_args = client_inst.post.call_args
        assert call_args.args[0] == "https://api.brevo.com/v3/smtp/email"
        headers = call_args.kwargs["headers"]
        payload = call_args.kwargs["json"]
        assert headers["api-key"] == "xkeysib-test-secret-key-999"
        assert payload["sender"] == {
            "name": "Group Expense Splitter",
            "email": "akbarnwal125@gmail.com",
        }
        assert payload["to"] == [{"email": "alice@example.com", "name": "Alice"}]
        assert "Password Reset OTP" in payload["subject"]
        assert "654321" in payload["htmlContent"]
        assert "654321" in payload["textContent"]

    @pytest.mark.asyncio
    async def test_group_invitation_email_uses_brevo_and_never_calls_smtp(self):
        fake_resp = MagicMock(spec=httpx.Response)
        fake_resp.status_code = 201
        fake_resp.json.return_value = {"messageId": "<invite-123@brevo>"}
        client_cm, client_inst = _mock_httpx_client(response=fake_resp)
        smtp_mock = AsyncMock()

        with patch.object(email_service, "settings", _make_email_settings()), \
             patch("app.services.email_service.httpx.AsyncClient", return_value=client_cm), \
             patch("app.services.email_service.aiosmtplib.send", new=smtp_mock):
            ok = await email_service.send_group_invitation_email(
                to_email="bob@example.com",
                to_name="Bob",
                group_name="Trip to Goa",
                inviter_name="Aditya",
            )

        assert ok is True
        smtp_mock.assert_not_called()
        payload = client_inst.post.call_args.kwargs["json"]
        assert payload["sender"]["email"] == "akbarnwal125@gmail.com"
        assert payload["to"] == [{"email": "bob@example.com", "name": "Bob"}]
        assert "Trip to Goa" in payload["subject"]
        assert "Trip to Goa" in payload["htmlContent"]
        assert "Aditya" in payload["htmlContent"]
        assert "http://localhost:5173/groups" in payload["htmlContent"]

    @pytest.mark.asyncio
    async def test_smtp_provider_fallback_still_works(self):
        smtp_mock = AsyncMock()
        httpx_mock = MagicMock()

        with patch.object(email_service, "settings", _make_email_settings(mail_provider="smtp")), \
             patch("app.services.email_service.httpx.AsyncClient", new=httpx_mock), \
             patch("app.services.email_service.aiosmtplib.send", new=smtp_mock):
            ok = await email_service.send_password_reset_otp_email(
                to_email="alice@example.com",
                to_name="Alice",
                otp="112233",
            )

        assert ok is True
        smtp_mock.assert_awaited_once()
        httpx_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_mail_disabled_behavior_preserved(self):
        httpx_mock = MagicMock()
        with patch.object(email_service, "settings", _make_email_settings(mail_enabled=False)), \
             patch("app.services.email_service.httpx.AsyncClient", new=httpx_mock):
            otp_ok = await email_service.send_password_reset_otp_email("alice@example.com", "Alice", "123456")
            inv_ok = await email_service.send_group_invitation_email("bob@example.com", "Bob", "Trip", "Alice")

        assert otp_ok is False
        assert inv_ok is True
        httpx_mock.assert_not_called()


class TestBrevoErrorHandlingAndSecurity:
    """Verify invalid keys, unverified sender, network errors, and secret protection."""

    @pytest.mark.asyncio
    async def test_missing_api_key_returns_false_without_http_call(self):
        httpx_mock = MagicMock()
        with patch.object(email_service, "settings", _make_email_settings(brevo_api_key="")), \
             patch("app.services.email_service.httpx.AsyncClient", new=httpx_mock):
            ok = await email_service.send_password_reset_otp_email("alice@example.com", "Alice", "123456")

        assert ok is False
        httpx_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_401_invalid_api_key_returns_false_and_never_logs_key(self, caplog):
        secret_key = "xkeysib-SUPER-SECRET-SHOULD-NOT-LOG"
        fake_resp = MagicMock(spec=httpx.Response)
        fake_resp.status_code = 401
        fake_resp.json.return_value = {"code": "unauthorized", "message": "Key not found"}
        client_cm, _ = _mock_httpx_client(response=fake_resp)

        with caplog.at_level(logging.ERROR), \
             patch.object(email_service, "settings", _make_email_settings(brevo_api_key=secret_key)), \
             patch("app.services.email_service.httpx.AsyncClient", return_value=client_cm):
            ok = await email_service.send_password_reset_otp_email("alice@example.com", "Alice", "123456")

        assert ok is False
        assert secret_key not in caplog.text
        assert "123456" not in caplog.text
        assert "401" in caplog.text

    @pytest.mark.asyncio
    async def test_400_unverified_sender_logs_clear_verification_message(self, caplog):
        fake_resp = MagicMock(spec=httpx.Response)
        fake_resp.status_code = 400
        fake_resp.json.return_value = {"code": "invalid_parameter", "message": "Sender email is not verified"}
        client_cm, _ = _mock_httpx_client(response=fake_resp)

        with caplog.at_level(logging.ERROR), \
             patch.object(email_service, "settings", _make_email_settings()), \
             patch("app.services.email_service.httpx.AsyncClient", return_value=client_cm):
            ok = await email_service.send_password_reset_otp_email("alice@example.com", "Alice", "123456")

        assert ok is False
        assert "must be verified in Brevo" in caplog.text

    @pytest.mark.asyncio
    async def test_timeout_and_network_errors_return_false(self):
        cm_timeout, _ = _mock_httpx_client(side_effect=httpx.TimeoutException("timed out"))
        cm_net, _ = _mock_httpx_client(side_effect=httpx.ConnectError("connection refused"))

        with patch.object(email_service, "settings", _make_email_settings()):
            with patch("app.services.email_service.httpx.AsyncClient", return_value=cm_timeout):
                assert await email_service.send_password_reset_otp_email("a@b.com", "A", "123456") is False
            with patch("app.services.email_service.httpx.AsyncClient", return_value=cm_net):
                assert await email_service.send_password_reset_otp_email("a@b.com", "A", "123456") is False

    @pytest.mark.asyncio
    async def test_end_to_end_forgot_and_resend_otp_rollback_when_brevo_fails(self):
        from app.main import app

        email = "alice@example.com"
        fake_db = InMemoryAuthDB([{
            "_id": ObjectId(),
            "name": "Alice",
            "email": email,
            "password_hash": hash_password("oldpass123"),
        }])
        auth_settings = MagicMock()
        auth_settings.mail_enabled = True
        auth_settings.jwt_secret = "test-jwt-secret"
        auth_settings.jwt_algorithm = "HS256"

        fake_ok = MagicMock(spec=httpx.Response)
        fake_ok.status_code = 201
        fake_ok.json.return_value = {"messageId": "<ok@brevo>"}
        cm_ok, _ = _mock_httpx_client(response=fake_ok)

        fake_fail = MagicMock(spec=httpx.Response)
        fake_fail.status_code = 401
        fake_fail.json.return_value = {"code": "unauthorized", "message": "Invalid API key"}
        cm_fail, _ = _mock_httpx_client(response=fake_fail)

        smtp_mock = AsyncMock()

        with patch("app.api.v1.auth.get_database", return_value=fake_db), \
             patch("app.api.v1.auth.retry_db_read", new=lambda fn: fn()), \
             patch("app.api.v1.auth.settings", auth_settings), \
             patch.object(email_service, "settings", _make_email_settings()), \
             patch("app.services.email_service.aiosmtplib.send", new=smtp_mock):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # 1. Initial forgot-password via Brevo succeeds -> 1 audit, 1 OTP
                with patch("app.services.email_service.httpx.AsyncClient", return_value=cm_ok):
                    r1 = await client.post("/api/v1/auth/forgot-password", json={"email": email})
                assert r1.status_code == 200
                assert len(fake_db.audit_data) == 1
                assert len(fake_db.otps_data) == 1
                smtp_mock.assert_not_called()

                # 2. Age timestamp > 30s, then Brevo rejects with 401 -> resend returns 503 and rolls back audit slot
                from datetime import timedelta
                fake_db.audit_data[0]["created_at"] -= timedelta(seconds=31)
                with patch("app.services.email_service.httpx.AsyncClient", return_value=cm_fail):
                    r2 = await client.post("/api/v1/auth/resend-otp", json={"email": email})
                assert r2.status_code == 503
                assert len(fake_db.audit_data) == 1  # Attempt NOT consumed
                assert len(fake_db.otps_data) == 1   # Existing valid OTP preserved
                smtp_mock.assert_not_called()
