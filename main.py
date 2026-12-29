import asyncio
import json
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

from fastapi import FastAPI, HTTPException, status, Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, field_validator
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
    RAZORPAY_WEBHOOK_SECRET,
    HOST,
    PORT,
    RESEND_API_KEY,
    RESEND_FROM_EMAIL,
    SMTP_USER,
    SMTP_PASSWORD,
)
import database
from email_service import send_rose_email
from gift_options import GiftOptions, prepare_new_options, stored_options, lock_metadata, timed_email_content
from rate_limiter import RateLimitAndSecurityMiddleware
from owner_analytics_auth import router as owner_analytics_router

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

@app.exception_handler(database.StorageUnavailable)
async def storage_unavailable(request: Request, exc: database.StorageUnavailable):
    return JSONResponse(status_code=503, content={"detail": "Payment verification temporarily unavailable. Retry without paying again."}, headers={"Retry-After": "5"})

@app.exception_handler(RequestValidationError)
async def sanitized_gift_validation(request: Request, exc: RequestValidationError):
    if request.url.path in ("/api/payment/create-order", "/api/payment/verify-payment", "/api/coupon/redeem"):
        # FastAPI's default 422 contains the rejected input (including photos and private messages).
        return JSONResponse(status_code=422, content={"detail": "Invalid gift or checkout details. Check the photo, countdown and required fields."}, headers={"Cache-Control": "no-store"})
    return await request_validation_exception_handler(request, exc)

app.include_router(owner_analytics_router)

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
ANALYTICS_SOURCES = frozenset(("unattributed", "instagram", "reddit", "linkedin", "facebook", "google", "whatsapp", "youtube", "pinterest", "x", "other"))
analytics_logger = logging.getLogger("sendflowers.conversion")

def analytics_source(value):
    return value if isinstance(value, str) and value in ANALYTICS_SOURCES else "not_attributed"

def log_conversion(event, amount, source):
    # Atomic completion winners only; no order IDs, user identifiers, gift details, or raw UTM.
    if APP_ENV not in ("prod", "production", "live") or (event == "paid_verified" and RAZORPAY_MODE != "prod"):
        return
    analytics_logger.info("conversion %s", json.dumps({"event": event, "amount_inr": amount, "source": analytics_source(source)}, separators=(",", ":")))

BROWSER_ANALYTICS_EVENTS = frozenset(("visit", "demo", "checkout", "paid_observed", "free_observed"))
BROWSER_ANALYTICS_SOURCES = ANALYTICS_SOURCES | {"internal_test"}
BROWSER_ANALYTICS_ORIGINS = frozenset(("https://sendflowers.site", "https://www.sendflowers.site"))
browser_analytics_logger = logging.getLogger("sendflowers.browser_analytics")

@app.post("/api/analytics/event", status_code=204)
async def browser_analytics_event(request: Request):
    """Static-site fallback, aggregate-only and separate from verified conversions."""
    if request.headers.get("origin") not in BROWSER_ANALYTICS_ORIGINS or request.url.query:
        raise HTTPException(status_code=403, detail="Invalid analytics origin.")
    if request.headers.get("dnt") == "1" or request.headers.get("sec-gpc") == "1":
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    if APP_ENV not in ("prod", "production", "live"):
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail="Invalid analytics content type.")
    try:
        if int(request.headers.get("content-length", "0")) > 256:
            raise HTTPException(status_code=413, detail="Analytics payload too large.")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid analytics payload.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 256:
            raise HTTPException(status_code=413, detail="Analytics payload too large.")
        body.extend(chunk)
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeError):
        raise HTTPException(status_code=400, detail="Invalid analytics payload.")
    if (not isinstance(payload, dict) or set(payload) != {"event", "source"}
        or not isinstance(payload["event"], str) or payload["event"] not in BROWSER_ANALYTICS_EVENTS
        or not isinstance(payload["source"], str) or payload["source"] not in BROWSER_ANALYTICS_SOURCES):
        raise HTTPException(status_code=400, detail="Invalid analytics payload.")
    browser_analytics_logger.info("browser_event %s", json.dumps({
        "event": payload["event"], "source": payload["source"], "collector": "render_fallback",
        "internal_test": payload["source"] == "internal_test", "count": 1,
    }, separators=(",", ":")))
    return Response(status_code=204, headers={"Cache-Control": "no-store"})

