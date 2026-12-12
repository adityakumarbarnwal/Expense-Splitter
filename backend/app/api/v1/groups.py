"""
Groups API routes — MongoDB backend.

All routes require authentication.
Authorization: user must be a member of the group to access it.

Routes:
  GET    /api/v1/groups                    — List user's groups
  POST   /api/v1/groups                    — Create group
  GET    /api/v1/groups/:id                — Get group detail
  PATCH  /api/v1/groups/:id               — Rename group
  GET    /api/v1/groups/:id/leave-status   — Check if current user can leave group
  POST   /api/v1/groups/:id/members        — Add member by email
  DELETE /api/v1/groups/:id/members/:uid   — Remove member / leave group
  GET    /api/v1/groups/:id/members        — List members
"""

import logging
from collections import defaultdict
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, status, BackgroundTasks
from fastapi.responses import JSONResponse
from bson import ObjectId
from pymongo.errors import ConfigurationError, OperationFailure, PyMongoError

from app.core.auth import get_current_user
from app.db.database import get_client, get_database
from app.models.documents import GroupDocument
from app.schemas.all_schemas import (
    AddMemberRequest,
    CreateGroupRequest,
    GroupListItem,
    GroupResponse,
    LeaveGroupStatusResponse,
    MemberInfo,
    OutstandingMemberBalance,
    UpdateGroupRequest,
)
from app.services.balance_engine import (
    get_group_lock,
    get_member_outstanding_balances_in_group,
)
from app.services.notification_service import create_notification, notify_group_members
from app.services.email_service import send_group_invitation_email

router = APIRouter(prefix="/groups", tags=["groups"])
logger = logging.getLogger(__name__)


# ──────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────

def _require_valid_object_id(id_str: str, name: str = "ID") -> ObjectId:
    if not ObjectId.is_valid(id_str):
        raise HTTPException(status_code=400, detail=f"Invalid {name}: {id_str!r}")
    return ObjectId(id_str)


async def _get_group_or_404(db, group_id_str: str) -> dict:
    oid = _require_valid_object_id(group_id_str, "group ID")
    group = await db.groups.find_one({"_id": oid})
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")
    return group


async def _require_member(group: dict, user_id: str) -> None:
    """Raise 403 if user is not a member of the group."""
    if user_id not in group.get("member_ids", []):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this group.",
        )


async def _get_members_info(db, member_ids: list[str]) -> list[MemberInfo]:
    """Fetch user details for a list of member IDs in a single batch query."""
    valid_oids = [ObjectId(uid) for uid in member_ids if ObjectId.is_valid(uid)]
    if not valid_oids:
        return []
    user_map: dict[str, dict] = {}
    async for user in db.users.find({"_id": {"$in": valid_oids}}, {"name": 1, "email": 1}):
        user_map[str(user["_id"])] = user
    members = []
    for uid in member_ids:
        user = user_map.get(uid)
        if user:
            members.append(MemberInfo(
                id=uid,
                name=user["name"],
                email=user["email"],
            ))
    return members


async def _build_group_response(db, group: dict) -> GroupResponse:
    members_info = await _get_members_info(db, group.get("member_ids", []))
    return GroupResponse(
        id=str(group["_id"]),
        name=group["name"],
        description=group.get("description"),
        created_by=group["created_by"],
        members=members_info,
        member_count=len(members_info),
        created_at=group["created_at"],
        updated_at=group["updated_at"],
    )


# ──────────────────────────────────────────────
# Routes
# ──────────────────────────────────────────────

