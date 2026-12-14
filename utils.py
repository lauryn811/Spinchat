"""Small helpers shared by the web routes and the socket handlers."""

from datetime import datetime


def clean(text, limit):
    """Collapse whitespace and cut to a maximum length."""
    return " ".join(str(text or "").split())[:limit]


def client_ip(environ):
    """The visitor's IP. When TRUST_PROXY=1 the proxy middleware has already fixed REMOTE_ADDR."""
    return environ.get("REMOTE_ADDR") or "unknown"


def now_hm():
    return datetime.now().strftime("%H:%M")
