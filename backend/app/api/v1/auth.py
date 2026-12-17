"""
Authentication API routes.

POST /api/v1/auth/register        — Create new account
POST /api/v1/auth/login           — Login and set cookie
POST /api/v1/auth/logout          — Clear auth cookie
GET  /api/v1/auth/me              — Get current user
POST /api/v1/auth/forgot-password — Request password reset OTP
POST /api/v1/auth/resend-otp      — Resend password reset OTP (30s cooldown + 5/24h limit)
POST /api/v1/auth/verify-otp      — Verify OTP and receive reset token
POST /api/v1/auth/reset-password  — Reset password using reset token
"""

import asyncio
import logging
import math
import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.responses import JSONResponse
from jose import JWTError, jwt
from pymongo.errors import PyMongoError

from app.core.auth import (
    create_access_token,
    get_current_user,
    hash_password,
    verify_password,
)
from app.core.config import get_settings
from app.db.database import get_database, retry_db_read
from app.models.documents import UserDocument
from app.schemas.all_schemas import (
    AuthResponse,
    ForgotPasswordRequest,
    LoginRequest,
    MessageResponse,
    OTPIssuanceResponse,
    RegisterRequest,
    ResendOTPRequest,
    ResetPasswordRequest,
    UserResponse,
    VerifyOTPRequest,
    VerifyOTPResponse,
)
from app.services.email_service import send_password_reset_otp_email

router = APIRouter(prefix="/auth", tags=["auth"])
logger = logging.getLogger(__name__)
settings = get_settings()

COOKIE_NAME = "access_token"
COOKIE_MAX_AGE = settings.jwt_expires_minutes * 60

MAX_OTP_REQUESTS_24H = 5
OTP_WINDOW_HOURS = 24
OTP_RESEND_COOLDOWN_SECONDS = 30
OTP_EXPIRE_MINUTES = 10
OTP_PURPOSE_PASSWORD_RESET = "password_reset"

_otp_email_locks: dict[str, asyncio.Lock] = {}


def _get_otp_lock(email: str) -> asyncio.Lock:
    lock = _otp_email_locks.get(email)
    if lock is None:
        lock = asyncio.Lock()
        _otp_email_locks[email] = lock
    return lock


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def _format_wait_time(seconds: int) -> str:
    if seconds >= 3600:
        hours = seconds // 3600
        mins = (seconds % 3600) // 60
        return f"{hours}h {mins}m" if mins else f"{hours}h"
    if seconds >= 60:
        mins = math.ceil(seconds / 60)
        return f"{mins}m"
    return f"{max(1, seconds)}s"


def _user_to_response(user: dict) -> UserResponse:
    return UserResponse(
        id=str(user["_id"]),
        name=user["name"],
        email=user["email"],
        avatar_url=user.get("avatar_url"),
        created_at=user["created_at"],
    )


def _build_user_response_from_doc(user_doc: UserDocument, inserted_id) -> UserResponse:
    """
    Build a UserResponse directly from the document we inserted, without
    fetching it back from the database.

    This avoids an extra DB round-trip that can hit a stale connection
    (the confirmed cause of NetworkTimeout at auth.py:96).
    """
    doc_dict = user_doc.to_dict()
    doc_dict["_id"] = inserted_id
    return UserResponse(
        id=str(inserted_id),
        name=doc_dict["name"],
        email=doc_dict["email"],
        avatar_url=doc_dict.get("avatar_url"),
        created_at=doc_dict["created_at"],
    )