@router.get("", response_model=list[GroupListItem])
async def list_groups(current_user=Depends(get_current_user)):
    """List all groups the authenticated user belongs to, with net position."""
    from app.services.balance_engine import compute_group_balances_from_docs
    db = get_database()
    user_id = str(current_user["_id"])

    groups = await db.groups.find(
        {"member_ids": user_id},
        sort=[("created_at", -1)],
    ).to_list(100)

    if not groups:
        return []

    # Batch-fetch all unique member names, expenses, and settlements across groups
    group_ids = [str(g["_id"]) for g in groups]
    all_member_oids = [
        ObjectId(uid)
        for uid in {uid for g in groups for uid in g.get("member_ids", [])}
        if ObjectId.is_valid(uid)
    ]
    all_member_names: dict[str, str] = {}
    if all_member_oids:
        async for u in db.users.find({"_id": {"$in": all_member_oids}}, {"name": 1}):
            all_member_names[str(u["_id"])] = u.get("name", "Unknown")

    expenses_by_group: dict[str, list[dict]] = defaultdict(list)
    async for exp in db.expenses.find({"group_id": {"$in": group_ids}}):
        expenses_by_group[exp["group_id"]].append(exp)

    settlements_by_group: dict[str, list[dict]] = defaultdict(list)
    async for st in db.settlements.find({"group_id": {"$in": group_ids}}):
        settlements_by_group[st["group_id"]].append(st)

    result = []
    for g in groups:
        group_id_str = str(g["_id"])
        member_ids: list[str] = g.get("member_ids", [])
        member_names = {uid: all_member_names.get(uid, "Unknown") for uid in member_ids}

        # Calculate net position for current user
        user_net_balance = None
        try:
            balances = compute_group_balances_from_docs(
                member_ids=member_ids,
                member_names=member_names,
                expenses=expenses_by_group.get(group_id_str, []),
                settlements=settlements_by_group.get(group_id_str, []),
            )
            if user_id in balances:
                user_net_balance = balances[user_id]["net_balance"]
        except Exception as e:
            logger.warning("Balance calc failed for group %s: %s", group_id_str, e)

        result.append(GroupListItem(
            id=group_id_str,
            name=g["name"],
            description=g.get("description"),
            member_count=len(g.get("member_ids", [])),
            created_at=g["created_at"],
            user_net_balance=user_net_balance,
        ))
    return result


@router.post("", response_model=GroupResponse, status_code=status.HTTP_201_CREATED)
async def create_group(
    data: CreateGroupRequest,
    current_user=Depends(get_current_user),
):
    """Create a new group. The creator is automatically added as the first member."""
    db = get_database()
    user_id = str(current_user["_id"])

    group_doc = GroupDocument(
        name=data.name,
        description=data.description,
        created_by=user_id,
        member_ids=[user_id],
    )
    result = await db.groups.insert_one(group_doc.to_dict())
    group = await db.groups.find_one({"_id": result.inserted_id})
    group_id = str(result.inserted_id)

    # Create notification for creator
    await create_notification(
        db=db,
        recipient_id=user_id,
        type="group_created",
        message=f"You created the group \"{data.name}\".",
        related_entity_id=group_id,
        related_entity_type="group",
    )

    logger.info("Group created: %s by user %s", data.name, user_id)
    return await _build_group_response(db, group)


@router.get("/{group_id}", response_model=GroupResponse)
async def get_group(
    group_id: str,
    current_user=Depends(get_current_user),
):
    """Get group details. User must be a member."""
    db = get_database()
    user_id = str(current_user["_id"])
    group = await _get_group_or_404(db, group_id)
    await _require_member(group, user_id)
    return await _build_group_response(db, group)


@router.patch("/{group_id}", response_model=GroupResponse)
async def update_group(
    group_id: str,
    data: UpdateGroupRequest,
    current_user=Depends(get_current_user),
):
    """
    Rename a group.

    Authorization rule: any current group member can rename the group.
    This is documented in ADR-005.
    """
    db = get_database()
    user_id = str(current_user["_id"])
    group = await _get_group_or_404(db, group_id)
    await _require_member(group, user_id)

    old_name = group["name"]
    await db.groups.update_one(
        {"_id": group["_id"]},
        {"$set": {"name": data.name, "updated_at": datetime.now(timezone.utc)}},
    )

    updated_group = await db.groups.find_one({"_id": group["_id"]})

    # Notify all members
    await notify_group_members(
        db=db,
        group=updated_group,
        type="group_renamed",
        message=f"\"{old_name}\" was renamed to \"{data.name}\".",
        related_entity_id=group_id,
        related_entity_type="group",
    )

    logger.info("Group %s renamed from '%s' to '%s'", group_id, old_name, data.name)
    return await _build_group_response(db, updated_group)


