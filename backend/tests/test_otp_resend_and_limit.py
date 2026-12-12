"""
Integration-style tests for OTP Resend, 30-second cooldown, 5/24h rolling
rate limit, remaining_attempts visibility, failed SMTP non-consumption, and
concurrency safety.
"""

import asyncio
import pytest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from bson import ObjectId
from httpx import AsyncClient, ASGITransport

from app.core.auth import hash_password


class InMemoryAuthDB:
    """Async MongoDB stub for auth.py OTP & password reset tests."""

    def __init__(self, users_docs):
        self.users_data = list(users_docs)
        self.otps_data = []
        self.audit_data = []

        self.users = self._Collection(self.users_data)
        self.password_reset_otps = self._Collection(self.otps_data)
        self.password_reset_audit = self._Collection(self.audit_data)

    class _Cursor:
        def __init__(self, docs):
            self._docs = docs

        async def to_list(self, _limit):
            return list(self._docs)

    class _Collection:
        def __init__(self, store):
            self._store = store

        def _match(self, doc, query):
            for k, v in query.items():
                if isinstance(v, dict):
                    if "$gte" in v:
                        val = doc.get(k)
                        if val is None:
                            return False
                        if val.tzinfo is None:
                            val = val.replace(tzinfo=timezone.utc)
                        if val < v["$gte"]:
                            return False
                    elif "$in" in v:
                        if doc.get(k) not in v["$in"]:
                            return False
                    elif "$ne" in v:
                        if doc.get(k) == v["$ne"]:
                            return False
                else:
                    if doc.get(k) != v:
                        return False
            return True

        async def find_one(self, query, sort=None):
            matches = [d for d in self._store if self._match(d, query)]
            if not matches:
                return None
            if sort:
                field, direction = sort[0]
                matches.sort(key=lambda d: d.get(field), reverse=(direction < 0))
            return matches[0]

        def find(self, query, sort=None):
            matches = [d for d in self._store if self._match(d, query)]
            if sort:
                field, direction = sort[0]
                matches.sort(key=lambda d: d.get(field), reverse=(direction < 0))
            return InMemoryAuthDB._Cursor(matches)

        async def count_documents(self, query):
            return sum(1 for d in self._store if self._match(d, query))

        async def insert_one(self, doc):
            copy = dict(doc)
            copy.setdefault("_id", ObjectId())
            self._store.append(copy)
            res = MagicMock()
            res.inserted_id = copy["_id"]
            return res

        async def update_one(self, query, update):
            res = MagicMock()
            for doc in self._store:
                if self._match(doc, query):
                    if "$set" in update:
                        doc.update(update["$set"])
                    if "$inc" in update:
                        for k, amt in update["$inc"].items():
                            doc[k] = doc.get(k, 0) + amt
                    res.matched_count = 1
                    return res
            res.matched_count = 0
            return res

        async def delete_one(self, query):
            for i, doc in enumerate(self._store):
                if self._match(doc, query):
                    self._store.pop(i)
                    return

        async def delete_many(self, query):
            self._store[:] = [d for d in self._store if not self._match(d, query)]


def _make_settings(mail_enabled=True):
    s = MagicMock()
    s.mail_enabled = mail_enabled
    s.jwt_secret = "test-jwt-secret-key"
    s.jwt_algorithm = "HS256"
    return s


