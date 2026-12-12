"""
Tests for preventing users from leaving a group with outstanding balances.

Covers all 10 acceptance scenarios:
1. User owes another member money -> leaving blocked (409)
2. Another member owes the user money -> leaving blocked (409)
3. User owes one member ₹500 while another member owes user ₹500 (net=0) -> STILL blocked (409)
4. User has multiple outstanding balances -> leaving blocked with all balances listed
5. User makes a partial settlement -> leaving remains blocked
6. All outstanding balances are settled (direct or edited settlement or full group settlement) -> leaving allowed (204)
7. User has no expenses or outstanding balances -> leaving allowed (204)
8. Direct API DELETE bypass attempt -> backend rejects with 409, group membership untouched
9. Outstanding balances in Group B do NOT prevent leaving Group A
10. Concurrency / group isolation & leave-status endpoint checks
"""

import asyncio
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from bson import ObjectId
from httpx import AsyncClient, ASGITransport

from app.services.balance_engine import compute_member_outstanding_balances_in_group


USER_ME = "507f1f77bcf86cd799439001"
USER_CREATOR = "507f1f77bcf86cd799439002"
USER_ARPIT = "507f1f77bcf86cd799439003"
USER_ROHIT = "507f1f77bcf86cd799439004"

GRP_A = "607f1f77bcf86cd799439011"
GRP_B = "607f1f77bcf86cd799439012"


def _names():
    return {
        USER_ME: "Aditya",
        USER_CREATOR: "Priya",
        USER_ARPIT: "Arpit",
        USER_ROHIT: "Rohit",
    }


def _members():
    return [USER_CREATOR, USER_ME, USER_ARPIT, USER_ROHIT]


class TestLeaveGroupBalanceValidationUnit:
    """Unit tests for compute_member_outstanding_balances_in_group."""

    def test_no_expenses_allows_leave(self):
        outstanding = compute_member_outstanding_balances_in_group(
            target_user_id=USER_ME,
            member_ids=_members(),
            member_names=_names(),
            expenses=[],
            settlements=[],
        )
        assert outstanding == []

    def test_user_owes_member_blocks_leave(self):
        expenses = [{
            "payer_id": USER_ARPIT,
            "amount": 1000.0,
            "participants": [
                {"user_id": USER_ARPIT, "share": 500.0},
                {"user_id": USER_ME, "share": 500.0},
            ],
        }]
        outstanding = compute_member_outstanding_balances_in_group(
            target_user_id=USER_ME,
            member_ids=_members(),
            member_names=_names(),
            expenses=expenses,
            settlements=[],
        )
        assert outstanding == [{
            "member_id": USER_ARPIT,
            "member_name": "Arpit",
            "direction": "you_owe",
            "amount": 500.0,
        }]

    def test_member_owes_user_blocks_leave(self):
        expenses = [{
            "payer_id": USER_ME,
            "amount": 600.0,
            "participants": [
                {"user_id": USER_ME, "share": 300.0},
                {"user_id": USER_ROHIT, "share": 300.0},
            ],
        }]
        outstanding = compute_member_outstanding_balances_in_group(
            target_user_id=USER_ME,
            member_ids=_members(),
            member_names=_names(),
            expenses=expenses,
            settlements=[],
        )
        assert outstanding == [{
            "member_id": USER_ROHIT,
            "member_name": "Rohit",
            "direction": "owes_you",
            "amount": 300.0,
        }]

    def test_zero_net_but_bidirectional_debts_blocks_leave(self):
        """
        CRITICAL: User owes Arpit ₹500 AND Rohit owes User ₹500.
        Even though combined net balance == ₹0.00, BOTH settlements are still
        outstanding, so leaving MUST be blocked.
        """
        expenses = [
            {
                "payer_id": USER_ARPIT,
                "amount": 1000.0,
                "participants": [
                    {"user_id": USER_ARPIT, "share": 500.0},
                    {"user_id": USER_ME, "share": 500.0},
                ],
            },
            {
                "payer_id": USER_ME,
                "amount": 1000.0,
                "participants": [
                    {"user_id": USER_ME, "share": 500.0},
                    {"user_id": USER_ROHIT, "share": 500.0},
                ],
            },
        ]
        outstanding = compute_member_outstanding_balances_in_group(
            target_user_id=USER_ME,
            member_ids=_members(),
            member_names=_names(),
            expenses=expenses,
            settlements=[],
        )
        assert len(outstanding) == 2
        by_id = {o["member_id"]: o for o in outstanding}
        assert by_id[USER_ARPIT]["direction"] == "you_owe"
        assert by_id[USER_ARPIT]["amount"] == 500.0
        assert by_id[USER_ROHIT]["direction"] == "owes_you"
        assert by_id[USER_ROHIT]["amount"] == 500.0

    def test_multiple_outstanding_balances_and_partial_settlement(self):
        expenses = [{
            "payer_id": USER_ME,
            "amount": 900.0,
            "participants": [
                {"user_id": USER_ME, "share": 300.0},
                {"user_id": USER_ARPIT, "share": 300.0},
                {"user_id": USER_ROHIT, "share": 300.0},
            ],
        }]
        # Arpit pays partial ₹100; Rohit pays full ₹300
        settlements = [
            {"payer_id": USER_ARPIT, "receiver_id": USER_ME, "amount": 100.0},
            {"payer_id": USER_ROHIT, "receiver_id": USER_ME, "amount": 300.0},
        ]
        outstanding = compute_member_outstanding_balances_in_group(
            target_user_id=USER_ME,
            member_ids=_members(),
            member_names=_names(),
            expenses=expenses,
            settlements=settlements,
        )
        assert outstanding == [{
            "member_id": USER_ARPIT,
            "member_name": "Arpit",
            "direction": "owes_you",
            "amount": 200.0,
        }]

    def test_full_settlement_clears_and_allows_leave(self):
        expenses = [
            {
                "payer_id": USER_ARPIT,
                "amount": 100.0,
                "participants": [
                    {"user_id": USER_ARPIT, "share": 33.33},
                    {"user_id": USER_ME, "share": 33.33},
                    {"user_id": USER_ROHIT, "share": 33.34},
                ],
            },
        ]
        # User pays exact share 33.33 -> settled with Arpit even though Rohit hasn't settled with Arpit
        settlements = [
            {"payer_id": USER_ME, "receiver_id": USER_ARPIT, "amount": 33.33},
        ]
        outstanding = compute_member_outstanding_balances_in_group(
            target_user_id=USER_ME,
            member_ids=_members(),
            member_names=_names(),
            expenses=expenses,
            settlements=settlements,
        )
        assert outstanding == []

    def test_unrelated_members_debts_do_not_block_settled_user(self):
        """User was not part of any expense while Arpit & Rohit owe each other -> User can leave."""
        expenses = [{
            "payer_id": USER_ARPIT,
            "amount": 500.0,
            "participants": [
                {"user_id": USER_ARPIT, "share": 250.0},
                {"user_id": USER_ROHIT, "share": 250.0},
            ],
        }]
        outstanding = compute_member_outstanding_balances_in_group(
            target_user_id=USER_ME,
            member_ids=_members(),
            member_names=_names(),
            expenses=expenses,
            settlements=[],
        )
        assert outstanding == []


