"""Passphrase encryption shared by the sync and the dashboard page.

AES-256-GCM with a key from PBKDF2-SHA256. The page decrypts the same format
in the browser with WebCrypto, so the data file can sit on a public web page
and only someone with the passphrase can read it.
"""
import base64
import json
import os

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

ITERATIONS = 310_000


def _key(passphrase: str, salt: bytes, iterations: int) -> bytes:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=iterations)
    return kdf.derive(passphrase.encode("utf-8"))


def encrypt(obj, passphrase: str) -> str:
    salt, iv = os.urandom(16), os.urandom(12)
    data = json.dumps(obj, separators=(",", ":")).encode("utf-8")
    ct = AESGCM(_key(passphrase, salt, ITERATIONS)).encrypt(iv, data, None)
    b64 = lambda b: base64.b64encode(b).decode("ascii")
    return json.dumps({"v": 1, "kdf": "pbkdf2-sha256", "iter": ITERATIONS,
                       "salt": b64(salt), "iv": b64(iv), "ct": b64(ct)})


def decrypt(text: str, passphrase: str):
    box = json.loads(text)
    salt, iv, ct = (base64.b64decode(box[k]) for k in ("salt", "iv", "ct"))
    data = AESGCM(_key(passphrase, salt, int(box.get("iter", ITERATIONS)))).decrypt(iv, ct, None)
    return json.loads(data.decode("utf-8"))