class CreateOrderRequest(BaseModel):
    giftOptions: Optional[GiftOptions] = None
    analyticsSource: Optional[str] = None

    @field_validator("analyticsSource", mode="before")
    @classmethod
    def sanitize_analytics_source(cls, value):
        return value if isinstance(value, str) and value in ANALYTICS_SOURCES else None
    senderName: str = Field(..., min_length=1, max_length=100)
    recipientName: str = Field(..., min_length=1, max_length=100)
    message: str = Field(..., min_length=1, max_length=500)
    language: str = Field("en", pattern="^(en|ta)$")
    email: Optional[str] = Field("", max_length=255)
    delivery: str = Field("link", pattern="^(email|qr|link)$")
    amount: Optional[int] = Field(None, ge=1, le=100000)
    deviceId: Optional[str] = Field(None, max_length=128)
    audioData: Optional[str] = Field(None, max_length=5_000_000)

    frontendUrl: Optional[str] = Field(None, max_length=500)
    origin: Optional[str] = Field(None, max_length=500)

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
    # Retries after a previously accepted countdown has matured retain the original card.
    previous = await database.get_order_by_id(order_id)
    if previous and previous.get("status") == "REDEEMED" and previous.get("device_id") == req.deviceId:
        return _coupon_response(previous)
    options = prepare_new_options(req.giftOptions)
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
    if options is not None:
        order["gift_options"] = options.model_dump(exclude_none=True)
    stored, created = await database.create_coupon_order(order)
    if not created:
        return _coupon_response(stored)
    log_conversion("free_verified", 0, req.analyticsSource)
    if req.delivery == "email":
        try:
            sender, recipient, content = timed_email_content(stored, req.senderName, req.recipientName, req.message, req.language)
            email_result = await send_rose_email(
                to_email=email,
                sender_name=sender,
                recipient_name=recipient,
                message=content,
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
    req = req.model_copy(update={"giftOptions": prepare_new_options(req.giftOptions)})
    price_in_rupees = ROSE_PRICE_INR
    amount_in_paise = price_in_rupees * 100
    currency = "INR"

    database.require_storage()
    receipt_id = f"rcpt_{secrets.token_hex(6)}"
    recovery_token = secrets.token_urlsafe(32)
    recovery_hash = hashlib.sha256(recovery_token.encode()).hexdigest()

    logger.info(
        "Processing create-order: delivery='%s', price=₹%d (%d paise)",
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
            "details": req.model_dump(exclude={"amount"}, exclude_none=True),
            "recovery_hash": recovery_hash,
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
            "recoveryToken": recovery_token,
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
            # Gift details stay in our order record and need not go to Razorpay.
            "notes": {"delivery": req.delivery},
        }
        order = client.order.create(data=order_data)
        if order.get("amount") != amount_in_paise or order.get("currency") != currency:
            raise ValueError("Provider order amount or currency mismatch")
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
            "details": req.model_dump(exclude={"amount"}, exclude_none=True),
            "recovery_hash": recovery_hash,
        }
        await database.save_order(order_record)

        return {
            "orderId": order["id"],
            "recoveryToken": recovery_token,
            "amount": order["amount"],
            "amountInRupees": price_in_rupees,
            "currency": order["currency"],
            "keyId": RAZORPAY_KEY_ID,
            "isMock": False,
        }
    except database.StorageUnavailable:
        raise
    except Exception as e:
        logger.error("Failed to create Razorpay order (%s)", type(e).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create Razorpay order.",
        )

def _pending():
    return HTTPException(status_code=409, detail="Payment authorized; awaiting capture. Retry verification without paying again.", headers={"Retry-After": "5"})

def _temporary():
    return HTTPException(status_code=503, detail="Payment verification temporarily unavailable. Retry without paying again.", headers={"Retry-After": "5"})

def _paid_response(order):
    return {"success": True, "cardId": order["card_id"], "shareUrl": order["share_url"],
            "delivery": order["delivery"], "emailResult": order.get("email_result"),
            "message": "Payment verified and rose card created successfully!"}

def _validate_saved_order(order, order_id):
    if (not order or order.get("status") not in ("created", "PAID")
        or not isinstance(order.get("amount_paise"), int)
        or order["amount_paise"] <= 0 or not isinstance(order.get("amount"), (int, float))
        or order["amount"] * 100 != order["amount_paise"]
        or (order.get("status") == "created" and order["amount"] != ROSE_PRICE_INR)
        or order.get("currency") != "INR"):
        raise HTTPException(status_code=400, detail="Invalid payment order.")
    mock = order.get("is_mock") is True and order_id.startswith("order_mock_")
    if (order_id.startswith("order_mock_") or order.get("is_mock")) and not (mock and mock_payments_allowed()):
        raise HTTPException(status_code=400, detail="Invalid payment order.")
    return mock