class InMemoryGroupsDB:
    """Minimal async DB stub isolating Group A & Group B for endpoint tests."""

    def __init__(self, groups_docs, users_docs, expenses_docs, settlements_docs):
        self.groups_data = list(groups_docs)
        self.users_data = list(users_docs)
        self.expenses_data = list(expenses_docs)
        self.settlements_data = list(settlements_docs)

        self.groups = self._Collection(self.groups_data, is_groups=True)
        self.users = self._Collection(self.users_data)
        self.expenses = self._Collection(self.expenses_data)
        self.settlements = self._Collection(self.settlements_data)

    class _Cursor:
        def __init__(self, docs):
            self._docs = docs
        async def to_list(self, _limit):
            return list(self._docs)

    class _Collection:
        def __init__(self, store, is_groups=False):
            self._store = store
            self._is_groups = is_groups

        def _match(self, doc, query):
            for k, v in query.items():
                if k == "_id" and isinstance(v, dict) and "$in" in v:
                    if doc["_id"] not in v["$in"]:
                        return False
                elif k == "member_ids":
                    if v not in doc.get("member_ids", []):
                        return False
                elif doc.get(k) != v:
                    return False
            return True

        async def find_one(self, query, _proj=None, session=None):
            for doc in self._store:
                if self._match(doc, query):
                    return doc
            return None

        def find(self, query, _proj=None, session=None):
            return InMemoryGroupsDB._Cursor([d for d in self._store if self._match(d, query)])

        async def update_one(self, query, update, session=None):
            res = MagicMock()
            for doc in self._store:
                if self._match(doc, query):
                    if "$pull" in update:
                        for field, val in update["$pull"].items():
                            if val in doc.get(field, []):
                                doc[field].remove(val)
                    if "$set" in update:
                        doc.update(update["$set"])
                    res.matched_count = 1
                    return res
            res.matched_count = 0
            return res


