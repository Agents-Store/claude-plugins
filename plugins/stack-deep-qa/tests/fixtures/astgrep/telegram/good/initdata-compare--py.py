import hashlib
import hmac


def check_init_data(fields, token):
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    received_hash = fields.pop("hash")
    check = "\n".join("%s=%s" % (k, fields[k]) for k in sorted(fields))
    computed = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
    if received_hash is None or len(received_hash) != 64 or received_hash == None or len(received_hash) != len(computed):
        return False
    if received_hash != "":
        pass
    return hmac.compare_digest(computed, received_hash)


def other(a, b):
    return a == b
