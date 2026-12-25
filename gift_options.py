"""Validated, private gift customization stored in the existing order JSON."""
import base64
import binascii
import re
from datetime import datetime, timezone, timedelta
from io import BytesIO
from typing import Literal, Optional
from fastapi import HTTPException
from pydantic import BaseModel, Field, ConfigDict, field_validator
from PIL import Image, UnidentifiedImageError

MAX_PHOTO_BYTES = 100 * 1024
MAX_PHOTO_EDGE = 1024
JPEG_PREFIX = "data:image/jpeg;base64,"
ISO_TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$")

def now_utc():
    return datetime.now(timezone.utc)

def parse_unlock(value: str) -> datetime:
    if not isinstance(value, str) or not ISO_TIMESTAMP.fullmatch(value):
        raise ValueError("Choose a timezone-aware ISO-8601 date.")
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return ts.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ValueError("Choose a valid unlock date.") from None

def canonical_timestamp(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")

def checked_jpeg(value: str) -> bytes:
    if not value.startswith(JPEG_PREFIX):
        raise ValueError("Photo must be a JPEG data URL.")
    encoded = value[len(JPEG_PREFIX):]
    if len(encoded) > 4 * ((MAX_PHOTO_BYTES + 2) // 3):
        raise ValueError("Photo exceeds 100 KB.")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise ValueError("Invalid JPEG encoding.") from None
    if len(raw) > MAX_PHOTO_BYTES or not raw.startswith(b"\xff\xd8") or not raw.endswith(b"\xff\xd9"):
        raise ValueError("Photo must be a complete JPEG under 100 KB.")
    if base64.b64encode(raw).decode("ascii") != encoded:
        raise ValueError("Invalid JPEG encoding.")
    try:
        with Image.open(BytesIO(raw), formats=["JPEG"]) as photo:
            if not (0 < photo.width <= MAX_PHOTO_EDGE and 0 < photo.height <= MAX_PHOTO_EDGE):
                raise ValueError("Photo dimensions must be at most 1024 × 1024.")
            photo.verify()
        # Pillow's JPEG verify does not fully decode the entropy stream.
        with Image.open(BytesIO(raw), formats=["JPEG"]) as photo:
            photo.load()
    except (UnidentifiedImageError, OSError, SyntaxError, Image.DecompressionBombError):
        raise ValueError("Invalid JPEG image.") from None
    return raw

def strip_photo(value: str) -> str:
    raw = checked_jpeg(value)
    with Image.open(BytesIO(raw), formats=["JPEG"]) as original:
        # Fresh RGB pixel buffer, not original JPEG or its metadata.
        photo = Image.new("RGB", original.size)
        photo.paste(original.convert("RGB"))
        for quality in (85, 75, 65, 50, 35):
            encoded = BytesIO()
            photo.save(encoded, format="JPEG", quality=quality, optimize=True)
            if encoded.tell() <= MAX_PHOTO_BYTES:
                return JPEG_PREFIX + base64.b64encode(encoded.getvalue()).decode("ascii")
    raise HTTPException(status_code=400, detail="Photo too detailed; choose a smaller picture.")

class GiftOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    color: Literal["red", "pink", "cream", "purple"] = "red"
    background: Literal["romantic", "midnight", "garden", "christmas"] = "romantic"
    surprise: bool = Field(False, strict=True)
    photoData: Optional[str] = Field(None, max_length=len(JPEG_PREFIX) + 4 * ((MAX_PHOTO_BYTES + 2) // 3))
    unlockAt: Optional[str] = Field(None, max_length=40)

    @field_validator("photoData")
    @classmethod
    def validate_photo(cls, value):
        if value is not None:
            checked_jpeg(value)
        return value

    @field_validator("unlockAt")
    @classmethod
    def validate_unlock(cls, value):
        return canonical_timestamp(parse_unlock(value)) if value is not None else None

def prepare_new_options(options: Optional[GiftOptions]) -> Optional[GiftOptions]:
    if options is None:
        return None
    if options.unlockAt:
        current = now_utc()
        deadline = parse_unlock(options.unlockAt)
        if not current < deadline <= current + timedelta(days=365):
            raise HTTPException(status_code=400, detail="Choose an unlock time in the next 365 days.")
    return options.model_copy(update={"photoData": strip_photo(options.photoData) if options.photoData is not None else None})

def stored_options(order: dict):
    """New orders keep the validated options in JSONB; old orders lack the field."""
    return order.get("gift_options") or (order.get("details") or {}).get("giftOptions")

def lock_metadata(order: dict, current: Optional[datetime] = None) -> Optional[dict]:
    options = stored_options(order)
    if not isinstance(options, dict) or not options.get("unlockAt"):
        return None
    current = current or now_utc()
    try:
        unlock = parse_unlock(options["unlockAt"])
    except ValueError:
        # If persisted data was corrupted, do not accidentally reveal it.
        raise HTTPException(status_code=503, detail="Gift timing temporarily unavailable.") from None
    if current < unlock:
        return {"locked": True, "unlockAt": canonical_timestamp(unlock),
                "serverTime": canonical_timestamp(current),
                "language": order.get("language") or (order.get("details") or {}).get("language", "en")}
    return None

def timed_email_content(order, sender, recipient, message, language):
    locked = lock_metadata(order)
    if not locked:
        return sender, recipient, message
    if language == "ta":
        return "ஒருவர்", "", f"உங்களுக்காக ஒரு ஆச்சரியம் காத்திருக்கிறது! திறக்கும் நேரம்: {locked['unlockAt']}"
    return "Someone special", "", f"A surprise is waiting for you! It unlocks at {locked['unlockAt']} (UTC)."
