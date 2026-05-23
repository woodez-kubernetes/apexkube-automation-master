"""Production settings — secure cookies, no DEBUG, static collection target."""
from pathlib import Path

from .base import *  # noqa: F401,F403

DEBUG = False
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_SECURE = True
CSRF_COOKIE_SECURE = True
STATIC_ROOT = Path("/opt/ansible-controller/staticfiles")