@router.post("/register", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def register(data: RegisterRequest, response: Response):
    """
    Register a new user account.

    - Validates name, email, password
    - Checks for duplicate email (409 on conflict)
    - Hashes password with bcrypt
    - Creates user in MongoDB
    - Builds response from inserted data — no second DB read
    - Sets httpOnly auth cookie
    - Redirects intent: frontend should navigate to /login after success
    """
    db = get_database()

    # Check for duplicate email — normalize to lowercase consistently
    email_normalized = data.email.lower().strip()
    try:
        existing = await retry_db_read(
            lambda: db.users.find_one({"email": email_normalized})
        )
    except PyMongoError as e:
        logger.error("DB error during duplicate-email check for %s: %s", email_normalized, e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database temporarily unavailable. Please try again in a moment.",
        )

    if existing:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )

    # Create user document
    user_doc = UserDocument(
        name=data.name.strip(),
        email=email_normalized,
        password_hash=hash_password(data.password),
    )

    try:
        result = await db.users.insert_one(user_doc.to_dict())
    except PyMongoError as e:
        logger.error("DB error during user insertion for %s: %s", email_normalized, e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not create account due to a database error. Please try again.",
        )

    user_id = str(result.inserted_id)
    logger.info("New user registered: %s (%s)", email_normalized, user_id)

    # Build response from the data we already have — no second DB read.
    # Previously line 96 did `db.users.find_one({"_id": result.inserted_id})`
    # which would hit a potentially stale connection immediately after insert,
    # causing the observed NetworkTimeout.
    user_response = _build_user_response_from_doc(user_doc, result.inserted_id)

    # Create JWT and set httpOnly cookie
    token = create_access_token(user_id=user_id, email=email_normalized)
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        max_age=settings.jwt_expires_minutes * 60,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )

    return AuthResponse(
        user=user_response,
        message="Account created successfully",
    )


@router.post("/login", response_model=AuthResponse)
async def login(data: LoginRequest, response: Response):
    """
    Login with email and password.

    - Finds user by email (with retry on stale Atlas connection)
    - Verifies password with bcrypt
    - Sets httpOnly auth cookie
    """
    db = get_database()

    email_normalized = data.email.lower().strip()
    try:
        user = await retry_db_read(
            lambda: db.users.find_one({"email": email_normalized})
        )
    except PyMongoError as e:
        logger.error("DB error during login for %s: %s", data.email, e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database temporarily unavailable. Please try again.",
        )

    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    if not verify_password(data.password, user["password_hash"]):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    user_id = str(user["_id"])
    token = create_access_token(user_id=user_id, email=user["email"])
    response.set_cookie(
        key=COOKIE_NAME,
        value=token,
        httponly=True,
        max_age=settings.jwt_expires_minutes * 60,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )

    logger.info("User logged in: %s", user["email"])
    return AuthResponse(user=_user_to_response(user), message="Login successful")


@router.post("/logout")
async def logout(response: Response):
    """Clear the auth cookie."""
    response.delete_cookie(
        key=COOKIE_NAME,
        path="/",
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
    )
    return {"message": "Logged out successfully"}


@router.get("/me", response_model=UserResponse)
async def get_me(current_user=Depends(get_current_user)):
    """Get the currently authenticated user's profile."""
    return _user_to_response(current_user)


