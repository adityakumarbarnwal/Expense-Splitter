"""
Tests for:
1. Friend-wise overall balance aggregation across multiple groups (balance_engine.py)
2. GET /api/v1/balances/friends endpoint & 503 handling on DB failure
3. Dashboard Recent Transactions group_name enrichment & missing-group fallback

Run with:
  cd backend
  venv\\Scripts\\python -m pytest tests/test_friend_balances.py -v
"""

import pytest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch
from bson import ObjectId
from httpx import AsyncClient, ASGITransport
from pymongo.errors import PyMongoError

from app.services.balance_engine import (
    compute_group_balances_from_docs,
    compute_friend_balances_from_data,
)


USER_ME = "507f1f77bcf86cd799439001"
USER_ARPIT = "507f1f77bcf86cd799439002"
USER_ROHIT = "507f1f77bcf86cd799439003"
USER_PRIYA = "507f1f77bcf86cd799439004"

GRP_FLATMATES = "607f1f77bcf86cd799439011"
GRP_TRIP = "607f1f77bcf86cd799439012"
GRP_FRIENDS = "607f1f77bcf86cd799439013"


def _users():
    return {
        USER_ME: {"name": "Aditya Barnwal", "email": "aditya@example.com", "avatar_url": None},
        USER_ARPIT: {"name": "Arpit Kumar", "email": "arpit@example.com", "avatar_url": None},
        USER_ROHIT: {"name": "Rohit Dutta", "email": "rohit@example.com", "avatar_url": None},
        USER_PRIYA: {"name": "Priya Nair", "email": "priya@example.com", "avatar_url": None},
    }


def _groups():
    return [
        {"_id": ObjectId(GRP_FLATMATES), "name": "Flatmates", "member_ids": [USER_ME, USER_ARPIT, USER_ROHIT]},
        {"_id": ObjectId(GRP_TRIP), "name": "Trip", "member_ids": [USER_ME, USER_ROHIT]},
        {"_id": ObjectId(GRP_FRIENDS), "name": "Friends", "member_ids": [USER_ME, USER_ARPIT, USER_ROHIT, USER_PRIYA]},
    ]


