"""
Balance engine for MongoDB-backed data.

Calculates net balances for all members of a group based on:
- Expenses (paid vs. owed shares)
- Settlements (payments between members)

Returns per-member net balance using float arithmetic
(rounded to 2 decimal places for display).

Formula:
  net = total_paid - total_owed + settlements_paid - settlements_received

Positive net = you are owed money.
Negative net = you owe money.
"""

import asyncio
import logging
from collections import defaultdict
from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorDatabase

from app.db.database import retry_db_read

logger = logging.getLogger(__name__)
EPSILON = 0.005  # Amounts smaller than this are treated as zero

_group_locks: dict[str, asyncio.Lock] = {}


def get_group_lock(group_id: str) -> asyncio.Lock:
    """Return a per-group asyncio.Lock to serialize membership leave vs settlement operations."""
    lock = _group_locks.get(group_id)
    if lock is None:
        lock = asyncio.Lock()
        _group_locks[group_id] = lock
    return lock


def compute_group_balances_from_docs(
    member_ids: list[str],
    member_names: dict[str, str],  # {user_id: name}
    expenses: list[dict],
    settlements: list[dict],
) -> dict[str, dict]:
    """
    Pure balance calculation for a single group from already-fetched docs.

    Formula:
      net = total_paid - total_owed + settlements_paid - settlements_received
    """
    balances: dict[str, dict] = {}
    for uid in member_ids:
        balances[uid] = {
            "user_id": uid,
            "member_name": member_names.get(uid, "Unknown"),
            "total_paid": 0.0,
            "total_owed": 0.0,
            "settlements_paid": 0.0,
            "settlements_received": 0.0,
            "net_balance": 0.0,
        }

    # Process expenses
    for expense in expenses:
        payer_id = expense["payer_id"]
        amount = float(expense["amount"])

        if payer_id in balances:
            balances[payer_id]["total_paid"] += amount

        for participant in expense.get("participants", []):
            uid = participant["user_id"]
            share = float(participant["share"])
            if uid in balances:
                balances[uid]["total_owed"] += share

    # Process settlements
    for settlement in settlements:
        payer_id = settlement["payer_id"]
        receiver_id = settlement["receiver_id"]
        amount = float(settlement["amount"])

        if payer_id in balances:
            balances[payer_id]["settlements_paid"] += amount
        if receiver_id in balances:
            balances[receiver_id]["settlements_received"] += amount

    # Compute net balances
    for uid, data in balances.items():
        net = (
            data["total_paid"]
            - data["total_owed"]
            + data["settlements_paid"]
            - data["settlements_received"]
        )
        data["net_balance"] = round(net, 2)
        data["total_paid"] = round(data["total_paid"], 2)
        data["total_owed"] = round(data["total_owed"], 2)
        data["settlements_paid"] = round(data["settlements_paid"], 2)
        data["settlements_received"] = round(data["settlements_received"], 2)

    return balances


async def calculate_group_balances(
    db: AsyncIOMotorDatabase,
    group_id: str,
    member_ids: list[str],
    member_names: dict[str, str],  # {user_id: name}
) -> dict[str, dict]:
    """
    Calculate net balances for all group members.

    Returns dict keyed by user_id:
    {
        user_id: {
            "user_id": str,
            "member_name": str,
            "total_paid": float,
            "total_owed": float,
            "settlements_paid": float,
            "settlements_received": float,
            "net_balance": float,
        }
    }
    """
    expenses = await db.expenses.find({"group_id": group_id}).to_list(10000)
    settlements = await db.settlements.find({"group_id": group_id}).to_list(10000)
    return compute_group_balances_from_docs(member_ids, member_names, expenses, settlements)


