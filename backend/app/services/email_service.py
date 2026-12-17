"""
Email service supporting Brevo Transactional Email API (default) and SMTP fallback.

Sends emails for:
- Group membership invitations
- Password reset OTPs / OTP resends

Gracefully handles failures — email failure does NOT roll back database state,
except for OTP emails where the caller cleans up on failure.

Security:
- Never logs API keys, SMTP passwords, or OTP values.
"""

import logging
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import aiosmtplib
import httpx

from app.core.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

BREVO_EMAIL_ENDPOINT = "https://api.brevo.com/v3/smtp/email"
_BREVO_TIMEOUT_SECONDS = 15.0
_SMTP_TIMEOUT_SECONDS = 15


def _extract_brevo_error(resp: httpx.Response) -> str:
    """Safely extract error details from a Brevo API response without leaking secrets."""
    try:
        data = resp.json()
        if isinstance(data, dict):
            code = data.get("code")
            msg = data.get("message")
            if code and msg:
                return f"{code}: {msg}"
            if msg:
                return str(msg)
    except Exception:
        pass
    return f"HTTP {resp.status_code}"


async def _send_via_brevo(
    to_email: str,
    to_name: str,
    subject: str,
    html_body: str,
    text_body: str | None = None,
) -> bool:
    """
    Send a transactional email asynchronously via Brevo HTTP API v3.

    Never touches SMTP and never logs the API key.
    """
    api_key = (settings.brevo_api_key or "").strip()
    if not api_key:
        logger.error("Brevo email delivery failed: BREVO_API_KEY is not configured.")
        return False

    sender_email = (settings.mail_from or "").strip()
    sender_name = (settings.mail_from_name or "SplitIt").strip()
    if not sender_email:
        logger.error("Brevo email delivery failed: MAIL_FROM sender address is not configured.")
        return False

    recipient_email = (to_email or "").strip()
    if not recipient_email or "@" not in recipient_email:
        logger.error("Brevo email delivery aborted: invalid recipient email address.")
        return False

    payload: dict = {
        "sender": {
            "name": sender_name,
            "email": sender_email,
        },
        "to": [
            {
                "email": recipient_email,
                "name": (to_name or recipient_email).strip(),
            }
        ],
        "subject": subject,
        "htmlContent": html_body,
    }
    if text_body:
        payload["textContent"] = text_body

    headers = {
        "api-key": api_key,
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=_BREVO_TIMEOUT_SECONDS) as client:
            resp = await client.post(BREVO_EMAIL_ENDPOINT, json=payload, headers=headers)
    except httpx.TimeoutException:
        logger.error(
            "Brevo API request timed out after %.1fs while sending email to %s",
            _BREVO_TIMEOUT_SECONDS,
            recipient_email,
        )
        return False
    except httpx.RequestError as exc:
        logger.error(
            "Network error communicating with Brevo API while sending to %s: %s",
            recipient_email,
            type(exc).__name__,
        )
        return False
    except Exception as exc:
        logger.error(
            "Unexpected error sending email via Brevo to %s: %s",
            recipient_email,
            type(exc).__name__,
        )
        return False

    if resp.status_code in (200, 201, 202):
        message_id = None
        try:
            body = resp.json()
            if isinstance(body, dict):
                message_id = body.get("messageId")
        except Exception:
            pass
        logger.info("Email sent via Brevo API to %s (messageId=%s)", recipient_email, message_id)
        return True

    err_detail = _extract_brevo_error(resp)
    err_lower = err_detail.lower()

    if resp.status_code == 401:
        logger.error(
            "Brevo API rejected authentication (HTTP 401): verify BREVO_API_KEY is valid."
        )
    elif resp.status_code in (400, 403) and ("sender" in err_lower or "verif" in err_lower):
        logger.error(
            "Brevo rejected sender '%s' (HTTP %d): sender email/domain must be verified in Brevo (%s).",
            sender_email,
            resp.status_code,
            err_detail,
        )
    elif resp.status_code == 429:
        logger.warning("Brevo API rate limit exceeded (HTTP 429) while sending to %s.", recipient_email)
    else:
        logger.error(
            "Brevo API rejected email to %s (HTTP %d): %s",
            recipient_email,
            resp.status_code,
            err_detail,
        )
    return False


async def _send_via_smtp(
    to_email: str,
    subject: str,
    html_body: str,
    text_body: str | None = None,
) -> bool:
    """Fallback async SMTP email delivery (preserved for non-Brevo providers)."""
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = f"{settings.mail_from_name} <{settings.mail_from}>"
    msg["To"] = to_email
    if text_body:
        msg.attach(MIMEText(text_body, "plain"))
    msg.attach(MIMEText(html_body, "html"))

    try:
        await aiosmtplib.send(
            msg,
            hostname=settings.mail_server,
            port=settings.mail_port,
            username=settings.mail_username or None,
            password=settings.mail_password or None,
            start_tls=settings.mail_starttls,
            use_tls=settings.mail_ssl_tls,
            timeout=_SMTP_TIMEOUT_SECONDS,
        )
        logger.info("Email sent via SMTP to %s", to_email)
        return True
    except Exception as exc:
        logger.error("Failed to send email via SMTP to %s: %s", to_email, exc)
        return False