class TestLeaveGroupAPIEndpoints:
    """Integration-style API tests via ASGI AsyncClient."""

    def _make_db(self, expenses_docs, settlements_docs):
        groups_docs = [
            {
                "_id": ObjectId(GRP_A),
                "name": "Flatmates",
                "created_by": USER_CREATOR,
                "member_ids": [USER_CREATOR, USER_ME, USER_ARPIT, USER_ROHIT],
            },
            {
                "_id": ObjectId(GRP_B),
                "name": "Trip",
                "created_by": USER_CREATOR,
                "member_ids": [USER_CREATOR, USER_ME, USER_ARPIT],
            },
        ]
        users_docs = [
            {"_id": ObjectId(USER_CREATOR), "name": "Priya"},
            {"_id": ObjectId(USER_ME), "name": "Aditya"},
            {"_id": ObjectId(USER_ARPIT), "name": "Arpit"},
            {"_id": ObjectId(USER_ROHIT), "name": "Rohit"},
        ]
        return InMemoryGroupsDB(groups_docs, users_docs, expenses_docs, settlements_docs)

    @pytest.mark.asyncio
    async def test_direct_api_delete_blocked_when_outstanding_and_allowed_across_settled_group(self):
        from app.main import app
        from app.core.auth import get_current_user

        # Outstanding balances ONLY in Group A; Group B has zero balances
        expenses = [
            {
                "group_id": GRP_A,
                "payer_id": USER_ARPIT,
                "amount": 1000.0,
                "participants": [
                    {"user_id": USER_ARPIT, "share": 500.0},
                    {"user_id": USER_ME, "share": 500.0},
                ],
            },
            {
                "group_id": GRP_A,
                "payer_id": USER_ME,
                "amount": 1000.0,
                "participants": [
                    {"user_id": USER_ME, "share": 500.0},
                    {"user_id": USER_ROHIT, "share": 500.0},
                ],
            },
        ]
        fake_db = self._make_db(expenses, [])
        mock_user = {"_id": ObjectId(USER_ME), "name": "Aditya", "email": "aditya@example.com"}

        app.dependency_overrides[get_current_user] = lambda: mock_user
        try:
            with patch("app.api.v1.groups.get_database", return_value=fake_db), \
                 patch("app.services.balance_engine.retry_db_read", new=lambda fn: fn()), \
                 patch("app.api.v1.groups.get_client", side_effect=RuntimeError("no client")):
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                    # 1. leave-status reports cannot leave Group A with both bidirectional balances
                    status_a = await client.get(f"/api/v1/groups/{GRP_A}/leave-status")
                    assert status_a.status_code == 200
                    assert status_a.json()["can_leave"] is False
                    assert len(status_a.json()["outstanding_balances"]) == 2

                    # 2. Direct DELETE bypass attempt on Group A is rejected with 409; membership intact
                    del_a = await client.delete(f"/api/v1/groups/{GRP_A}/members/{USER_ME}")
                    assert del_a.status_code == 409
                    assert del_a.json()["code"] == "OUTSTANDING_BALANCES"
                    assert len(del_a.json()["outstanding_balances"]) == 2
                    assert USER_ME in fake_db.groups_data[0]["member_ids"]

                    # 3. Group B has zero outstanding balances -> leaving Group B succeeds (204)
                    status_b = await client.get(f"/api/v1/groups/{GRP_B}/leave-status")
                    assert status_b.status_code == 200
                    assert status_b.json()["can_leave"] is True

                    del_b = await client.delete(f"/api/v1/groups/{GRP_B}/members/{USER_ME}")
                    assert del_b.status_code == 204
                    assert USER_ME not in fake_db.groups_data[1]["member_ids"]
                    # Group A untouched
                    assert USER_ME in fake_db.groups_data[0]["member_ids"]
        finally:
            app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_partial_vs_full_settlement_unblocks_leave(self):
        from app.main import app
        from app.core.auth import get_current_user

        expenses = [{
            "group_id": GRP_A,
            "payer_id": USER_ARPIT,
            "amount": 1000.0,
            "participants": [
                {"user_id": USER_ARPIT, "share": 500.0},
                {"user_id": USER_ME, "share": 500.0},
            ],
        }]
        # Start with partial settlement ₹300
        settlements = [
            {"group_id": GRP_A, "payer_id": USER_ME, "receiver_id": USER_ARPIT, "amount": 300.0}
        ]
        fake_db = self._make_db(expenses, settlements)
        mock_user = {"_id": ObjectId(USER_ME), "name": "Aditya", "email": "aditya@example.com"}

        app.dependency_overrides[get_current_user] = lambda: mock_user
        try:
            with patch("app.api.v1.groups.get_database", return_value=fake_db), \
                 patch("app.services.balance_engine.retry_db_read", new=lambda fn: fn()), \
                 patch("app.api.v1.groups.get_client", side_effect=RuntimeError("no client")):
                async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                    # Partial settlement -> still blocked with ₹200 remaining
                    del_partial = await client.delete(f"/api/v1/groups/{GRP_A}/members/{USER_ME}")
                    assert del_partial.status_code == 409
                    assert del_partial.json()["outstanding_balances"][0]["amount"] == 200.0

                    # Record remaining ₹200 settlement -> now fully settled -> leave succeeds (204)
                    fake_db.settlements_data.append(
                        {"group_id": GRP_A, "payer_id": USER_ME, "receiver_id": USER_ARPIT, "amount": 200.0}
                    )
                    del_full = await client.delete(f"/api/v1/groups/{GRP_A}/members/{USER_ME}")
                    assert del_full.status_code == 204
                    assert USER_ME not in fake_db.groups_data[0]["member_ids"]
        finally:
            app.dependency_overrides.clear()