def _validate_captured(payment, order, payment_id):
    if (payment.get("id") != payment_id or payment.get("order_id") != order["order_id"]
        or payment.get("amount") != order["amount_paise"] or payment.get("currency") != order["currency"]):
        raise HTTPException(status_code=400, detail="Payment does not match the stored order.")
    if payment.get("status") == "authorized":
        raise _pending()
    if payment.get("status") != "captured" or payment.get("captured") is not True:
        raise HTTPException(status_code=400, detail="Payment has not been captured.")
    if payment.get("amount_refunded", 0):
        raise HTTPException(status_code=400, detail="Payment has been refunded.")

async def _fetch_payment(payment_id):
    try:
        return await asyncio.to_thread(get_razorpay_client().payment.fetch, payment_id)
    except Exception:
        raise _temporary()

async def _finalize_payment(order, payment_id):
    if order.get("status") == "PAID":
        if order.get("payment_id") != payment_id:
            raise HTTPException(status_code=400, detail="Invalid payment order.")
        return _paid_response(order)
    # All content comes from the saved create-order record, not from a callback.
    details = order.get("details") or {}
    try:
        gift = CreateOrderRequest(**details)
    except Exception:
        raise _temporary()
    frontend_base = (gift.frontendUrl or gift.origin or FRONTEND_URL.split(",")[0]).strip().rstrip("/")
    if APP_ENV in ("prod", "production", "live") or frontend_base not in allowed_origins:
        frontend_base = FRONTEND_URL.split(",")[0].strip().rstrip("/")
    # Random IDs also avoid concurrent name collisions; legacy URLs remain unchanged.
    card_id = "rose-" + secrets.token_hex(16)
    share_url = f"{frontend_base}/{card_id}"
    finalized = {**order, "payment_id": payment_id, "status": "PAID", "card_id": card_id,
        "device_id": gift.deviceId or "", "sender_name": gift.senderName, "recipient_name": gift.recipientName,
        "message": gift.message, "language": gift.language, "email": gift.email, "delivery": gift.delivery,
        "audio_data": gift.audioData or "", "share_url": share_url,
        "paid_at": datetime.now(timezone.utc).isoformat(), "email_result": None}
    saved, winner = await database.finalize_created_order(finalized)
    if saved.get("payment_id") != payment_id:
        raise HTTPException(status_code=400, detail="Invalid payment order.")
    if winner and not order.get("is_mock"):
        log_conversion("paid_verified", saved["amount"], gift.analyticsSource)
    if winner and gift.delivery == "email" and gift.email:
        try:
            sender, recipient, content = timed_email_content(saved, gift.senderName, gift.recipientName, gift.message, gift.language)
            result = await send_rose_email(to_email=gift.email, sender_name=sender,
                recipient_name=recipient, message=content, share_url=share_url, language=gift.language)
        except Exception:
            result = {"success": False, "status": "error"}
        saved["email_result"] = result
        # Card was durably committed, and retries must not re-send if this update fails.
        try:
            await database.save_order(saved)
        except database.StorageUnavailable:
            logger.warning("Email-result update failed for finalized payment")
    return _paid_response(saved)

@app.post("/api/payment/verify-payment")
async def verify_payment(req: VerifyPaymentRequest):
    if is_mock_key() and not mock_payments_allowed():
        raise _temporary()
    order = await database.get_order_by_id(req.razorpay_order_id)
    mock = _validate_saved_order(order, req.razorpay_order_id)
    if not mock:
        expected = hmac.new(RAZORPAY_KEY_SECRET.encode(), f"{req.razorpay_order_id}|{req.razorpay_payment_id}".encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected.encode(), req.razorpay_signature.encode()):
            raise HTTPException(status_code=400, detail="Invalid payment signature.")
        if order.get("status") != "PAID":
            payment = await _fetch_payment(req.razorpay_payment_id)
            _validate_captured(payment, order, req.razorpay_payment_id)
    return await _finalize_payment(order, req.razorpay_payment_id)

class RecoverPaymentRequest(BaseModel):
    orderId: str = Field(..., min_length=1, max_length=128)
    recoveryToken: str = Field(..., min_length=32, max_length=128)

@app.post("/api/payment/recover")
async def recover_payment(req: RecoverPaymentRequest):
    order = await database.get_order_by_id(req.orderId)
    if not order or not order.get("recovery_hash") or not hmac.compare_digest(order["recovery_hash"], hashlib.sha256(req.recoveryToken.encode()).hexdigest()):
        raise HTTPException(status_code=404, detail="Payment recovery not available.")
    mock = _validate_saved_order(order, req.orderId)
    if order.get("status") == "PAID":
        return _paid_response(order)
    if mock or is_mock_key():
        raise _pending()
    try:
        payments = await asyncio.to_thread(get_razorpay_client().order.payments, req.orderId)
    except Exception:
        raise _temporary()
    for payment in payments.get("items", []):
        if payment.get("status") == "captured":
            _validate_captured(payment, order, payment.get("id"))
            return await _finalize_payment(order, payment["id"])
    raise _pending()

