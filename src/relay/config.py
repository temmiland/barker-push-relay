"""Environment configuration and logging setup."""

import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("relay")

def required(name):
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"{name} must be set")
    return value


REGISTRATION_TOKEN = required("REGISTRATION_TOKEN")
APNS_KEY_ID = required("APNS_KEY_ID")
APNS_TEAM_ID = required("APNS_TEAM_ID")
APNS_TOPIC = required("APNS_TOPIC")
APNS_KEY_PATH = required("APNS_KEY_PATH")
RELAY_BASE_URL = required("RELAY_BASE_URL").rstrip("/")
_base = urlsplit(RELAY_BASE_URL)
if (_base.scheme != "https" or not _base.hostname or _base.username is not None
        or _base.password is not None or _base.query or _base.fragment):
    raise ValueError("RELAY_BASE_URL must be an HTTPS URL without credentials, query or fragment")
DB_PATH = os.environ.get("DB_PATH", "push.db")

APNS_KEY = Path(APNS_KEY_PATH).read_text()