def generate_settlement_suggestions(
    balances: dict[str, dict],
) -> list[dict]:
    """
    Generate minimal settlement suggestions using greedy creditor-debtor matching.

    Returns list of:
    {
        "from_user_id": str,
        "from_member_name": str,
        "to_user_id": str,
        "to_member_name": str,
        "amount": float,
    }
    """
    creditors = []  # (amount, user_id, name) — positive net (owed money)
    debtors = []    # (amount, user_id, name) — negative net (owe money)

    for uid, data in balances.items():
        net = data["net_balance"]
        if net > EPSILON:
            creditors.append([net, uid, data["member_name"]])
        elif net < -EPSILON:
            debtors.append([-net, uid, data["member_name"]])

    # Sort descending by amount for efficient matching
    creditors.sort(key=lambda x: -x[0])
    debtors.sort(key=lambda x: -x[0])

    suggestions = []
    i, j = 0, 0

    while i < len(creditors) and j < len(debtors):
        cred_amt, cred_id, cred_name = creditors[i]
        debt_amt, debt_id, debt_name = debtors[j]

        payment = round(min(cred_amt, debt_amt), 2)
        if payment > EPSILON:
            suggestions.append({
                "from_user_id": debt_id,
                "from_member_name": debt_name,
                "to_user_id": cred_id,
                "to_member_name": cred_name,
                "amount": payment,
            })

        creditors[i][0] = round(cred_amt - payment, 2)
        debtors[j][0] = round(debt_amt - payment, 2)

        if creditors[i][0] <= EPSILON:
            i += 1
        if debtors[j][0] <= EPSILON:
            j += 1

    return suggestions


def compute_friend_balances_from_data(
    current_user_id: str,
    groups: list[dict],
    users_by_id: dict[str, dict],
    expenses_by_group: dict[str, list[dict]],
    settlements_by_group: dict[str, list[dict]],
) -> dict:
    """
    Aggregate per-friend net balances across all shared groups.

    For each shared group:
      1. Compute group member net balances via compute_group_balances_from_docs().
      2. Derive per-friend net balances in that group via generate_settlement_suggestions().
         - Friend -> Current User suggestion adds +amount (friend owes you).
         - Current User -> Friend suggestion subtracts -amount (you owe friend).
      3. Aggregate each friend's group-wise net balances into their consolidated balance.

    Reuses the exact group balance and settlement suggestion engine so group
    balances and friend balances are always mathematically consistent.
    """
    shared_groups_by_friend: dict[str, set[str]] = defaultdict(set)
    breakdown_by_friend: dict[str, list[dict]] = defaultdict(list)
    net_by_friend: dict[str, float] = defaultdict(float)

    for group in groups:
        gid = str(group["_id"])
        gname = group.get("name", "Unknown Group")
        member_ids = group.get("member_ids", [])

        for uid in member_ids:
            if uid != current_user_id:
                shared_groups_by_friend[uid].add(gid)

        member_names = {
            uid: users_by_id.get(uid, {}).get("name", "Unknown")
            for uid in member_ids
        }

        group_balances = compute_group_balances_from_docs(
            member_ids=member_ids,
            member_names=member_names,
            expenses=expenses_by_group.get(gid, []),
            settlements=settlements_by_group.get(gid, []),
        )
        suggestions = generate_settlement_suggestions(group_balances)

        per_friend_group_net: dict[str, float] = defaultdict(float)
        for s in suggestions:
            amt = float(s["amount"])
            if s["to_user_id"] == current_user_id and s["from_user_id"] != current_user_id:
                per_friend_group_net[s["from_user_id"]] += amt
            elif s["from_user_id"] == current_user_id and s["to_user_id"] != current_user_id:
                per_friend_group_net[s["to_user_id"]] -= amt

        for fid, raw_net in per_friend_group_net.items():
            grp_net = round(raw_net, 2)
            if abs(grp_net) >= EPSILON:
                shared_groups_by_friend[fid].add(gid)
                breakdown_by_friend[fid].append({
                    "group_id": gid,
                    "group_name": gname,
                    "net_balance": grp_net,
                })
                net_by_friend[fid] += grp_net

    friends_list: list[dict] = []
    for fid, shared_gids in shared_groups_by_friend.items():
        user_info = users_by_id.get(fid, {})
        overall_net = round(net_by_friend.get(fid, 0.0), 2)
        if abs(overall_net) < EPSILON:
            overall_net = 0.0
            status = "settled"
        elif overall_net > 0:
            status = "owes_you"
        else:
            status = "you_owe"

        # Sort group breakdown by magnitude descending, then group name
        breakdown = sorted(
            breakdown_by_friend.get(fid, []),
            key=lambda b: (-abs(b["net_balance"]), b["group_name"].lower()),
        )

        friends_list.append({
            "friend_id": fid,
            "friend_name": user_info.get("name", "Unknown User"),
            "friend_email": user_info.get("email"),
            "avatar_url": user_info.get("avatar_url"),
            "net_balance": overall_net,
            "status": status,
            "shared_group_count": len(shared_gids),
            "group_breakdown": breakdown,
        })

    # Non-settled friends first (largest absolute balance first), then settled alphabetically
    friends_list.sort(
        key=lambda f: (
            1 if f["status"] == "settled" else 0,
            -abs(f["net_balance"]),
            f["friend_name"].lower(),
        )
    )

    total_you_are_owed = round(
        sum(f["net_balance"] for f in friends_list if f["net_balance"] > EPSILON),
        2,
    )
    total_you_owe = round(
        sum(abs(f["net_balance"]) for f in friends_list if f["net_balance"] < -EPSILON),
        2,
    )
    overall_net_balance = round(total_you_are_owed - total_you_owe, 2)

    return {
        "friends": friends_list,
        "total_you_are_owed": total_you_are_owed,
        "total_you_owe": total_you_owe,
        "net_balance": overall_net_balance,
    }