class TestFriendBalanceCalculation:
    """Unit tests for compute_friend_balances_from_data."""

    def test_empty_groups_returns_empty_summary(self):
        result = compute_friend_balances_from_data(
            current_user_id=USER_ME,
            groups=[],
            users_by_id={},
            expenses_by_group={},
            settlements_by_group={},
        )
        assert result["friends"] == []
        assert result["total_you_are_owed"] == 0.0
        assert result["total_you_owe"] == 0.0
        assert result["net_balance"] == 0.0

    def test_same_direction_multi_group_aggregation(self):
        """Arpit owes ₹385.12 in Flatmates and ₹46.23 in Friends -> ₹431.35 overall."""
        groups = [
            {"_id": ObjectId(GRP_FLATMATES), "name": "Flatmates", "member_ids": [USER_ME, USER_ARPIT]},
            {"_id": ObjectId(GRP_FRIENDS), "name": "Friends", "member_ids": [USER_ME, USER_ARPIT]},
        ]
        expenses = {
            GRP_FLATMATES: [{
                "payer_id": USER_ME,
                "amount": 770.24,
                "participants": [
                    {"user_id": USER_ME, "share": 385.12},
                    {"user_id": USER_ARPIT, "share": 385.12},
                ],
            }],
            GRP_FRIENDS: [{
                "payer_id": USER_ME,
                "amount": 92.46,
                "participants": [
                    {"user_id": USER_ME, "share": 46.23},
                    {"user_id": USER_ARPIT, "share": 46.23},
                ],
            }],
        }

        result = compute_friend_balances_from_data(
            current_user_id=USER_ME,
            groups=groups,
            users_by_id=_users(),
            expenses_by_group=expenses,
            settlements_by_group={},
        )

        assert len(result["friends"]) == 1
        arpit = result["friends"][0]
        assert arpit["friend_id"] == USER_ARPIT
        assert arpit["net_balance"] == 431.35
        assert arpit["status"] == "owes_you"
        assert arpit["shared_group_count"] == 2
        assert len(arpit["group_breakdown"]) == 2
        assert result["total_you_are_owed"] == 431.35
        assert result["total_you_owe"] == 0.0
        assert result["net_balance"] == 431.35

    def test_opposing_balances_cancel_correctly(self):
        """
        Friend owes you ₹500 in Flatmates, you owe friend ₹200 in Friends
        -> consolidated balance must be +₹300 (owes you), NOT two separate numbers.
        """
        groups = [
            {"_id": ObjectId(GRP_FLATMATES), "name": "Flatmates", "member_ids": [USER_ME, USER_ARPIT]},
            {"_id": ObjectId(GRP_FRIENDS), "name": "Friends", "member_ids": [USER_ME, USER_ARPIT]},
        ]
        expenses = {
            GRP_FLATMATES: [{
                "payer_id": USER_ME,
                "amount": 1000.0,
                "participants": [
                    {"user_id": USER_ME, "share": 500.0},
                    {"user_id": USER_ARPIT, "share": 500.0},
                ],
            }],
            GRP_FRIENDS: [{
                "payer_id": USER_ARPIT,
                "amount": 400.0,
                "participants": [
                    {"user_id": USER_ME, "share": 200.0},
                    {"user_id": USER_ARPIT, "share": 200.0},
                ],
            }],
        }

        result = compute_friend_balances_from_data(
            current_user_id=USER_ME,
            groups=groups,
            users_by_id=_users(),
            expenses_by_group=expenses,
            settlements_by_group={},
        )

        arpit = result["friends"][0]
        assert arpit["net_balance"] == 300.0
        assert arpit["status"] == "owes_you"
        breakdown_map = {b["group_name"]: b["net_balance"] for b in arpit["group_breakdown"]}
        assert breakdown_map == {"Flatmates": 500.0, "Friends": -200.0}
        assert result["net_balance"] == 300.0

    def test_exact_opposing_balances_settle_to_zero_with_breakdown(self):
        """+200 in Flatmates and -200 in Friends -> overall 0.00 (settled), both breakdown lines visible."""
        groups = [
            {"_id": ObjectId(GRP_FLATMATES), "name": "Flatmates", "member_ids": [USER_ME, USER_ARPIT]},
            {"_id": ObjectId(GRP_FRIENDS), "name": "Friends", "member_ids": [USER_ME, USER_ARPIT]},
        ]
        expenses = {
            GRP_FLATMATES: [{
                "payer_id": USER_ME,
                "amount": 400.0,
                "participants": [
                    {"user_id": USER_ME, "share": 200.0},
                    {"user_id": USER_ARPIT, "share": 200.0},
                ],
            }],
            GRP_FRIENDS: [{
                "payer_id": USER_ARPIT,
                "amount": 400.0,
                "participants": [
                    {"user_id": USER_ME, "share": 200.0},
                    {"user_id": USER_ARPIT, "share": 200.0},
                ],
            }],
        }

        result = compute_friend_balances_from_data(
            current_user_id=USER_ME,
            groups=groups,
            users_by_id=_users(),
            expenses_by_group=expenses,
            settlements_by_group={},
        )

        arpit = result["friends"][0]
        assert arpit["net_balance"] == 0.0
        assert arpit["status"] == "settled"
        assert len(arpit["group_breakdown"]) == 2
        assert result["net_balance"] == 0.0

    def test_partial_and_full_settlements_and_edits(self):
        """Partial settlement, edited settlement, and full settlement update balances cleanly."""
        groups = [
            {"_id": ObjectId(GRP_TRIP), "name": "Trip", "member_ids": [USER_ME, USER_ROHIT]},
        ]
        expenses = {
            GRP_TRIP: [{
                "payer_id": USER_ROHIT,
                "amount": 1000.0,
                "participants": [
                    {"user_id": USER_ME, "share": 500.0},
                    {"user_id": USER_ROHIT, "share": 500.0},
                ],
            }],
        }

        # Partial settlement: user pays Rohit ₹300 -> owes ₹200
        res_partial = compute_friend_balances_from_data(
            current_user_id=USER_ME,
            groups=groups,
            users_by_id=_users(),
            expenses_by_group=expenses,
            settlements_by_group={
                GRP_TRIP: [{"payer_id": USER_ME, "receiver_id": USER_ROHIT, "amount": 300.0}]
            },
        )
        assert res_partial["friends"][0]["net_balance"] == -200.0
        assert res_partial["friends"][0]["status"] == "you_owe"

        # Settlement edited from 300 -> 500 -> settled!
        res_edited = compute_friend_balances_from_data(
            current_user_id=USER_ME,
            groups=groups,
            users_by_id=_users(),
            expenses_by_group=expenses,
            settlements_by_group={
                GRP_TRIP: [{"payer_id": USER_ME, "receiver_id": USER_ROHIT, "amount": 500.0}]
            },
        )
        assert res_edited["friends"][0]["net_balance"] == 0.0
        assert res_edited["friends"][0]["status"] == "settled"
        assert res_edited["friends"][0]["group_breakdown"] == []

    def test_consistency_between_group_and_friend_balances(self):
        """Sum of consolidated friend net balances across all friends == sum of user's group net balances."""
        groups = _groups()
        users = _users()
        expenses = {
            GRP_FLATMATES: [{
                "payer_id": USER_ME,
                "amount": 900.0,
                "participants": [
                    {"user_id": USER_ME, "share": 300.0},
                    {"user_id": USER_ARPIT, "share": 300.0},
                    {"user_id": USER_ROHIT, "share": 300.0},
                ],
            }],
            GRP_TRIP: [{
                "payer_id": USER_ROHIT,
                "amount": 500.0,
                "participants": [
                    {"user_id": USER_ME, "share": 250.0},
                    {"user_id": USER_ROHIT, "share": 250.0},
                ],
            }],
            GRP_FRIENDS: [{
                "payer_id": USER_PRIYA,
                "amount": 800.0,
                "participants": [
                    {"user_id": USER_ME, "share": 200.0},
                    {"user_id": USER_ARPIT, "share": 200.0},
                    {"user_id": USER_ROHIT, "share": 200.0},
                    {"user_id": USER_PRIYA, "share": 200.0},
                ],
            }],
        }
        settlements = {
            GRP_FLATMATES: [{"payer_id": USER_ARPIT, "receiver_id": USER_ME, "amount": 100.0}],
        }

        friend_summary = compute_friend_balances_from_data(
            current_user_id=USER_ME,
            groups=groups,
            users_by_id=users,
            expenses_by_group=expenses,
            settlements_by_group=settlements,
        )

        # Compute authoritative group-level sum for USER_ME
        expected_net = 0.0
        for g in groups:
            gid = str(g["_id"])
            m_ids = g["member_ids"]
            m_names = {uid: users[uid]["name"] for uid in m_ids}
            gb = compute_group_balances_from_docs(
                m_ids, m_names, expenses.get(gid, []), settlements.get(gid, [])
            )
            expected_net += gb[USER_ME]["net_balance"]

        friend_net_sum = sum(f["net_balance"] for f in friend_summary["friends"])
        assert round(friend_net_sum, 2) == round(expected_net, 2)
        assert friend_summary["net_balance"] == round(expected_net, 2)