async def _issue_password_reset_otp(email_raw: str, is_resend: bool = False):
    """
    Shared OTP issuance handler for forgot-password and resend-otp.

    Enforces:
    - Privacy-preserving generic response when email is not registered (no email/OTP sent)
    - Rolling 24-hour limit of at most 5 successful OTP requests per email
    - 30-second server-side resend cooldown on resend requests
    - Per-email lock + post-insert audit count check to prevent concurrent bypass
    - Failed email delivery deletes reserved audit slot & never replaces previous valid OTP
    - Reveals remaining_attempts ONLY when <= 3 remain (None when 4 or 5 remain)
    """
    db = get_database()
    email = email_raw.lower().strip()
    generic_message = "If an account exists for this email, a password-reset OTP has been sent."

    async with _get_otp_lock(email):
        # 1. Registered user lookup
        try:
            user = await retry_db_read(
                lambda: db.users.find_one({"email": email})
            )
        except PyMongoError as e:
            logger.error("DB error during OTP user lookup: %s", e)
            if is_resend:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Database temporarily unavailable. Please try again.",
                )
            return OTPIssuanceResponse(
                message=generic_message,
                resend_cooldown_seconds=OTP_RESEND_COOLDOWN_SECONDS,
                remaining_attempts=None,
            )

        if not user:
            logger.info("Password reset OTP requested for non-registered email (not revealing to caller)")
            return OTPIssuanceResponse(
                message=generic_message,
                resend_cooldown_seconds=OTP_RESEND_COOLDOWN_SECONDS,
                remaining_attempts=None,
            )

        # 2. Mail-enabled guard
        if not settings.mail_enabled:
            logger.warning(
                "MAIL_ENABLED=False — OTP not generated for %s. "
                "Set MAIL_ENABLED=True and configure SMTP to enable password reset emails.",
                email,
            )
            if is_resend:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Email delivery is currently unavailable. Please try again later.",
                )
            return OTPIssuanceResponse(
                message=generic_message,
                resend_cooldown_seconds=OTP_RESEND_COOLDOWN_SECONDS,
                remaining_attempts=None,
            )

        # 3. Rolling 24-hour rate limit & 30-second resend cooldown
        now = datetime.now(timezone.utc)
        window_start = now - timedelta(hours=OTP_WINDOW_HOURS)
        audit_query = {
            "email": email,
            "purpose": {"$in": [OTP_PURPOSE_PASSWORD_RESET, None]},
            "created_at": {"$gte": window_start},
        }
        try:
            recent_audits = await retry_db_read(
                lambda: db.password_reset_audit.find(
                    audit_query,
                    sort=[("created_at", 1)],
                ).to_list(20)
            )
        except PyMongoError as e:
            logger.error("DB error during OTP rate-limit check: %s", e)
            if is_resend:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Database temporarily unavailable. Please try again.",
                )
            return OTPIssuanceResponse(
                message=generic_message,
                resend_cooldown_seconds=OTP_RESEND_COOLDOWN_SECONDS,
                remaining_attempts=None,
            )

        if len(recent_audits) >= MAX_OTP_REQUESTS_24H:
            oldest_ts = _ensure_utc(recent_audits[0]["created_at"])
            next_available = oldest_ts + timedelta(hours=OTP_WINDOW_HOURS)
            retry_after = max(1, int((next_available - now).total_seconds()))
            wait_str = _format_wait_time(retry_after)
            return JSONResponse(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                content={
                    "detail": (
                        "You have reached the maximum OTP request limit. "
                        f"Please try again after your previous requests expire (available in {wait_str})."
                    ),
                    "code": "OTP_MAX_LIMIT_REACHED",
                    "remaining_attempts": 0,
                    "retry_after_seconds": retry_after,
                    "resend_cooldown_seconds": 0,
                },
            )

        if is_resend and recent_audits:
            latest_ts = _ensure_utc(recent_audits[-1]["created_at"])
            elapsed = (now - latest_ts).total_seconds()
            if elapsed < OTP_RESEND_COOLDOWN_SECONDS:
                cooldown_left = max(1, int(math.ceil(OTP_RESEND_COOLDOWN_SECONDS - elapsed)))
                actual_remaining = max(0, MAX_OTP_REQUESTS_24H - len(recent_audits))
                visible_remaining = actual_remaining if actual_remaining <= 3 else None
                return JSONResponse(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    content={
                        "detail": f"Please wait {cooldown_left}s before requesting another OTP.",
                        "code": "OTP_COOLDOWN_ACTIVE",
                        "remaining_attempts": visible_remaining,
                        "resend_cooldown_seconds": cooldown_left,
                    },
                )

        # 4. Reserve audit slot atomically before sending email (cleaned up on failure)
        audit_id = None
        try:
            audit_res = await db.password_reset_audit.insert_one({
                "email": email,
                "purpose": OTP_PURPOSE_PASSWORD_RESET,
                "created_at": now,
            })
            audit_id = audit_res.inserted_id
            # Multi-worker race guard: verify total in window did not exceed MAX
            total_after_insert = await db.password_reset_audit.count_documents(audit_query)
            if total_after_insert > MAX_OTP_REQUESTS_24H:
                await db.password_reset_audit.delete_one({"_id": audit_id})
                oldest_ts = _ensure_utc(recent_audits[0]["created_at"]) if recent_audits else now
                retry_after = max(1, int(((oldest_ts + timedelta(hours=OTP_WINDOW_HOURS)) - now).total_seconds()))
                wait_str = _format_wait_time(retry_after)
                return JSONResponse(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    content={
                        "detail": (
                            "You have reached the maximum OTP request limit. "
                            f"Please try again after your previous requests expire (available in {wait_str})."
                        ),
                        "code": "OTP_MAX_LIMIT_REACHED",
                        "remaining_attempts": 0,
                        "retry_after_seconds": retry_after,
                        "resend_cooldown_seconds": 0,
                    },
                )
        except PyMongoError as e:
            logger.error("DB error reserving OTP audit entry: %s", e)
            if is_resend:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Database temporarily unavailable. Please try again.",
                )
            return OTPIssuanceResponse(
                message=generic_message,
                resend_cooldown_seconds=OTP_RESEND_COOLDOWN_SECONDS,
                remaining_attempts=None,
            )

        # 5. Generate cryptographically secure 6-digit OTP & hash
        otp_val = secrets.randbelow(1_000_000)
        otp_str = f"{otp_val:06d}"
        otp_hash = bcrypt.hashpw(otp_str.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")

        # 6. Send OTP email FIRST — failed delivery will not invalidate existing active OTP
        #    and will release the reserved audit slot so failed attempts aren't charged.
        email_sent = await send_password_reset_otp_email(
            to_email=email,
            to_name=user.get("name", "User"),
            otp=otp_str,
        )

        if not email_sent:
            try:
                if audit_id is not None:
                    await db.password_reset_audit.delete_one({"_id": audit_id})
            except PyMongoError:
                pass
            logger.error("OTP email delivery failed for %s — audit slot released", email)
            if is_resend:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Failed to send OTP email. Your attempt was not consumed — please try again.",
                )
            return OTPIssuanceResponse(
                message=generic_message,
                resend_cooldown_seconds=OTP_RESEND_COOLDOWN_SECONDS,
                remaining_attempts=None,
            )

        # 7. Email succeeded — replace previous active OTPs with the new OTP
        try:
            await db.password_reset_otps.delete_many({
                "email": email,
                "used": False,
                "purpose": {"$in": [OTP_PURPOSE_PASSWORD_RESET, None]},
            })
            otp_doc = {
                "email": email,
                "purpose": OTP_PURPOSE_PASSWORD_RESET,
                "otp_hash": otp_hash,
                "expires_at": now + timedelta(minutes=OTP_EXPIRE_MINUTES),
                "used": False,
                "attempts": 0,
                "created_at": now,
            }
            await db.password_reset_otps.insert_one(otp_doc)
        except PyMongoError as e:
            logger.error("DB error persisting new OTP for %s: %s", email, e)
            if is_resend:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Database error storing OTP. Please try again.",
                )
            return OTPIssuanceResponse(
                message=generic_message,
                resend_cooldown_seconds=OTP_RESEND_COOLDOWN_SECONDS,
                remaining_attempts=None,
            )

        used_count = len(recent_audits) + 1
        actual_remaining = max(0, MAX_OTP_REQUESTS_24H - used_count)
        visible_remaining = actual_remaining if actual_remaining <= 3 else None

        retry_after_seconds = None
        if actual_remaining == 0:
            oldest_ts = _ensure_utc(recent_audits[0]["created_at"]) if recent_audits else now
            retry_after_seconds = max(1, int(((oldest_ts + timedelta(hours=OTP_WINDOW_HOURS)) - now).total_seconds()))

        logger.info("Password reset OTP generated and email dispatched for %s (used=%d/%d)", email, used_count, MAX_OTP_REQUESTS_24H)
        return OTPIssuanceResponse(
            message="A new verification code has been sent to your email." if is_resend else generic_message,
            resend_cooldown_seconds=OTP_RESEND_COOLDOWN_SECONDS,
            remaining_attempts=visible_remaining,
            retry_after_seconds=retry_after_seconds,
        )


