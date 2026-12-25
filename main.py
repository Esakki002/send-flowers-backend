import hmac
import hashlib
import secrets
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Dict, Any
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI, HTTPException, status
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
import razorpay

from config import (
    APP_ENV,
    RAZORPAY_MODE,
    RAZORPAY_KEY_ID,
    RAZORPAY_KEY_SECRET,
    FRONTEND_MODE,
    FRONTEND_URL,
    FRONTEND_PROD_URL,
    FRONTEND_TEST_URL,
    ROSE_PRICE_INR,
    FREE_ROSE_COUPON_CODE,
    HOST,
    PORT,
    RESEND_API_KEY,
    RESEND_FROM_EMAIL,
    SMTP_USER,
    SMTP_PASSWORD,
)
import database
from email_service import send_rose_email
from rate_limiter import RateLimitAndSecurityMiddleware

# Configure structured logging for the entire backend application
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] [%(name)s]: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("sendflowers.api")

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan context for startup and shutdown logging."""
    logger.info("==========================================================")
    logger.info("🌸 SendFlowers 3D Rose Platform Backend Starting Up")
    logger.info(
        "Environment: %s | Razorpay Mode: %s | Frontend Mode: %s",
        APP_ENV,
        RAZORPAY_MODE,
        FRONTEND_MODE,
    )
    logger.info("Host Binding: %s:%d | Frontend Origin: %s", HOST, PORT, FRONTEND_URL)
    logger.info("Standard Rose Price: ₹%d INR", ROSE_PRICE_INR)
    logger.info(
        "Razorpay Gateway (%s): %s",
        RAZORPAY_MODE.upper(),
        "MOCK MODE (using test fallback)" if is_mock_key() else f"CONFIGURED ({RAZORPAY_KEY_ID[:10]}...)",
    )
    if RESEND_API_KEY:
        email_status = f"ENABLED (Resend API - from: {RESEND_FROM_EMAIL})"
    elif SMTP_USER and SMTP_PASSWORD:
        email_status = "ENABLED (Live SMTP dispatch)"
    else:
        email_status = "SIMULATED (Logs & console only)"
    logger.info("Email Service: %s", email_status)
    logger.info("Database File Path: %s", database.ORDERS_FILE)
    logger.info("==========================================================")
    yield
    logger.info("🌸 SendFlowers Backend Server Shutting Down Gracefully")

app = FastAPI(
    title="SendFlowers Backend",
    description="Backend for SendFlowers 3D Rose Gift Platform with Razorpay, Rate Limiting & Security",
    version="1.0.0",
    lifespan=lifespan,
)

# 1. Security headers & Rate limiting middleware
app.add_middleware(RateLimitAndSecurityMiddleware)

# 2. CORS middleware for frontend Vite app
configured_origins = [orig.strip().rstrip("/") for orig in FRONTEND_URL.split(",") if orig.strip()]
allowed_origins = list(set([
    *configured_origins,
    FRONTEND_PROD_URL,
    FRONTEND_TEST_URL,
    "https://sendflowers.site",
    "https://www.sendflowers.site",
    "https://send-flowers-frontend.mesakkiappan02.workers.dev",
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
    "http://localhost:5000",
    "http://127.0.0.1:5000",
    "https://send-flowers-frontend.mesakkiappan02.workers.dev",
    "https://sendflowers.site"
]))

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "HEAD", "POST", "OPTIONS"],
    allow_headers=["*"],
)

# Request Models with validation & size limits
class CreateOrderRequest(BaseModel):
    senderName: str = Field(..., min_length=1, max_length=100)
    recipientName: str = Field(..., min_length=1, max_length=100)
    message: str = Field(..., min_length=1, max_length=500)
    language: str = Field("en", pattern="^(en|ta)$")
    email: Optional[str] = Field("", max_length=255)
    delivery: str = Field("link", pattern="^(email|qr|link)$")
    amount: Optional[int] = Field(None, ge=1, le=100000)
    deviceId: Optional[str] = Field(None, max_length=128)
    audioData: Optional[str] = Field(None, max_length=5_000_000)

class VerifyPaymentRequest(BaseModel):
    razorpay_order_id: str = Field(..., max_length=128)
    razorpay_payment_id: str = Field(..., max_length=128)
    razorpay_signature: str = Field(..., max_length=256)
    senderName: str = Field(..., min_length=1, max_length=100)
    recipientName: str = Field(..., min_length=1, max_length=100)
    message: str = Field(..., min_length=1, max_length=500)
    language: str = Field("en", pattern="^(en|ta)$")
    email: Optional[str] = Field("", max_length=255)
    delivery: str = Field("link", pattern="^(email|qr|link)$")
    cardId: Optional[str] = Field(None, max_length=64)
    deviceId: Optional[str] = Field(None, max_length=128)
    audioData: Optional[str] = Field(None, max_length=5_000_000)
    frontendUrl: Optional[str] = Field(None, max_length=500)
    origin: Optional[str] = Field(None, max_length=500)

class CouponValidateRequest(BaseModel):
    code: str = Field(..., min_length=1, max_length=128)

class CouponRedeemRequest(CreateOrderRequest):
    code: str = Field(..., min_length=1, max_length=128)
    redemptionId: str = Field(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    deviceId: str = Field(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    frontendUrl: Optional[str] = Field(None, max_length=500)
    origin: Optional[str] = Field(None, max_length=500)

def _require_coupon(code: str):
    if not FREE_ROSE_COUPON_CODE or not hmac.compare_digest(
        code.strip().upper().encode("utf-8"), FREE_ROSE_COUPON_CODE.encode("utf-8")
    ):
        raise HTTPException(status_code=400, detail="Invalid or unavailable coupon code.")

def _coupon_response(order: dict):
    return {
        "success": True,
        "cardId": order["card_id"],
        "shareUrl": order["share_url"],
        "delivery": order["delivery"],
        "emailResult": order.get("email_result"),
        "message": "Coupon redeemed and rose card created successfully!",
        "amount": 0,
        "priceInr": 0,
    }

@app.post("/api/coupon/validate")
async def validate_coupon(req: CouponValidateRequest):
    _require_coupon(req.code)
    return {"valid": True, "priceInr": 0, "discountInr": ROSE_PRICE_INR}

@app.post("/api/coupon/redeem")
async def redeem_coupon(req: CouponRedeemRequest):
    _require_coupon(req.code)
    frontend_base = (req.frontendUrl or req.origin or FRONTEND_URL.split(",")[0]).strip().rstrip("/")
    if frontend_base not in allowed_origins:
        raise HTTPException(status_code=400, detail="Invalid frontend URL.")
    email = (req.email or "").strip()
    if req.delivery == "email" and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
        raise HTTPException(status_code=400, detail="A valid recipient email is required.")
    order_id = "coupon_" + hashlib.sha256(
        f"{req.deviceId}:{req.redemptionId}".encode("utf-8")
    ).hexdigest()
    card_id = f"rose-{secrets.token_hex(16)}"
    share_url = f"{frontend_base}/{card_id}"
    order = {
        "order_id": order_id,
        "card_id": card_id,
        "amount": 0,
        "amount_paise": 0,
        "currency": "INR",
        "status": "REDEEMED",
        "device_id": req.deviceId,
        "sender_name": req.senderName,
        "recipient_name": req.recipientName,
        "message": req.message,
        "language": req.language,
        "email": email if req.delivery == "email" else "",
        "delivery": req.delivery,
        "audio_data": req.audioData or "",
        "share_url": share_url,
        "paid_at": datetime.now(timezone.utc).isoformat(),
        "email_result": None,
    }
    stored, created = await database.create_coupon_order(order)
    if not created:
        return _coupon_response(stored)
    if req.delivery == "email":
        try:
            email_result = await send_rose_email(
                to_email=email,
                sender_name=req.senderName,
                recipient_name=req.recipientName,
                message=req.message,
                share_url=share_url,
                language=req.language,
            )
        except Exception:
            logger.exception("Coupon email dispatch failed for order %s", order_id)
            email_result = {"success": False, "status": "error"}
        order["email_result"] = email_result
        await database.save_order(order)
    return _coupon_response(order)

def slugify_recipient(name: str) -> str:
    """Create a URL-safe, clean lowercase slug from recipient name."""
    if not name:
        return ""
    normalized = unicodedata.normalize('NFKD', name)
    cleaned = re.sub(r'[^\w\s-]', '', normalized, flags=re.UNICODE).strip().lower()
    slug = re.sub(r'[-\s]+', '-', cleaned).strip('-')
    return slug

def get_razorpay_client() -> razorpay.Client:
    """Initialize and return a Razorpay API client."""
    logger.debug(
        "Instantiating Razorpay client with key_id: %s",
        (RAZORPAY_KEY_ID[:8] + "...") if RAZORPAY_KEY_ID else "None",
    )
    return razorpay.Client(auth=(RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET))

def is_mock_key() -> bool:
    """Check if Razorpay API keys are placeholders or unconfigured."""
    is_mock = (
        not RAZORPAY_KEY_ID
        or "your_key" in RAZORPAY_KEY_ID
        or not RAZORPAY_KEY_SECRET
        or "your_key" in RAZORPAY_KEY_SECRET
    )
    logger.debug("Evaluated is_mock_key: %s", is_mock)
    return is_mock

def mock_payments_allowed() -> bool:
    return (
        APP_ENV not in ("prod", "production", "live")
        and RAZORPAY_MODE == "test"
        and is_mock_key()
    )

@app.get("/api/health")
async def health_check():
    """Health check endpoint to verify server status and gateway integration."""
    razorpay_ready = not is_mock_key()
    logger.info("Health check endpoint queried. Status: healthy, Razorpay ready: %s", razorpay_ready)
    return {
        "status": "healthy",
        "service": "sendflowers-backend",
        "razorpay_configured": razorpay_ready,
        "razorpay_mode": RAZORPAY_MODE,
        "frontend_mode": FRONTEND_MODE,
    }

@app.api_route("/health", methods=["GET", "HEAD"], include_in_schema=False)
@app.api_route("/heartapi", methods=["GET", "HEAD"], include_in_schema=False)
async def heartbeat_page():
    """Render the browser-friendly service heartbeat page."""
    template_path = Path(__file__).parent / "templates" / "heartbeat.html"
    return FileResponse(template_path, media_type="text/html")

@app.get("/api/config")
async def get_config():
    """Return public configuration for client initialization."""
    mock_mode = mock_payments_allowed()
    key_to_return = "rzp_test_mock_mode" if mock_mode else ("" if is_mock_key() else RAZORPAY_KEY_ID)
    logger.info("Public configuration requested. Price: ₹%d, isMock: %s", ROSE_PRICE_INR, mock_mode)
    return {
        "razorpayKeyId": key_to_return,
        "razorpayMode": RAZORPAY_MODE,
        "frontendUrl": FRONTEND_URL,
        "priceInr": ROSE_PRICE_INR,
        "isMockMode": mock_mode,
    }

@app.post("/api/payment/create-order")
async def create_payment_order(req: CreateOrderRequest):
    """Create a new payment order via Razorpay or generate a mock test order."""
    price_in_rupees = ROSE_PRICE_INR
    amount_in_paise = price_in_rupees * 100
    currency = "INR"

    receipt_id = f"rcpt_{secrets.token_hex(6)}"

    logger.info(
        "Processing create-order: sender='%s', recipient='%s', delivery='%s', price=₹%d (%d paise)",
        req.senderName,
        req.recipientName,
        req.delivery,
        price_in_rupees,
        amount_in_paise,
    )

    # Never fabricate payment orders in production.
    if is_mock_key() and not mock_payments_allowed():
        raise HTTPException(status_code=503, detail="Payment service is not configured.")
    if mock_payments_allowed():
        logger.warning(
            "Razorpay API Keys are not set or using placeholder! Generating mock order for end-to-end testing."
        )
        mock_order_id = f"order_mock_{secrets.token_hex(8)}"
        order_record = {
            "order_id": mock_order_id,
            "receipt": receipt_id,
            "amount": price_in_rupees,
            "amount_paise": amount_in_paise,
            "currency": currency,
            "status": "created",
            "is_mock": True,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "details": req.model_dump(exclude={"amount"}),
        }
        await database.save_order(order_record)
        logger.info(
            "Mock order created successfully: %s (amount: ₹%d, receipt: %s)",
            mock_order_id,
            price_in_rupees,
            receipt_id,
        )
        return {
            "orderId": mock_order_id,
            "amount": amount_in_paise,
            "amountInRupees": price_in_rupees,
            "currency": currency,
            "keyId": "rzp_test_mock_mode",
            "isMock": True,
            "message": "Mock order created. To use real Razorpay test checkout, update RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET in backend/.env",
        }

    try:
        logger.debug("Contacting Razorpay API to create order with amount=%d paise", amount_in_paise)
        client = get_razorpay_client()
        order_data = {
            "amount": amount_in_paise,
            "currency": currency,
            "receipt": receipt_id,
            "notes": {
                "senderName": req.senderName,
                "recipientName": req.recipientName,
                "delivery": req.delivery,
            },
        }
        order = client.order.create(data=order_data)
        logger.info(
            "Razorpay order created successfully: order_id='%s', amount=%d paise (₹%d), receipt='%s'",
            order["id"],
            amount_in_paise,
            price_in_rupees,
            receipt_id,
        )

        order_record = {
            "order_id": order["id"],
            "receipt": receipt_id,
            "amount": price_in_rupees,
            "amount_paise": amount_in_paise,
            "currency": currency,
            "status": "created",
            "is_mock": False,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "details": req.model_dump(exclude={"amount"}),
        }
        await database.save_order(order_record)

        return {
            "orderId": order["id"],
            "amount": order["amount"],
            "amountInRupees": price_in_rupees,
            "currency": order["currency"],
            "keyId": RAZORPAY_KEY_ID,
            "isMock": False,
        }
    except Exception as e:
        logger.error(
            "Failed to create Razorpay order for sender '%s' to '%s': %s",
            req.senderName,
            req.recipientName,
            e,
            exc_info=True,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to create Razorpay order: {str(e)}",
        )

@app.post("/api/payment/verify-payment")
async def verify_payment(req: VerifyPaymentRequest):
    """Verify Razorpay payment signature and dispatch the rose gift card."""
    order_id = req.razorpay_order_id
    payment_id = req.razorpay_payment_id
    signature = req.razorpay_signature

    logger.info(
        "Verifying payment for order_id='%s', payment_id='%s' (sender='%s', recipient='%s')",
        order_id,
        payment_id,
        req.senderName,
        req.recipientName,
    )

    # Trust only a previously created order at the server-set price.
    if is_mock_key() and not mock_payments_allowed():
        raise HTTPException(status_code=503, detail="Payment service is not configured.")
    existing_order = await database.get_order_by_id(order_id)
    if (
        not existing_order
        or existing_order.get("status") not in ("created", "PAID")
        or existing_order.get("amount") != ROSE_PRICE_INR
        or existing_order.get("amount_paise") != ROSE_PRICE_INR * 100
        or existing_order.get("currency") != "INR"
    ):
        raise HTTPException(status_code=400, detail="Invalid payment order.")
    is_mock_order = existing_order.get("is_mock") is True and order_id.startswith("order_mock_")
    if (order_id.startswith("order_mock_") or existing_order.get("is_mock")) and not (
        is_mock_order and mock_payments_allowed()
    ):
        raise HTTPException(status_code=400, detail="Invalid payment order.")

    # Verify signature
    is_valid = False
    if is_mock_order and mock_payments_allowed():
        # In mock testing mode, accept mock signature
        logger.info("Mock signature accepted for testing mode: %s / %s", order_id, payment_id)
        is_valid = True
    else:
        try:
            client = get_razorpay_client()
            client.utility.verify_payment_signature(
                {
                    "razorpay_order_id": order_id,
                    "razorpay_payment_id": payment_id,
                    "razorpay_signature": signature,
                }
            )
            is_valid = True
            logger.info("Razorpay SDK signature check passed for order_id: %s", order_id)
        except razorpay.errors.SignatureVerificationError:
            logger.warning("SDK signature check failed for order_id: %s. Attempting fallback HMAC SHA256", order_id)
            # Check manual HMAC SHA256 fallback
            generated_signature = hmac.new(
                RAZORPAY_KEY_SECRET.encode("utf-8"),
                f"{order_id}|{payment_id}".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            is_valid = hmac.compare_digest(generated_signature, signature)
            if is_valid:
                logger.info("Fallback HMAC signature verification passed for order_id: %s", order_id)
            else:
                logger.error("Fallback HMAC signature mismatch for order_id: %s", order_id)
        except Exception as e:
            logger.error("Unexpected error during signature verification for order_id '%s': %s", order_id, e, exc_info=True)
            is_valid = False

    if not is_valid:
        logger.warning(
            "Payment verification REJECTED for order_id='%s', payment_id='%s'. Invalid signature.",
            order_id,
            payment_id,
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid payment signature. Payment verification failed.",
        )

    if existing_order.get("status") == "PAID":
        if existing_order.get("payment_id") != payment_id:
            raise HTTPException(status_code=400, detail="Invalid payment order.")
        return {
            "success": True,
            "cardId": existing_order["card_id"],
            "shareUrl": existing_order["share_url"],
            "delivery": existing_order["delivery"],
            "emailResult": existing_order.get("email_result"),
            "message": "Payment verified and rose card created successfully!",
        }

    # Generate a clean, short, URL-friendly card ID based on recipient name (e.g. 'sandal')
    if req.cardId:
        card_id = req.cardId.strip()
        if re.fullmatch(r"rose-[0-9a-fA-F]{32}", card_id):
            raise HTTPException(status_code=400, detail="Reserved card ID.")
        existing = await database.get_order_by_card_id(card_id)
        if existing and existing.get("order_id") != order_id:
            raise HTTPException(status_code=400, detail="Card ID already exists.")
    else:
        base_slug = slugify_recipient(req.recipientName)
        if not base_slug:
            base_slug = "rose"

        # Check for collision in database
        candidate = base_slug
        existing = await database.get_order_by_card_id(candidate)
        if existing and existing.get("order_id") != order_id:
            short_token = secrets.token_urlsafe(3).lower().replace("-", "").replace("_", "")[:4]
            candidate = f"{base_slug}-{short_token}"
        card_id = candidate

    # Determine base frontend URL: prioritize request frontendUrl/origin if provided, else FRONTEND_URL
    raw_frontend = (req.frontendUrl or req.origin or FRONTEND_URL).split(",")[0].strip() or FRONTEND_URL
    frontend_base = raw_frontend.rstrip("/")

    # Construct the simple, short receiver share URL without bloated query parameters (e.g. https://.../sandal)
    share_url = f"{frontend_base}/{card_id}"
    logger.info("Generated short rose card_id='%s' with share_url='%s'", card_id, share_url)

    # Send rose email if email is provided
    email_result = None
    if req.email and (req.delivery == "email" or "@" in req.email):
        try:
            logger.info("Dispatching rose email to recipient: %s", req.email)
            email_result = await send_rose_email(
                to_email=req.email,
                sender_name=req.senderName,
                recipient_name=req.recipientName,
                message=req.message,
                share_url=share_url,
                language=req.language,
            )
            logger.info("Email delivery result for %s: %s", req.email, email_result.get("status"))
        except Exception as err:
            logger.error("Failed to send rose email to %s: %s", req.email, err, exc_info=True)
            email_result = {"success": False, "status": "error", "error": str(err)}

    # Save finalized order to local JSON database
    order_amount = (
        existing_order.get("amount")
        if existing_order and existing_order.get("amount") is not None
        else ROSE_PRICE_INR
    )
    amount_paise = (
        existing_order.get("amount_paise")
        if existing_order and existing_order.get("amount_paise") is not None
        else order_amount * 100
    )
    final_order = {
        "order_id": order_id,
        "payment_id": payment_id,
        "is_mock": is_mock_order,
        "amount": order_amount,
        "amount_paise": amount_paise,
        "currency": "INR",
        "status": "PAID",
        "card_id": card_id,
        "device_id": req.deviceId or "",
        "sender_name": req.senderName,
        "recipient_name": req.recipientName,
        "message": req.message,
        "language": req.language,
        "email": req.email,
        "delivery": req.delivery,
        "audio_data": req.audioData or "",
        "share_url": share_url,
        "paid_at": datetime.now(timezone.utc).isoformat(),
        "email_result": email_result,
    }
    await database.save_order(final_order)
    logger.info("Successfully completed order %s. Card ID: %s, Paid Amount: ₹%d", order_id, card_id, order_amount)

    return {
        "success": True,
        "cardId": card_id,
        "shareUrl": share_url,
        "delivery": req.delivery,
        "emailResult": email_result,
        "message": "Payment verified and rose card created successfully!",
    }

@app.get("/api/orders")
async def get_orders(device_id: Optional[str] = None, email: Optional[str] = None):
    """Retrieve paid orders for the specific user/device or matching email."""
    logger.info("Orders query received: device_id='%s', email='%s'", device_id, email)
    all_orders = await database.get_all_orders()
    paid_orders = [o for o in all_orders if o.get("status") in ("PAID", "REDEEMED")]

    if device_id:
        paid_orders = [o for o in paid_orders if o.get("device_id") == device_id]
        logger.debug("Filtered %d orders matching device_id='%s'", len(paid_orders), device_id)
    elif email:
        email_clean = email.strip().lower()
        paid_orders = [o for o in paid_orders if (o.get("email") or "").strip().lower() == email_clean]
        logger.debug("Filtered %d orders matching email='%s'", len(paid_orders), email_clean)
    else:
        logger.debug("Neither device_id nor email was supplied. Returning empty orders list for privacy.")
        return []

    paid_orders.sort(key=lambda x: x.get("paid_at") or x.get("created_at") or "", reverse=True)
    logger.info("Returning %d paid orders for query (device_id='%s', email='%s')", len(paid_orders), device_id, email)
    return paid_orders

@app.get("/api/card/{card_id}")
async def get_card(card_id: str):
    """Retrieve card details by card_id from local JSON store."""
    logger.info("Lookup requested for rose card_id='%s'", card_id)
    order = await database.get_order_by_card_id(card_id)
    if (not order
        or order.get("status") not in ("PAID", "REDEEMED")
        or (order.get("status") == "REDEEMED"
            and (order.get("card_id") or "").lower() != card_id.strip().lower())):
        logger.warning("Rose card not found: card_id='%s'", card_id)
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Rose card not found",
        )

    details = order.get("details") or {}
    logger.debug(
        "Successfully retrieved rose card '%s' (recipient='%s', sender='%s')",
        card_id,
        order.get("recipient_name") or details.get("recipientName"),
        order.get("sender_name") or details.get("senderName"),
    )
    return {
        "senderName": order.get("sender_name") or details.get("senderName", ""),
        "recipientName": order.get("recipient_name") or details.get("recipientName", ""),
        "message": order.get("message") or details.get("message", ""),
        "language": order.get("language") or details.get("language", "en"),
        "delivery": order.get("delivery") or details.get("delivery", "link"),
        "audioData": order.get("audio_data") or details.get("audioData") or order.get("audioData", ""),
        "created_at": order.get("paid_at") or order.get("created_at"),
    }
