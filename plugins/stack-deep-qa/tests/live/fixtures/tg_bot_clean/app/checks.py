"""The initData check of the clean bot: Telegram's algorithm, the hash compared in constant time, and the age of `auth_date` held to a day."""
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

WINDOW_SECONDS = 24 * 3600


def user_of(raw: str, token: str, now: float = None):
    """The user dict of a valid initData string, or None."""
    pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=False)
    fields = dict(pairs)
    given = fields.pop("hash", "")
    check = "\n".join("%s=%s" % (key, fields[key]) for key in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, given):
        return None
    auth_date = int(fields.get("auth_date", "0") or "0")
    if (time.time() if now is None else now) - auth_date > WINDOW_SECONDS:
        return None
    try:
        return json.loads(fields.get("user", "null"))
    except ValueError:
        return None
