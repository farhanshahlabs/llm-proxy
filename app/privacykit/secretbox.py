"""Encryption at rest for the cloud features (provider API keys, the placeholder vault).

AES-256-GCM from the `cryptography` package, the only dependency outside the standard library, and only needed for
the cloud features. The key comes from PROXY_VAULT_KEY (or LLM_PROXY_VAULT_KEY): any string of 16+ characters
(`openssl rand -base64 32` is a good one). It is stretched with scrypt and a fixed per-install salt stored next to
the data, so the same key always opens the same files.

Without the package or the key, `available()` is False and the cloud stays off (the proxy itself runs fine).
"""
import base64
import hashlib
import os

try:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # type: ignore
except ImportError:  # pragma: no cover - depends on the environment
    AESGCM = None

_MAGIC = b"LLMP1"


def env_key():
    return (os.environ.get("PROXY_VAULT_KEY") or os.environ.get("LLM_PROXY_VAULT_KEY") or "").strip()


def why_unavailable(key=None):
    """None when encryption works, else a sentence saying what is missing."""
    if AESGCM is None:
        return "the Python package 'cryptography' is not installed (pip install cryptography)"
    k = env_key() if key is None else key
    if not k:
        return "PROXY_VAULT_KEY is not set"
    if len(k) < 16:
        return "PROXY_VAULT_KEY is too short (use 16+ characters, e.g. openssl rand -base64 32)"
    return None


def available(key=None):
    return why_unavailable(key) is None


class Box:
    """seal(bytes) -> bytes and open(bytes) -> bytes with one derived key. Raises ValueError on tampering."""

    def __init__(self, data_dir, key=None, salt=None):
        """salt: that of another installation, to open what was sealed there (backup.py); data_dir isn't used then."""
        problem = why_unavailable(key)
        if problem:
            raise RuntimeError(problem)
        self.salt = salt or self._own_salt(data_dir)
        raw = (env_key() if key is None else key).encode()
        derived = hashlib.scrypt(raw, salt=self.salt, n=2 ** 14, r=8, p=1, dklen=32)
        self._aes = AESGCM(derived)
        # A short, non-secret id of the key, so a changed key is noticed instead of failing on every read.
        self.key_id = hashlib.sha256(b"id" + derived).hexdigest()[:12]

    @staticmethod
    def _own_salt(data_dir):
        salt_path = os.path.join(data_dir, "vault.salt")
        os.makedirs(data_dir, exist_ok=True)
        try:
            with open(salt_path, "rb") as f:
                salt = f.read()
        except FileNotFoundError:
            salt = os.urandom(16)
            fd = os.open(salt_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(salt)
        return salt

    def seal(self, plaintext, aad=b""):
        nonce = os.urandom(12)
        return _MAGIC + nonce + self._aes.encrypt(nonce, plaintext, aad or None)

    def open(self, blob, aad=b""):
        if not blob.startswith(_MAGIC):
            raise ValueError("not a sealed value")
        nonce, ct = blob[len(_MAGIC):len(_MAGIC) + 12], blob[len(_MAGIC) + 12:]
        try:
            return self._aes.decrypt(nonce, ct, aad or None)
        except Exception as e:  # cryptography raises InvalidTag
            raise ValueError("cannot decrypt (wrong PROXY_VAULT_KEY, or the data was changed)") from e

    def seal_text(self, text, aad=b""):
        return base64.b64encode(self.seal(text.encode(), aad)).decode()

    def open_text(self, token, aad=b""):
        return self.open(base64.b64decode(token), aad).decode()