async def calculate_friend_balances(
    db: AsyncIOMotorDatabase,
    current_user_id: str,
) -> dict:
    """
    Fetch all groups shared by `current_user_id` using batch queries
    and compute consolidated friend-wise balances across all groups.
    """
    groups = await retry_db_read(
        lambda: db.groups.find(
            {"member_ids": current_user_id},
            sort=[("created_at", -1)],
        ).to_list(200)
    )

    if not groups:
        return {
            "friends": [],
            "total_you_are_owed": 0.0,
            "total_you_owe": 0.0,
            "net_balance": 0.0,
        }

    group_ids = [str(g["_id"]) for g in groups]
    all_member_oids = [
        ObjectId(uid)
        for uid in {uid for g in groups for uid in g.get("member_ids", [])}
        if ObjectId.is_valid(uid)
    ]

    users_by_id: dict[str, dict] = {}
    if all_member_oids:
        users_docs = await retry_db_read(
            lambda: db.users.find(
                {"_id": {"$in": all_member_oids}},
                {"name": 1, "email": 1, "avatar_url": 1},
            ).to_list(1000)
        )
        for u in users_docs:
            users_by_id[str(u["_id"])] = {
                "name": u.get("name", "Unknown"),
                "email": u.get("email"),
                "avatar_url": u.get("avatar_url"),
            }

    expenses_docs = await retry_db_read(
        lambda: db.expenses.find({"group_id": {"$in": group_ids}}).to_list(20000)
    )
    settlements_docs = await retry_db_read(
        lambda: db.settlements.find({"group_id": {"$in": group_ids}}).to_list(20000)
    )

    expenses_by_group: dict[str, list[dict]] = defaultdict(list)
    for exp in expenses_docs:
        expenses_by_group[exp["group_id"]].append(exp)

    settlements_by_group: dict[str, list[dict]] = defaultdict(list)
    for st in settlements_docs:
        settlements_by_group[st["group_id"]].append(st)

    return compute_friend_balances_from_data(
        current_user_id=current_user_id,
        groups=groups,
        users_by_id=users_by_id,
        expenses_by_group=expenses_by_group,
        settlements_by_group=settlements_by_group,
    )


