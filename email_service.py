import logging
import base64
from email.message import EmailMessage
from typing import Dict, Any
import httpx
import aiosmtplib
from config import (
    RESEND_API_KEY,
    RESEND_FROM_EMAIL,
    SMTP_HOST,
    SMTP_PORT,
    SMTP_USER,
    SMTP_PASSWORD,
    SMTP_FROM_EMAIL,
    SMTP_FROM_NAME,
    SMTP_USE_TLS,
)

from email_template import ART_CID, ART_FILENAME, ART_PATH, generate_rose_email_html, render_rose_email

logger = logging.getLogger("sendflowers.email")

async def send_rose_email(
    to_email: str,
    sender_name: str,
    recipient_name: str,
    message: str,
    share_url: str,
    language: str = "en",
) -> Dict[str, Any]:
    logger.info(
        "Initiating rose email send request (to='%s', sender='%s', recipient='%s', language='%s')",
        to_email,
        sender_name,
        recipient_name,
        language,
    )
    if not to_email or not to_email.strip():
        logger.warning("Email sending skipped: No recipient email provided")
        return {"success": False, "status": "skipped", "message": "No recipient email provided"}

    to_email = to_email.strip()
    try:
        rendered = render_rose_email(sender_name, recipient_name, message, share_url, language)
    except ValueError:
        logger.warning("Email sending skipped: invalid card link")
        return {"success": False, "status": "error", "message": "Invalid gift link"}
    subject = rendered.subject
    html_content = rendered.html
    text_content = rendered.text
    # Embedded brand artwork needs no external fetch, tracking URL, or extra service.
    # A missing image must not prevent delivery: use the same template without it.
    try:
        art = ART_PATH.read_bytes()
        if not art.startswith(b"\x89PNG\r\n\x1a\n"):
            raise OSError("Invalid illustration")
    except OSError:
        logger.warning("Rose email illustration unavailable; sending text and HTML")
        art = None
        html_content = render_rose_email(sender_name, recipient_name, message, share_url, language, include_art=False).html

    # 1. Preferred: Send via Resend API
    if RESEND_API_KEY:
        logger.info("Attempting to send rose email to '%s' via Resend API", to_email)
        headers = {
            "Authorization": f"Bearer {RESEND_API_KEY.strip()}",
            "Content-Type": "application/json",
        }
        payload = {
            "from": RESEND_FROM_EMAIL,
            "to": [to_email],
            "subject": subject,
            "html": html_content,
            "text": text_content,
        }
        if art:
            payload["attachments"] = [{
                "filename": ART_FILENAME,
                "content": base64.b64encode(art).decode("ascii"),
                "content_id": ART_CID,
                "content_type": "image/png",
            }]
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                res = await client.post(
                    "https://api.resend.com/emails",
                    headers=headers,
                    json=payload,
                )

            if 200 <= res.status_code < 300:
                data = res.json()
                email_id = data.get("id")
                logger.info(
                    "Rose email delivered successfully to '%s' via Resend (email_id='%s')",
                    to_email,
                    email_id,
                )
                return {
                    "success": True,
                    "status": "sent",
                    "message": "Email sent successfully via Resend",
                    "to": to_email,
                    "id": email_id,
                }
            else:
                err_detail = res.text
                try:
                    err_json = res.json()
                    err_detail = err_json.get("message", res.text)
                except Exception:
                    pass
                logger.error(
                    "Resend API error (%d) sending email to '%s': %s",
                    res.status_code,
                    to_email,
                    err_detail,
                )
                if not (SMTP_USER and SMTP_PASSWORD):
                    return {
                        "success": False,
                        "status": "error",
                        "message": f"Resend API error ({res.status_code}): {err_detail}",
                        "to": to_email,
                    }
                logger.info("Falling back to SMTP dispatch after Resend error...")
        except Exception as e:
            logger.error(
                "Exception while sending email to '%s' via Resend: %s",
                to_email,
                e,
                exc_info=True,
            )
            if not (SMTP_USER and SMTP_PASSWORD):
                return {
                    "success": False,
                    "status": "error",
                    "message": f"Failed to send email via Resend: {str(e)}",
                    "to": to_email,
                }
            logger.info("Falling back to SMTP dispatch after Resend exception...")

    # 2. Fallback: Send via SMTP if configured
    if SMTP_USER and SMTP_PASSWORD:
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = f"{SMTP_FROM_NAME} <{SMTP_FROM_EMAIL}>"
        msg["To"] = to_email
        msg.set_content(text_content)
        msg.add_alternative(html_content, subtype="html")
        if art:
            msg.get_payload()[-1].add_related(
                art, maintype="image", subtype="png", cid=f"<{ART_CID}>",
                filename=ART_FILENAME, disposition="inline",
            )

        logger.debug(
            "Connecting to SMTP server at %s:%d (from='%s', TLS=%s)",
            SMTP_HOST,
            SMTP_PORT,
            SMTP_FROM_EMAIL,
            SMTP_USE_TLS,
        )
        try:
            if SMTP_PORT == 465:
                await aiosmtplib.send(
                    msg,
                    hostname=SMTP_HOST,
                    port=SMTP_PORT,
                    username=SMTP_USER,
                    password=SMTP_PASSWORD,
                    use_tls=True,
                    timeout=15,
                )
            else:
                await aiosmtplib.send(
                    msg,
                    hostname=SMTP_HOST,
                    port=SMTP_PORT,
                    username=SMTP_USER,
                    password=SMTP_PASSWORD,
                    start_tls=SMTP_USE_TLS,
                    timeout=15,
                )
            logger.info("Rose email delivered successfully to '%s' via SMTP (%s:%d)", to_email, SMTP_HOST, SMTP_PORT)
            return {"success": True, "status": "sent", "message": "Email sent successfully via SMTP", "to": to_email}
        except Exception as e:
            logger.error("Failed to send rose email to '%s' via SMTP: %s", to_email, e, exc_info=True)
            return {
                "success": False,
                "status": "error",
                "message": f"Failed to send email: {str(e)}",
                "to": to_email,
            }

    # 3. Neither Resend nor SMTP configured -> Simulation
    logger.info(
        "[SIMULATED EMAIL] No email provider configured in backend/.env. Simulated delivery to: '%s' | Subject: '%s' | Card: %s",
        to_email,
        subject,
        share_url,
    )
    print("\n" + "=" * 60)
    print(f"📧 [SIMULATED EMAIL - NO EMAIL PROVIDER CONFIGURED]")
    print(f"To: {to_email}")
    print(f"Subject: {subject}")
    print(f"From: {sender_name}")
    print(f"Card URL: {share_url}")
    print(f"Message: {message}")
    print("To send real emails, set RESEND_API_KEY in backend/.env")
    print("=" * 60 + "\n")
    return {
        "success": True,
        "status": "simulated",
        "message": "Email simulated (configure RESEND_API_KEY in backend/.env to send real emails)",
        "to": to_email,
    }