@router.post("/forgot-password", response_model=OTPIssuanceResponse)
async def forgot_password(data: ForgotPasswordRequest):
    """Request initial password reset OTP (counts toward 5/24h rolling limit)."""
    return await _issue_password_reset_otp(data.email, is_resend=False)


@router.post("/resend-otp", response_model=OTPIssuanceResponse)
async def resend_otp(data: ResendOTPRequest):
    """Resend password reset OTP (enforces 30s cooldown + 5/24h rolling limit)."""
    return await _issue_password_reset_otp(data.email, is_resend=True)


@router.post("/verify-otp", response_model=VerifyOTPResponse)
async def verify_otp(data: VerifyOTPRequest):
    """
    Verify OTP sent to user's email.

    - Verifies OTP against bcrypt hash
    - Checks attempts < 5 and expiry
    - Issues a 15-minute JWT reset token with purpose=password_reset
    - Marks OTP as used
    """
    db = get_database()
    email = data.email.lower().strip()

    try:
        otp_doc = await retry_db_read(
            lambda: db.password_reset_otps.find_one(
                {
                    "email": email,
                    "used": False,
                    "purpose": {"$in": [OTP_PURPOSE_PASSWORD_RESET, None]},
                },
                sort=[("created_at", -1)],
            )
        )
    except PyMongoError as e:
        logger.error("DB error during OTP verification: %s", e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database temporarily unavailable. Please try again.",
        )

    if not otp_doc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No active OTP found. Please request a new one.",
        )

    if otp_doc.get("attempts", 0) >= 5:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many incorrect attempts. Please request a new OTP.",
        )

    now = datetime.now(timezone.utc)
    expires_at = otp_doc.get("expires_at")
    if expires_at:
        if expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if now > expires_at:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="OTP has expired. Please request a new one.",
            )

    is_valid = False
    try:
        is_valid = bcrypt.checkpw(
            data.otp.encode("utf-8"),
            otp_doc["otp_hash"].encode("utf-8"),
        )
    except Exception:
        is_valid = False

    if not is_valid:
        try:
            await db.password_reset_otps.update_one(
                {"_id": otp_doc["_id"]},
                {"$inc": {"attempts": 1}},
            )
        except PyMongoError:
            pass
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Incorrect OTP.",
        )

    # Generate short-lived reset token (JWT, 15 minutes, with purpose=password_reset claim)
    payload = {
        "sub": email,
        "purpose": "password_reset",
        "exp": now + timedelta(minutes=15),
        "iat": now,
    }
    reset_token = jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)

    # Mark OTP as used
    try:
        await db.password_reset_otps.update_one(
            {"_id": otp_doc["_id"]},
            {"$set": {"used": True}},
        )
    except PyMongoError as e:
        logger.error("DB error marking OTP as used: %s", e)

    logger.info("OTP verified for %s", email)
    return VerifyOTPResponse(
        reset_token=reset_token,
        message="OTP verified. You may now reset your password.",
    )