def compute_member_outstanding_balances_in_group(
    target_user_id: str,
    member_ids: list[str],
    member_names: dict[str, str],
    expenses: list[dict],
    settlements: list[dict],
) -> list[dict]:
    """
    Compute every individual outstanding balance involving `target_user_id`
    within a single group, checking BOTH directions (owes member / member owes user).

    Does NOT collapse opposing obligations with different members into a single
    group net balance (e.g., owing Arpit ₹500 while Rohit owes you ₹500 still
    reports both ₹500 obligations as outstanding).

    If the entire group is already settled (all member net balances == 0 within
    EPSILON via compute_group_balances_from_docs), returns [] cleanly.
    """
    group_balances = compute_group_balances_from_docs(
        member_ids=member_ids,
        member_names=member_names,
        expenses=expenses,
        settlements=settlements,
    )
    if all(abs(b["net_balance"]) < EPSILON for b in group_balances.values()):
        return []

    pairwise: dict[str, float] = defaultdict(float)

    for expense in expenses:
        payer_id = expense["payer_id"]
        for participant in expense.get("participants", []):
            pid = participant["user_id"]
            share = float(participant["share"])
            if pid == payer_id:
                continue
            if payer_id == target_user_id:
                pairwise[pid] += share
            elif pid == target_user_id:
                pairwise[payer_id] -= share

    for settlement in settlements:
        payer_id = settlement["payer_id"]
        receiver_id = settlement["receiver_id"]
        amount = float(settlement["amount"])
        if payer_id == receiver_id:
            continue
        if payer_id == target_user_id:
            pairwise[receiver_id] += amount
        elif receiver_id == target_user_id:
            pairwise[payer_id] -= amount

    outstanding: list[dict] = []
    for other_uid, raw_amt in pairwise.items():
        rounded = round(raw_amt, 2)
        if abs(rounded) < EPSILON:
            continue
        outstanding.append({
            "member_id": other_uid,
            "member_name": member_names.get(other_uid, "Unknown Member"),
            "direction": "owes_you" if rounded > 0 else "you_owe",
            "amount": round(abs(rounded), 2),
        })

    outstanding.sort(key=lambda x: (-x["amount"], x["member_name"].lower()))
    return outstanding


async def get_member_outstanding_balances_in_group(
    db: AsyncIOMotorDatabase,
    group_id: str,
    target_user_id: str,
    member_ids: list[str],
    session=None,
) -> list[dict]:
    """
    Fetch fresh expenses, settlements, and member names for `group_id` from
    MongoDB (never cached) and return outstanding balances involving `target_user_id`.
    """
    if session is not None:
        expenses = await db.expenses.find({"group_id": group_id}, session=session).to_list(10000)
        settlements = await db.settlements.find({"group_id": group_id}, session=session).to_list(10000)
    else:
        expenses = await retry_db_read(
            lambda: db.expenses.find({"group_id": group_id}).to_list(10000)
        )
        settlements = await retry_db_read(
            lambda: db.settlements.find({"group_id": group_id}).to_list(10000)
        )

    involved_ids: set[str] = set(member_ids)
    for exp in expenses:
        involved_ids.add(exp["payer_id"])
        for p in exp.get("participants", []):
            involved_ids.add(p["user_id"])
    for st in settlements:
        involved_ids.add(st["payer_id"])
        involved_ids.add(st["receiver_id"])

    valid_oids = [ObjectId(uid) for uid in involved_ids if ObjectId.is_valid(uid)]
    member_names: dict[str, str] = {}
    if valid_oids:
        if session is not None:
            user_docs = await db.users.find(
                {"_id": {"$in": valid_oids}}, {"name": 1}, session=session
            ).to_list(1000)
        else:
            user_docs = await retry_db_read(
                lambda: db.users.find({"_id": {"$in": valid_oids}}, {"name": 1}).to_list(1000)
            )
        for u in user_docs:
            member_names[str(u["_id"])] = u.get("name", "Unknown Member")

    return compute_member_outstanding_balances_in_group(
        target_user_id=target_user_id,
        member_ids=member_ids,
        member_names=member_names,
        expenses=expenses,
        settlements=settlements,
    )