class TestOTPResendAnd24hRateLimit:
    """Comprehensive endpoint tests for /forgot-password, /resend-otp, and /verify-otp."""

    @pytest.mark.asyncio
    async def test_cooldown_fresh_otp_invalidation_and_rolling_24h_limit(self):
        from app.main import app

        email = "alice@example.com"
        fake_db = InMemoryAuthDB([{
            "_id": ObjectId(),
            "name": "Alice",
            "email": email,
            "password_hash": hash_password("oldpass123"),
        }])
        sent_otps = []

        async def fake_send_email(to_email, to_name, otp):
            sent_otps.append(otp)
            return True

        with patch("app.api.v1.auth.get_database", return_value=fake_db), \
             patch("app.api.v1.auth.retry_db_read", new=lambda fn: fn()), \
             patch("app.api.v1.auth.settings", _make_settings(True)), \
             patch("app.api.v1.auth.send_password_reset_otp_email", side_effect=fake_send_email):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # 1. Initial OTP request -> succeeds, 4 remaining (hidden -> None), 30s cooldown
                r1 = await client.post("/api/v1/auth/forgot-password", json={"email": email})
                assert r1.status_code == 200
                assert r1.json()["resend_cooldown_seconds"] == 30
                assert r1.json()["remaining_attempts"] is None
                otp1 = sent_otps[-1]

                # 2. Immediate resend within 30s -> blocked with 429 cooldown
                r_cool = await client.post("/api/v1/auth/resend-otp", json={"email": email})
                assert r_cool.status_code == 429
                assert r_cool.json()["code"] == "OTP_COOLDOWN_ACTIVE"
                assert r_cool.json()["resend_cooldown_seconds"] >= 1
                assert len(sent_otps) == 1

                # Advance last audit timestamp >30s into the past to simulate 30s passing
                fake_db.audit_data[-1]["created_at"] -= timedelta(seconds=31)

                # 3. 2nd request (1st resend) -> succeeds, 3 remaining (shown!)
                r2 = await client.post("/api/v1/auth/resend-otp", json={"email": email})
                assert r2.status_code == 200
                assert r2.json()["remaining_attempts"] == 3
                assert r2.json()["resend_cooldown_seconds"] == 30
                otp2 = sent_otps[-1]

                # Previous OTP #1 MUST now be invalid if different from #2
                if otp1 != otp2:
                    v_old = await client.post("/api/v1/auth/verify-otp", json={"email": email, "otp": otp1})
                    assert v_old.status_code == 400

                # Simulate 30s passing for requests 3, 4, 5
                fake_db.audit_data[-1]["created_at"] -= timedelta(seconds=31)
                r3 = await client.post("/api/v1/auth/resend-otp", json={"email": email})
                assert r3.status_code == 200
                assert r3.json()["remaining_attempts"] == 2

                fake_db.audit_data[-1]["created_at"] -= timedelta(seconds=31)
                r4 = await client.post("/api/v1/auth/resend-otp", json={"email": email})
                assert r4.status_code == 200
                assert r4.json()["remaining_attempts"] == 1

                fake_db.audit_data[-1]["created_at"] -= timedelta(seconds=31)
                r5 = await client.post("/api/v1/auth/resend-otp", json={"email": email})
                assert r5.status_code == 200
                assert r5.json()["remaining_attempts"] == 0
                assert r5.json()["retry_after_seconds"] > 0
                otp5 = sent_otps[-1]

                # 4. 6th request within 24h -> blocked on BOTH resend-otp and forgot-password
                fake_db.audit_data[-1]["created_at"] -= timedelta(seconds=31)
                r6_resend = await client.post("/api/v1/auth/resend-otp", json={"email": email})
                assert r6_resend.status_code == 429
                assert r6_resend.json()["code"] == "OTP_MAX_LIMIT_REACHED"
                assert r6_resend.json()["remaining_attempts"] == 0

                r6_forgot = await client.post("/api/v1/auth/forgot-password", json={"email": email})
                assert r6_forgot.status_code == 429
                assert r6_forgot.json()["code"] == "OTP_MAX_LIMIT_REACHED"

                # 5. User can STILL verify the 5th valid OTP!
                v5 = await client.post("/api/v1/auth/verify-otp", json={"email": email, "otp": otp5})
                assert v5.status_code == 200
                assert "reset_token" in v5.json()

                # 6. Rolling 24h expiration: age the oldest audit record beyond 24 hours -> new request allowed!
                fake_db.audit_data[0]["created_at"] -= timedelta(hours=24, minutes=1)
                r_after_expiry = await client.post("/api/v1/auth/resend-otp", json={"email": email})
                assert r_after_expiry.status_code == 200
                assert r_after_expiry.json()["remaining_attempts"] == 0

    @pytest.mark.asyncio
    async def test_failed_email_does_not_consume_limit_or_invalidate_existing_otp(self):
        from app.main import app

        email = "bob@example.com"
        fake_db = InMemoryAuthDB([{
            "_id": ObjectId(),
            "name": "Bob",
            "email": email,
            "password_hash": hash_password("oldpass123"),
        }])
        sent_otps = []
        should_succeed = True

        async def flaky_email(to_email, to_name, otp):
            if should_succeed:
                sent_otps.append(otp)
                return True
            return False

        with patch("app.api.v1.auth.get_database", return_value=fake_db), \
             patch("app.api.v1.auth.retry_db_read", new=lambda fn: fn()), \
             patch("app.api.v1.auth.settings", _make_settings(True)), \
             patch("app.api.v1.auth.send_password_reset_otp_email", side_effect=flaky_email):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # 1st send succeeds -> audit count == 1
                r1 = await client.post("/api/v1/auth/forgot-password", json={"email": email})
                assert r1.status_code == 200
                assert len(fake_db.audit_data) == 1
                otp1 = sent_otps[0]

                # Advance 31s so cooldown passes, then fail SMTP
                fake_db.audit_data[0]["created_at"] -= timedelta(seconds=31)
                should_succeed = False

                r_fail = await client.post("/api/v1/auth/resend-otp", json={"email": email})
                assert r_fail.status_code == 503
                # Audit count must STILL be 1 (failed email didn't consume attempt!)
                assert len(fake_db.audit_data) == 1

                # Existing active OTP #1 must STILL verify!
                v1 = await client.post("/api/v1/auth/verify-otp", json={"email": email, "otp": otp1})
                assert v1.status_code == 200

    @pytest.mark.asyncio
    async def test_concurrent_resend_cannot_bypass_limit_or_cooldown(self):
        from app.main import app

        email = "conc@example.com"
        now = datetime.now(timezone.utc)
        # 4 requests already in last 24h (all >30s ago) -> only 1 slot left!
        fake_db = InMemoryAuthDB([{
            "_id": ObjectId(),
            "name": "Concurrent User",
            "email": email,
            "password_hash": hash_password("oldpass123"),
        }])
        for i in range(4):
            fake_db.audit_data.append({
                "_id": ObjectId(),
                "email": email,
                "purpose": "password_reset",
                "created_at": now - timedelta(minutes=10 - i),
            })

        async def slow_send(to_email, to_name, otp):
            await asyncio.sleep(0.02)
            return True

        with patch("app.api.v1.auth.get_database", return_value=fake_db), \
             patch("app.api.v1.auth.retry_db_read", new=lambda fn: fn()), \
             patch("app.api.v1.auth.settings", _make_settings(True)), \
             patch("app.api.v1.auth.send_password_reset_otp_email", side_effect=slow_send):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                responses = await asyncio.gather(*[
                    client.post("/api/v1/auth/resend-otp", json={"email": email})
                    for _ in range(5)
                ])

        ok_count = sum(1 for r in responses if r.status_code == 200)
        blocked_count = sum(1 for r in responses if r.status_code == 429)
        assert ok_count == 1
        assert blocked_count == 4
        assert len(fake_db.audit_data) == 5

    @pytest.mark.asyncio
    async def test_unregistered_email_never_triggers_smtp_on_resend(self):
        from app.main import app

        fake_db = InMemoryAuthDB([])
        smtp_mock = AsyncMock(return_value=True)

        with patch("app.api.v1.auth.get_database", return_value=fake_db), \
             patch("app.api.v1.auth.retry_db_read", new=lambda fn: fn()), \
             patch("app.api.v1.auth.settings", _make_settings(True)), \
             patch("app.api.v1.auth.send_password_reset_otp_email", new=smtp_mock):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                r1 = await client.post("/api/v1/auth/forgot-password", json={"email": "ghost@example.com"})
                r2 = await client.post("/api/v1/auth/resend-otp", json={"email": "ghost@example.com"})

        assert r1.status_code == 200
        assert r2.status_code == 200
        assert r1.json()["remaining_attempts"] is None
        assert r2.json()["remaining_attempts"] is None
        smtp_mock.assert_not_called()
        assert len(fake_db.otps_data) == 0
        assert len(fake_db.audit_data) == 0
