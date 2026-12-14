"""Settings. Everything can be overridden with environment variables (see .env.example)."""

import os
import secrets

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR") or os.path.join(BASE_DIR, "data")
SHOT_DIR = os.path.join(DATA_DIR, "shots")
DB_PATH = os.path.join(DATA_DIR, "spinchat.db")
os.makedirs(SHOT_DIR, exist_ok=True)


def _persisted(filename, env_name, nbytes=32):
    """Use the environment variable if set, otherwise generate a value once and keep it
    in the data folder so it survives restarts (handy when running locally)."""
    value = os.environ.get(env_name)
    if value:
        return value
    path = os.path.join(DATA_DIR, filename)
    try:
        with open(path, encoding="utf-8") as f:
            saved = f.read().strip()
        if saved:
            return saved
    except FileNotFoundError:
        pass
    value = secrets.token_urlsafe(nbytes)
    with open(path, "w", encoding="utf-8") as f:
        f.write(value)
    return value


SECRET_KEY = _persisted("secret_key.txt", "SECRET_KEY")
ADMIN_PASSWORD = _persisted("admin_password.txt", "ADMIN_PASSWORD", 9)
ADMIN_PASSWORD_FROM_ENV = bool(os.environ.get("ADMIN_PASSWORD"))

# Running behind a proxy (Render, Railway, Nginx...)? Set TRUST_PROXY=1 so real visitor
# IP addresses and https links are used. PROXY_HOPS = how many proxies sit in front of you.
TRUST_PROXY = os.environ.get("TRUST_PROXY") == "1"
PROXY_HOPS = int(os.environ.get("PROXY_HOPS", "1"))

COOKIE_SECURE = os.environ.get("COOKIE_SECURE") == "1" or os.environ.get("HTTPS") == "1"

# Moderation
AUTO_BAN_REPORTS = int(os.environ.get("AUTO_BAN_REPORTS", "3"))   # separate reporters in 24h
AUTO_BAN_HOURS = int(os.environ.get("AUTO_BAN_HOURS", "24"))
SHOT_RETENTION_DAYS = int(os.environ.get("SHOT_RETENTION_DAYS", "30"))

# Google login (optional)
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET", "")