@router.get("/{group_id}/members", response_model=list[MemberInfo])
async def list_members(
    group_id: str,
    current_user=Depends(get_current_user),
):
    """List all members of a group."""
    db = get_database()
    user_id = str(current_user["_id"])
    group = await _get_group_or_404(db, group_id)
    await _require_member(group, user_id)
    return await _get_members_info(db, group.get("member_ids", []))


@router.post("/{group_id}/members", response_model=GroupResponse, status_code=status.HTTP_201_CREATED)
async def add_member(
    group_id: str,
    data: AddMemberRequest,
    background_tasks: BackgroundTasks,
    current_user=Depends(get_current_user),
):
    """
    Add a member to a group by their registered email address.

    Rules:
    - Requester must be a group member
    - Target user must have a registered account with that email
    - Duplicate membership is prevented
    - Email notification is sent in background (failure does not affect membership)
    """
    db = get_database()
    user_id = str(current_user["_id"])
    group = await _get_group_or_404(db, group_id)
    await _require_member(group, user_id)

    # Find registered user by email
    target_user = await db.users.find_one({"email": data.email.lower()})
    if not target_user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No registered account found for email '{data.email}'. "
                   f"The person must create an account first.",
        )

    target_id = str(target_user["_id"])

    # Check for duplicate membership
    if target_id in group.get("member_ids", []):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"{target_user['name']} is already a member of this group.",
        )

    # Add member
    await db.groups.update_one(
        {"_id": group["_id"]},
        {
            "$addToSet": {"member_ids": target_id},
            "$set": {"updated_at": datetime.now(timezone.utc)},
        },
    )

    updated_group = await db.groups.find_one({"_id": group["_id"]})

    # In-app notifications
    # Notify the new member
    await create_notification(
        db=db,
        recipient_id=target_id,
        type="added_to_group",
        message=f"{current_user['name']} added you to the group \"{group['name']}\".",
        related_entity_id=group_id,
        related_entity_type="group",
    )
    # Notify existing members
    await notify_group_members(
        db=db,
        group=updated_group,
        type="member_added",
        message=f"{target_user['name']} was added to \"{group['name']}\".",
        exclude_user_id=target_id,
        related_entity_id=group_id,
        related_entity_type="group",
    )

    # Send email in background (failure does not affect response)
    background_tasks.add_task(
        send_group_invitation_email,
        to_email=target_user["email"],
        to_name=target_user["name"],
        group_name=group["name"],
        inviter_name=current_user["name"],
    )

    logger.info("User %s added to group %s by %s", target_id, group_id, user_id)
    return await _build_group_response(db, updated_group)


@router.get("/{group_id}/leave-status", response_model=LeaveGroupStatusResponse)
async def get_leave_status(
    group_id: str,
    current_user=Depends(get_current_user),
):
    """
    Live check of whether the current user can leave `group_id`.

    Always reads fresh expenses and settlements from MongoDB — never cached.
    """
    db = get_database()
    user_id = str(current_user["_id"])
    group = await _get_group_or_404(db, group_id)
    await _require_member(group, user_id)

    is_creator = group.get("created_by") == user_id
    try:
        outstanding = await get_member_outstanding_balances_in_group(
            db=db,
            group_id=group_id,
            target_user_id=user_id,
            member_ids=group.get("member_ids", []),
        )
    except PyMongoError as exc:
        logger.error("DB error checking leave status for group %s: %s", group_id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database temporarily unavailable. Please try again.",
        )

    return LeaveGroupStatusResponse(
        can_leave=(not is_creator) and (len(outstanding) == 0),
        is_creator=is_creator,
        group_id=group_id,
        group_name=group.get("name", ""),
        outstanding_balances=[OutstandingMemberBalance(**item) for item in outstanding],
    )