class TestFriendBalancesEndpointAndDashboard:
    """API tests with mocked DB and authenticated user."""

    @pytest.mark.asyncio
    async def test_get_friend_balances_endpoint_200(self):
        from app.main import app
        from app.core.auth import get_current_user

        mock_user = {"_id": ObjectId(USER_ME), "name": "Aditya", "email": "aditya@example.com"}
        mock_response = {
            "friends": [
                {
                    "friend_id": USER_ARPIT,
                    "friend_name": "Arpit Kumar",
                    "friend_email": "arpit@example.com",
                    "avatar_url": None,
                    "net_balance": 300.0,
                    "status": "owes_you",
                    "shared_group_count": 2,
                    "group_breakdown": [
                        {"group_id": GRP_FLATMATES, "group_name": "Flatmates", "net_balance": 500.0},
                        {"group_id": GRP_FRIENDS, "group_name": "Friends", "net_balance": -200.0},
                    ],
                }
            ],
            "total_you_are_owed": 300.0,
            "total_you_owe": 0.0,
            "net_balance": 300.0,
        }

        app.dependency_overrides[get_current_user] = lambda: mock_user
        try:
            with patch("app.api.v1.balances.get_database", return_value=MagicMock()), \
                 patch("app.api.v1.balances.calculate_friend_balances", new=AsyncMock(return_value=mock_response)):
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                    resp = await client.get("/api/v1/balances/friends")
            assert resp.status_code == 200
            data = resp.json()
            assert data["net_balance"] == 300.0
            assert data["friends"][0]["friend_name"] == "Arpit Kumar"
            assert len(data["friends"][0]["group_breakdown"]) == 2
        finally:
            app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_get_friend_balances_db_error_returns_503(self):
        from app.main import app
        from app.core.auth import get_current_user

        mock_user = {"_id": ObjectId(USER_ME), "name": "Aditya", "email": "aditya@example.com"}
        app.dependency_overrides[get_current_user] = lambda: mock_user
        try:
            with patch("app.api.v1.balances.get_database", return_value=MagicMock()), \
                 patch(
                     "app.api.v1.balances.calculate_friend_balances",
                     new=AsyncMock(side_effect=PyMongoError("timeout")),
                 ):
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                    resp = await client.get("/api/v1/balances/friends")
            assert resp.status_code == 503
        finally:
            app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_dashboard_includes_group_name_and_handles_missing_group(self):
        from app.main import app
        from app.core.auth import get_current_user

        now = datetime.now(timezone.utc)
        mock_user = {"_id": ObjectId(USER_ME), "name": "Aditya", "email": "aditya@example.com"}
        group_id_obj = ObjectId(GRP_FLATMATES)

        class AsyncCursorMock:
            def __init__(self, docs):
                self._docs = docs
            def __aiter__(self):
                self._iter = iter(self._docs)
                return self
            async def __anext__(self):
                try:
                    return next(self._iter)
                except StopIteration:
                    raise StopAsyncIteration
            async def to_list(self, _limit):
                return self._docs

        mock_db = MagicMock()
        mock_db.groups.find.return_value = AsyncCursorMock([
            {"_id": group_id_obj, "name": "Flatmates", "description": None, "member_ids": [USER_ME], "created_at": now}
        ])
        mock_db.users.find.return_value = AsyncCursorMock([
            {"_id": ObjectId(USER_ME), "name": "Aditya"}
        ])
        mock_db.expenses.find.side_effect = [
            # First call: batch expenses for balance calc
            AsyncCursorMock([]),
            # Second call: recent_expenses_raw
            AsyncCursorMock([
                {
                    "_id": ObjectId(),
                    "group_id": GRP_FLATMATES,
                    "description": "Groceries",
                    "amount": 450.0,
                    "payer_id": USER_ME,
                    "payer_name": "Aditya",
                    "participants": [{"user_id": USER_ME, "name": "Aditya", "share": 450.0}],
                    "note": None,
                    "created_by": USER_ME,
                    "created_at": now,
                    "updated_at": now,
                },
                {
                    "_id": ObjectId(),
                    "group_id": "missing_group_id",
                    "description": "Orphaned Item",
                    "amount": 100.0,
                    "payer_id": USER_ME,
                    "payer_name": "Aditya",
                    "participants": [{"user_id": USER_ME, "name": "Aditya", "share": 100.0}],
                    "note": None,
                    "created_by": USER_ME,
                    "created_at": now,
                    "updated_at": now,
                },
            ]),
        ]
        mock_db.settlements.find.return_value = AsyncCursorMock([])

        app.dependency_overrides[get_current_user] = lambda: mock_user
        try:
            with patch("app.api.v1.dashboard.get_database", return_value=mock_db):
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                    resp = await client.get("/api/v1/dashboard")
            assert resp.status_code == 200
            recent = resp.json()["recent_expenses"]
            assert len(recent) == 2
            assert recent[0]["description"] == "Groceries"
            assert recent[0]["group_name"] == "Flatmates"
            assert recent[1]["description"] == "Orphaned Item"
            assert recent[1]["group_name"] is None
        finally:
            app.dependency_overrides.clear()
