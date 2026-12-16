"""The hand-written initData check of the buggy bot (used by `/api/orders`): the hash is right, but it is compared with `!=` and `auth_date` is never read, so a string signed years ago works."""
import hashlib
import hmac
import json
from urllib.parse import parse_qsl


def user_of(raw: str, token: str, now: float = None):
    """The user dict of a validly signed initData string, or None."""
    fields = dict(parse_qsl(raw, keep_blank_values=True))
    received_hash = fields.pop("hash", "")
    check = "\n".join("%s=%s" % (key, fields[key]) for key in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    calculated_hash = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if calculated_hash != received_hash:
        return None
    try:
        return json.loads(fields.get("user", "null"))
    except ValueError:
        return None