async def _execute_remove_member(
    db,
    group_oid: ObjectId,
    group_id: str,
    member_user_id: str,
    actor_user_id: str,
    session=None,
):
    """Validate balances against fresh DB records and atomically pull `member_user_id`."""
    find_kwargs = {"session": session} if session is not None else {}
    group = await db.groups.find_one({"_id": group_oid}, **find_kwargs)
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    await _require_member(group, actor_user_id)

    if member_user_id == group["created_by"]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot remove the group creator.",
        )

    member_ids = group.get("member_ids", [])
    if member_user_id not in member_ids:
        raise HTTPException(status_code=404, detail="User is not a member of this group.")

    outstanding = await get_member_outstanding_balances_in_group(
        db=db,
        group_id=group_id,
        target_user_id=member_user_id,
        member_ids=member_ids,
        session=session,
    )
    if outstanding:
        detail_msg = (
            "You cannot leave this group because you still have outstanding balances. "
            "Please settle all pending amounts with the group members before leaving."
            if member_user_id == actor_user_id
            else "This member cannot be removed because they still have outstanding balances in this group. "
                 "Please settle all pending amounts first."
        )
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "detail": detail_msg,
                "code": "OUTSTANDING_BALANCES",
                "group_id": group_id,
                "group_name": group.get("name", ""),
                "member_user_id": member_user_id,
                "outstanding_balances": outstanding,
            },
        )

    update_kwargs = {"session": session} if session is not None else {}
    res = await db.groups.update_one(
        {"_id": group["_id"], "member_ids": member_user_id},
        {
            "$pull": {"member_ids": member_user_id},
            "$set": {"updated_at": datetime.now(timezone.utc)},
        },
        **update_kwargs,
    )
    if res.matched_count == 0:
        raise HTTPException(status_code=404, detail="User is not a member of this group.")
    return None


@router.delete("/{group_id}/members/{member_user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_member(
    group_id: str,
    member_user_id: str,
    current_user=Depends(get_current_user),
):
    """
    Remove a member from a group (or leave the group when member_user_id == current user).

    Rules:
    - Requester must be a group member
    - Cannot remove the group creator (for MVP)
    - Target user MUST have zero outstanding balances in BOTH directions within this group
    - Serialized per group and wrapped in a MongoDB transaction when supported
    """
    db = get_database()
    user_id = str(current_user["_id"])
    group_oid = _require_valid_object_id(group_id, "group ID")

    lock = get_group_lock(group_id)
    async with lock:
        # Attempt MongoDB ACID transaction when a replica-set client is available
        client = None
        try:
            client = get_client()
        except RuntimeError:
            client = None

        if client is not None and hasattr(client, "start_session"):
            try:
                async with await client.start_session() as session:
                    try:
                        async with session.start_transaction():
                            result = await _execute_remove_member(
                                db=db,
                                group_oid=group_oid,
                                group_id=group_id,
                                member_user_id=member_user_id,
                                actor_user_id=user_id,
                                session=session,
                            )
                            return result
                    except (OperationFailure, ConfigurationError, NotImplementedError, TypeError) as tx_err:
                        # Standalone MongoDB or test double without transaction support -> fall back cleanly
                        logger.debug("Transactions unsupported for remove_member fallback: %s", tx_err)
            except HTTPException:
                raise
            except PyMongoError as exc:
                logger.error("DB error in remove_member transaction for group %s: %s", group_id, exc)
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Database temporarily unavailable. Please try again.",
                )

        try:
            return await _execute_remove_member(
                db=db,
                group_oid=group_oid,
                group_id=group_id,
                member_user_id=member_user_id,
                actor_user_id=user_id,
                session=None,
            )
        except HTTPException:
            raise
        except PyMongoError as exc:
            logger.error("DB error in remove_member for group %s: %s", group_id, exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Database temporarily unavailable. Please try again.",
            )
