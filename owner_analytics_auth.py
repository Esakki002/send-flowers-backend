"""Owner-only email OTP. No credentials, addresses or tokens are logged."""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from collections import deque

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from config import APP_ENV, RESEND_API_KEY, RESEND_FROM_EMAIL

router = APIRouter(prefix="/api/owner-analytics/auth", include_in_schema=False)
OWNER_EMAIL = os.getenv("OWNER_ANALYTICS_EMAIL", "").strip().lower()
PRIVATE_KEY_B64 = os.getenv("OWNER_ANALYTICS_PRIVATE_KEY_B64", "").strip()
TTL_SECONDS = 600
SESSION_SECONDS = 7200
MAX_CODE_TRIES = 5
ISSUER = "sendflowers-backend-prod"
AUDIENCE = "sendflowers-owner-analytics"
PROD_ORIGINS = {"https://sendflowers.site", "https://www.sendflowers.site"}

def _load_key():
    try:
        key = serialization.load_pem_private_key(base64.b64decode(PRIVATE_KEY_B64, validate=True), password=None)
        if isinstance(key, rsa.RSAPrivateKey) and key.key_size >= 2048:
            return key
    except Exception:
        return None
    return None

_signing_key = _load_key()
def enabled():
    return (APP_ENV in ("prod", "production", "live") and bool(OWNER_EMAIL)
            and bool(RESEND_API_KEY and RESEND_FROM_EMAIL) and _signing_key is not None)

def result(status: int, content: dict):
    return JSONResponse(status_code=status, content=content, headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

async def read_body(request: Request, expected: set):
    if request.headers.get("origin") not in PROD_ORIGINS or not request.headers.get("content-type", "").lower().startswith("application/json"):
        return None
    try:
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 512:
                return None
        data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != expected:
            return None
        return data
    except Exception:
        return None

class OwnerChallenge:
    """Single instance free Render service; restart invalidates challenges, no disk data."""
    def __init__(self):
        self.lock = asyncio.Lock()
        self.salt = secrets.token_bytes(32)
        self.sends = deque()
        self.pending = None

    def digest(self, challenge, code):
        return hmac.new(self.salt, (challenge + ":" + code).encode(), hashlib.sha256).digest()

    async def issue(self, now):
        async with self.lock:
            while self.sends and self.sends[0] <= now - 86400:
                self.sends.popleft()
            if self.sends and self.sends[-1] > now - 90:
                return None
            if len(self.sends) >= 10 or sum(t > now-3600 for t in self.sends) >= 3:
                return None
            challenge, code = secrets.token_urlsafe(24), f"{secrets.randbelow(100_000_000):08d}"
            self.sends.append(now)
            self.pending = {"id": challenge, "digest": self.digest(challenge, code), "expires": now+TTL_SECONDS, "attempts": 0}
            return challenge, code

    async def discard(self, challenge):
        async with self.lock:
            if self.pending and self.pending["id"] == challenge:
                self.pending = None

    async def verify(self, challenge, code, now):
        async with self.lock:
            p = self.pending
            if p is None or not hmac.compare_digest(p["id"], challenge):
                return False
            if p["expires"] <= now:
                self.pending = None
                return False
            p["attempts"] += 1
            valid = hmac.compare_digest(p["digest"], self.digest(challenge, code))
            if valid or p["attempts"] >= MAX_CODE_TRIES:
                self.pending = None
            return valid

_challenges = OwnerChallenge()
def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")

def sign_session(now):
    header = {"alg": "RS256", "typ": "JWT"}
    claims = {"iss": ISSUER, "aud": AUDIENCE, "sub": "owner", "iat": int(now), "exp": int(now)+SESSION_SECONDS}
    payload = (b64url(json.dumps(header,separators=(",",":")).encode()) + "." +
               b64url(json.dumps(claims,separators=(",",":")).encode())).encode()
    signature = _signing_key.sign(payload, padding.PKCS1v15(), hashes.SHA256())
    return payload.decode() + "." + b64url(signature)

async def deliver_code(code):
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            response = await client.post("https://api.resend.com/emails",
                headers={"Authorization":"Bearer "+RESEND_API_KEY.strip()},
                json={"from":RESEND_FROM_EMAIL,"to":[OWNER_EMAIL],
                      "subject":"Your SendFlowers owner dashboard sign-in code",
                      "text":f"Your SendFlowers dashboard code is {code}. It expires in 10 minutes and can be used once. Do not share it. If you did not request this code, ignore this email."})
        return 200 <= response.status_code < 300
    except Exception:
        return False

@router.get("/status")
async def auth_status():
    return result(200 if enabled() else 503, {"ready": enabled()})

@router.post("/request")
async def request_otp(request: Request):
    if not enabled():
        return result(503, {"detail": "Owner login is unavailable."})
    data = await read_body(request, {"email"})
    if not data or not isinstance(data["email"], str) or len(data["email"]) > 254:
        return result(400, {"detail": "Invalid login request."})
    email = data["email"].strip().lower()
    # An unknown address receives the same success/challenge shape but no email.
    if not hmac.compare_digest(email.encode(), OWNER_EMAIL.encode()):
        return result(200, {"challenge": secrets.token_urlsafe(24)})
    issued = await _challenges.issue(time.monotonic())
    if issued is None:
        return result(429, {"detail": "Please wait before requesting another code."})
    challenge, code = issued
    if not await deliver_code(code):
        await _challenges.discard(challenge)
        return result(503, {"detail": "Could not deliver a code. Please try later."})
    return result(200, {"challenge": challenge})

@router.post("/verify")
async def verify_otp(request: Request):
    if not enabled():
        return result(503, {"detail": "Owner login is unavailable."})
    data = await read_body(request, {"challenge", "code"})
    if not data or not isinstance(data["challenge"],str) or not re.fullmatch(r"[A-Za-z0-9_-]{32}",data["challenge"]) or not isinstance(data["code"],str) or not re.fullmatch(r"[0-9]{8}",data["code"]):
        return result(400, {"detail": "Invalid code or request."})
    if not await _challenges.verify(data["challenge"],data["code"],time.monotonic()):
        return result(403, {"detail": "Invalid or expired code. Request a new one if necessary."})
    return result(200, {"token": sign_session(time.time())})
