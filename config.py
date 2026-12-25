import os
import logging
from pathlib import Path
from dotenv import load_dotenv

logger = logging.getLogger("sendflowers.config")

BASE_DIR = Path(__file__).resolve().parent
env_path = BASE_DIR / ".env"
if env_path.exists():
    load_dotenv(env_path)
    logger.debug("Loaded environment variables from %s", env_path)
else:
    load_dotenv()
    logger.debug("No local .env file found at %s. Using system environment variables.", env_path)

# Environment / Mode Flags ("test" or "prod")
APP_ENV = os.getenv("APP_ENV", "test").strip().lower()
RAZORPAY_MODE = (os.getenv("RAZORPAY_MODE") or APP_ENV).strip().lower()
FRONTEND_MODE = (os.getenv("FRONTEND_MODE") or APP_ENV).strip().lower()

_PROD_MODES = ("prod", "production", "live")
_LOCAL_MODES = ("local", "dev", "development")

# Razorpay Test & Live Credentials
RAZORPAY_TEST_KEY_ID = os.getenv("RAZORPAY_TEST_KEY_ID", "").strip()
RAZORPAY_TEST_KEY_SECRET = os.getenv("RAZORPAY_TEST_KEY_SECRET", "").strip()
RAZORPAY_LIVE_KEY_ID = os.getenv("RAZORPAY_LIVE_KEY_ID", "").strip()
RAZORPAY_LIVE_KEY_SECRET = os.getenv("RAZORPAY_LIVE_KEY_SECRET", "").strip()

if RAZORPAY_MODE in _PROD_MODES:
    RAZORPAY_MODE = "prod"
    RAZORPAY_KEY_ID = RAZORPAY_LIVE_KEY_ID
    RAZORPAY_KEY_SECRET = RAZORPAY_LIVE_KEY_SECRET
else:
    RAZORPAY_MODE = "test"
    RAZORPAY_KEY_ID = RAZORPAY_TEST_KEY_ID or os.getenv("RAZORPAY_KEY_ID", "rzp_test_your_key_id")
    RAZORPAY_KEY_SECRET = RAZORPAY_TEST_KEY_SECRET or os.getenv("RAZORPAY_KEY_SECRET", "your_key_secret")

HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "5000"))

# Frontend URLs for Prod, Test, and Local
FRONTEND_PROD_URL = os.getenv("FRONTEND_PROD_URL", "https://sendflowers.site").strip().rstrip("/")
FRONTEND_TEST_URL = os.getenv(
    "FRONTEND_TEST_URL", "https://send-flowers-frontend.mesakkiappan02.workers.dev"
).strip().rstrip("/")
FRONTEND_LOCAL_URL = os.getenv("FRONTEND_LOCAL_URL", "http://localhost:5173").strip().rstrip("/")

if FRONTEND_MODE in _PROD_MODES:
    FRONTEND_MODE = "prod"
    FRONTEND_URL = FRONTEND_PROD_URL
elif FRONTEND_MODE in _LOCAL_MODES:
    FRONTEND_MODE = "local"
    FRONTEND_URL = os.getenv("FRONTEND_URL", FRONTEND_LOCAL_URL).strip().rstrip("/")
else:
    FRONTEND_MODE = "test"
    FRONTEND_URL = FRONTEND_TEST_URL

ROSE_PRICE_INR = int(os.getenv("ROSE_PRICE_INR", "99"))
# Set to an empty string to disable the reusable promotional coupon.
FREE_ROSE_COUPON_CODE = os.getenv("FREE_ROSE_COUPON_CODE", "SENDFLOWERTOYOURPARTNER99").strip().upper()

# Email settings - Resend API
RESEND_API_KEY = os.getenv("RESEND_API_KEY", "")
RESEND_FROM_EMAIL = os.getenv("RESEND_FROM_EMAIL", "SendFlowers <onboarding@resend.dev>")

# Fallback SMTP settings
SMTP_HOST = os.getenv("SMTP_HOST", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD", "")
SMTP_FROM_EMAIL = os.getenv("SMTP_FROM_EMAIL", "") or SMTP_USER
SMTP_FROM_NAME = os.getenv("SMTP_FROM_NAME", "SendFlowers")
SMTP_USE_TLS = os.getenv("SMTP_USE_TLS", "true").lower() in ("true", "1", "yes")

# Supabase Configuration
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
ORDERS_FILE = DATA_DIR / "orders.json"

# Dedicated secret configured independently of the Razorpay API keys.
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip()
