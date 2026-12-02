"""Open a Titan pairing envelope on the OCI recipient."""
import base64
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import time

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.mlkem import MLKEM768PrivateKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCMSIV
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

SCHEMA = "merlin-titan-pairing/1"
SUITE = "ML-KEM-768+HKDF-SHA-256+AES-256-GCM-SIV"
ORIGIN = "https://merlin-production.wilborn-asso-2808.chatgpt.site"
STATE = Path("/var/lib/merlin-production-studio/pairing")
DOMAIN = b"merlin-titan-pairing-v1\x00"
TTL = 1800

def decode(value, minimum, maximum=None):
    maximum = minimum if maximum is None else maximum
    if not isinstance(value, str) or len(value) > 4 * ((maximum + 2) // 3):
        raise ValueError("Invalid encoded field")
    raw = base64.b64decode(value, validate=True)
    if not minimum <= len(raw) <= maximum or b64(raw) != value:
        raise ValueError("Invalid decoded field")
    return raw

def b64(raw):
    return base64.b64encode(raw).decode("ascii")

def private_key(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as f:
        mode = os.fstat(f.fileno())
        if not stat.S_ISREG(mode.st_mode) or mode.st_uid != os.geteuid() or mode.st_mode & 0o077:
            raise ValueError("Invalid recipient key ownership or mode")
        raw = f.read(65)
    if len(raw) != 64:
        raise ValueError("Invalid recipient key")
    return MLKEM768PrivateKey.from_private_bytes(raw)

def atomic_write(path, raw):
    fd, temp = tempfile.mkstemp(prefix=".titan-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)

def init_key():
    path = STATE / "titan-recipient.seed"
    if not path.exists():
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(MLKEM768PrivateKey.generate().private_bytes_raw())
            f.flush()
            os.fsync(f.fileno())
    public = private_key(path).public_key().public_bytes_raw()
    print("TITAN_RECIPIENT_PUBLIC=" + b64(public))

def open_envelope(data, key, *, now):
    if set(data) != {"schema", "suite", "origin", "kid", "issued", "expires",
                      "enc", "nonce", "ciphertext"}:
        raise ValueError("Invalid envelope fields")
    kid = hashlib.sha256(key.public_key().public_bytes_raw()).hexdigest()
    if (data["schema"], data["suite"], data["origin"], data["kid"]) != (SCHEMA, SUITE, ORIGIN, kid):
        raise ValueError("Unexpected pairing context")
    issued, expires = data["issued"], data["expires"]
    if type(issued) is not int or type(expires) is not int or expires - issued != TTL:
        raise ValueError("Invalid pairing lifetime")
    if not issued <= now + 30 or now >= expires:
        raise ValueError("Pairing credential expired or not yet valid")
    enc = decode(data["enc"], 1088)
    nonce = decode(data["nonce"], 12)
    aad = json.dumps([SCHEMA, SUITE, ORIGIN, kid, issued, expires, data["enc"]],
                     separators=(",", ":")).encode("ascii")
    secret = key.decapsulate(enc)
    wrapping_key = HKDF(algorithm=hashes.SHA256(), length=32, salt=nonce,
                       info=DOMAIN + aad).derive(secret)
    ciphertext = decode(data["ciphertext"], 17, 8192)
    return AESGCMSIV(wrapping_key).decrypt(nonce, ciphertext, aad)

def install_pairing():
    from merlin_bridge import Studio, config_from, relay_request
    key = private_key(STATE / "titan-recipient.seed")
    envelope = json.loads(sys.stdin.buffer.read(15001))
    raw = open_envelope(envelope, key, now=int(time.time()))
    data = config_from(raw.decode("utf-8"))
    if data["origin"] != ORIGIN:
        raise ValueError("Incorrect relay")
    studio = Studio(18771)
    status = studio.status()
    if not status.get("studio_ready") or not status.get("text_chat_available"):
        raise ValueError("Studio is unavailable")
    relay_request(data, "/bridge/poll", {"status": status})
    atomic_write(STATE / "bridge.json", json.dumps(data, separators=(",", ":")).encode("utf-8"))
    print("TITAN_PAIRING=validated")

if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["init"]:
            init_key()
        elif sys.argv[1:] == ["install"]:
            install_pairing()
        else:
            raise ValueError("Invalid invocation")
    except Exception:
        raise SystemExit("Titan pairing failed validation.") from None
