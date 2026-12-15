import hashlib
import json


def cart_version(cart):
    return hashlib.sha256(json.dumps(cart, sort_keys=True).encode()).hexdigest()[:16]