async def _send_email(
    to_email: str,
    to_name: str,
    subject: str,
    html_body: str,
    text_body: str | None = None,
) -> bool:
    """Route email delivery to the configured provider (`brevo` or `smtp`)."""
    provider = (getattr(settings, "mail_provider", "brevo") or "brevo").strip().lower()
    if provider == "brevo":
        return await _send_via_brevo(
            to_email=to_email,
            to_name=to_name,
            subject=subject,
            html_body=html_body,
            text_body=text_body,
        )
    if provider == "smtp":
        return await _send_via_smtp(
            to_email=to_email,
            subject=subject,
            html_body=html_body,
            text_body=text_body,
        )

    logger.error("Unsupported MAIL_PROVIDER '%s' (expected 'brevo' or 'smtp').", provider)
    return False


async def send_group_invitation_email(
    to_email: str,
    to_name: str,
    group_name: str,
    inviter_name: str,
) -> bool:
    """
    Send a group invitation email.

    Returns True on success, False on failure.
    Failure is logged but does NOT raise — caller handles it gracefully.
    """
    if not settings.mail_enabled:
        logger.info(
            "Email disabled. Would have sent group invitation to %s for group '%s'",
            to_email, group_name,
        )
        return True  # Pretend success in dev

    subject = f"You've been added to '{group_name}' on SplitIt"
    app_link = f"{settings.frontend_url}/groups"

    html_body = f"""
    <html><body style="font-family: Arial, sans-serif; max-width: 600px; margin: auto; padding: 24px;">
      <h2 style="color: #6366f1;">You've been added to a group!</h2>
      <p>Hi <strong>{to_name}</strong>,</p>
      <p><strong>{inviter_name}</strong> has added you to the group
         <strong>"{group_name}"</strong> on SplitIt.</p>
      <p>You can now view shared expenses, balances, and settlements for this group.</p>
      <p style="margin-top: 24px;">
        <a href="{app_link}"
           style="background: #6366f1; color: white; padding: 12px 24px;
                  border-radius: 6px; text-decoration: none; font-weight: bold;">
          View Group
        </a>
      </p>
      <hr style="margin-top: 32px; border: none; border-top: 1px solid #e5e7eb;" />
      <p style="color: #9ca3af; font-size: 12px;">
        SplitIt — Group Expense Splitter
      </p>
    </body></html>
    """
    text_body = (
        f"Hi {to_name},\n\n"
        f"{inviter_name} has added you to the group \"{group_name}\" on SplitIt.\n"
        f"You can now view shared expenses, balances, and settlements: {app_link}\n\n"
        f"SplitIt — Group Expense Splitter"
    )

    return await _send_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
    )


async def send_password_reset_otp_email(
    to_email: str,
    to_name: str,
    otp: str,
) -> bool:
    """
    Send a password reset OTP email.

    Returns True on success, False on failure.
    Failure is logged but does NOT raise — caller handles it gracefully.

    IMPORTANT: When mail_enabled=False this function returns False (not True),
    so the caller (forgot_password / resend_otp) will NOT leave a usable OTP in
    the database.
    """
    if not settings.mail_enabled:
        logger.warning(
            "MAIL_ENABLED=False — OTP email NOT sent to %s. "
            "Configure email provider and set MAIL_ENABLED=true to enable password reset.",
            to_email,
        )
        return False  # Caller will delete the OTP document on False

    subject = "Your Password Reset OTP — SplitIt"
    html_body = f"""
    <html><body style="font-family: Arial, sans-serif; max-width: 600px; margin: auto; padding: 24px;">
      <h2 style="color: #6366f1;">Password Reset Request</h2>
      <p>Hi <strong>{to_name}</strong>,</p>
      <p>We received a request to reset your password for SplitIt.</p>
      <p>Your 6-digit verification code is:</p>
      <div style="background: #f3f4f6; border-radius: 8px; padding: 16px; text-align: center; margin: 24px 0;">
        <span style="font-size: 32px; font-weight: bold; letter-spacing: 6px; color: #1f2937;">{otp}</span>
      </div>
      <p>This code will expire in <strong>10 minutes</strong>. If you did not request this code, you can safely ignore this email.</p>
      <hr style="margin-top: 32px; border: none; border-top: 1px solid #e5e7eb;" />
      <p style="color: #9ca3af; font-size: 12px;">
        SplitIt — Group Expense Splitter
      </p>
    </body></html>
    """
    text_body = (
        f"Hi {to_name},\n\n"
        f"We received a request to reset your password for SplitIt.\n"
        f"Your 6-digit verification code is: {otp}\n\n"
        f"This code will expire in 10 minutes. If you did not request this code, you can safely ignore this email.\n\n"
        f"SplitIt — Group Expense Splitter"
    )

    return await _send_email(
        to_email=to_email,
        to_name=to_name,
        subject=subject,
        html_body=html_body,
        text_body=text_body,
    )