@router.post("/reset-password", response_model=MessageResponse)
async def reset_password(data: ResetPasswordRequest):
    """
    Reset password using reset token.

    - Validates JWT reset token and purpose claim
    - Verifies used=True OTP exists and reset_done is not True
      (uses retry_db_read — this lookup is the most likely to hit a stale
       Atlas connection after the OTP verification step, which may have been
       the last DB activity)
    - Validates new password length >= 8
    - Hashes password with hash_password from app.core.auth
    - Updates user in MongoDB
    - Marks OTP as reset_done=True
    """
    db = get_database()

    try:
        payload = jwt.decode(
            data.reset_token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
        )
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid reset token.",
        )

    if payload.get("purpose") != "password_reset":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid reset token.",
        )

    email = payload.get("sub")
    if not email:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid reset token.",
        )
    email = email.lower().strip()

    # This lookup is the confirmed failure point — wrap with retry_db_read.
    # The verify-otp step may have been the last DB activity; Atlas may have
    # recycled the connection in the meantime (especially if the user took time
    # to type their new password). The retry helper transparently recovers.
    try:
        otp_doc = await retry_db_read(
            lambda: db.password_reset_otps.find_one({
                "email": email,
                "used": True,
                "reset_done": {"$ne": True},
            })
        )
    except PyMongoError as e:
        logger.error("DB error during reset-password OTP lookup: %s", e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database temporarily unavailable. Please try again.",
        )

    if not otp_doc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Reset token has already been used or is invalid.",
        )

    if len(data.new_password) < 8:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password must be at least 8 characters long.",
        )

    try:
        user = await retry_db_read(
            lambda: db.users.find_one({"email": email})
        )
    except PyMongoError as e:
        logger.error("DB error fetching user during password reset: %s", e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database temporarily unavailable. Please try again.",
        )

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User account not found.",
        )

    new_hash = hash_password(data.new_password)
    now = datetime.now(timezone.utc)

    try:
        await db.users.update_one(
            {"email": email},
            {"$set": {"password_hash": new_hash, "updated_at": now}},
        )
        await db.password_reset_otps.update_one(
            {"_id": otp_doc["_id"]},
            {"$set": {"reset_done": True}},
        )
    except PyMongoError as e:
        logger.error("DB error during password update: %s", e)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Database temporarily unavailable. Please try again.",
        )

    logger.info("Password reset completed for %s", email)
    return MessageResponse(
        message="Password reset successful. Please log in with your new password."
    )