@app.post("/api/payment/webhook")
async def payment_webhook(request: Request):
    if not RAZORPAY_WEBHOOK_SECRET:
        raise HTTPException(status_code=503, detail="Webhook not configured.")
    body = await request.body()
    if len(body) > 1_000_000:
        raise HTTPException(status_code=413, detail="Webhook payload too large.")
    expected = hmac.new(RAZORPAY_WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), request.headers.get("X-Razorpay-Signature", "").encode()):
        raise HTTPException(status_code=400, detail="Invalid webhook signature.")
    try:
        data = json.loads(body)
        if data.get("event") not in ("payment.captured", "order.paid"):
            return {"received": True}
        payment = data["payload"]["payment"]["entity"]
        order_id, payment_id = payment["order_id"], payment["id"]
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(status_code=400, detail="Invalid webhook payload.")
    if is_mock_key():
        raise _temporary()
    stored = await database.get_order_by_id(order_id)
    if not stored:
        raise _temporary()
    if _validate_saved_order(stored, order_id):
        raise HTTPException(status_code=400, detail="Invalid webhook order.")
    if stored.get("status") != "PAID":
        _validate_captured(await _fetch_payment(payment_id), stored, payment_id)
    await _finalize_payment(stored, payment_id)
    return {"received": True}

@app.get("/api/orders")
async def get_orders(device_id: Optional[str] = None, email: Optional[str] = None, response: Response = None):
    """Retrieve paid orders for the specific user/device or matching email."""
    if response is not None:
        response.headers["Cache-Control"] = "no-store, private"
    if not device_id and not email:
        return []
    all_orders = await database.get_orders_for_owner(device_id=device_id, email=email)
    paid_orders = [o for o in all_orders if o.get("status") in ("PAID", "REDEEMED")]
    if device_id:
        paid_orders = [o for o in paid_orders if o.get("device_id") == device_id]
    else:
        email_clean = email.strip().lower()
        # Legacy email lookup remains supported, but it is unauthenticated:
        # enhanced cards are device-history-only to protect private bearer links.
        paid_orders = [o for o in paid_orders if (o.get("email") or "").strip().lower() == email_clean and stored_options(o) is None]

    paid_orders.sort(key=lambda x: x.get("paid_at") or x.get("created_at") or "", reverse=True)
    logger.debug("Returning %d completed orders for history", len(paid_orders))
    history = []
    for o in paid_orders:
        locked = lock_metadata(o)
        if locked:
            # Email lookup is not proof of sender identity. Never expose private
            # contents, nested raw data or any delivery results before unlock.
            visible = {k: o.get(k) for k in ("order_id", "card_id", "share_url", "status", "amount", "amount_paise", "currency", "delivery", "paid_at", "created_at")}
            visible.update(locked, sender_name="", recipient_name=("பூட்டப்பட்ட பரிசு" if locked["language"] == "ta" else "Locked gift"), message="")
            history.append(visible)
        elif stored_options(o) is not None:
            # Enhanced history has a small stable projection; never expose photo,
            # audio, nested details, sender device ID or stored payment recovery data.
            item = {k:o.get(k) for k in ("order_id", "card_id", "share_url", "status", "amount", "amount_paise", "currency", "delivery", "paid_at", "created_at", "sender_name", "recipient_name", "message", "email")}
            history.append(item)
        else:
            history.append({k: v for k, v in o.items() if k != "recovery_hash"})
    return history

@app.get("/api/card/{card_id}")
async def get_card(card_id: str, response: Response = None):
    """Retrieve card details by card_id from local JSON store."""
    if response is not None:
        response.headers["Cache-Control"] = "no-store, private"
    order = await database.get_order_by_card_id(card_id)
    if (not order
        or order.get("status") not in ("PAID", "REDEEMED")
        or ((order.get("status") == "REDEEMED"
            or re.fullmatch(r"rose-[0-9a-fA-F]{32}", order.get("card_id") or ""))
            and (order.get("card_id") or "").lower() != card_id.strip().lower())):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Rose card not found",
        )

    locked = lock_metadata(order)
    if locked:
        return locked
    details = order.get("details") or {}
    options = stored_options(order)
    return {
        "senderName": order.get("sender_name") or details.get("senderName", ""),
        "recipientName": order.get("recipient_name") or details.get("recipientName", ""),
        "message": order.get("message") or details.get("message", ""),
        "language": order.get("language") or details.get("language", "en"),
        "delivery": order.get("delivery") or details.get("delivery", "link"),
        "audioData": order.get("audio_data") or details.get("audioData") or order.get("audioData", ""),
        "created_at": order.get("paid_at") or order.get("created_at"),
        **({"giftOptions": options} if options is not None else {}),
    }
