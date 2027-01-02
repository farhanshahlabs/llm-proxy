"""The one way to a model machine, for the check whether it is there and for the requests.

An address that begins with https:// is only ever spoken to encrypted. The machine has to prove who it is before the first
byte of a request goes out, headers and key included: with a certificate that this computer trusts for that name, or with the very
certificate whose fingerprint the admin trusted on the dashboard. A certificate that is neither is never accepted silently."""
import hashlib
import hmac
import http.client
import re
import socket
import ssl
from urllib.parse import urlparse


class NotTrusted(OSError):
    """The machine couldn't prove who it is, and was sent nothing. fingerprint: of the certificate it showed, or None."""

    def __init__(self, message, fingerprint=None, changed=False):
        super().__init__(message)
        self.fingerprint, self.changed = fingerprint, changed


def clean_fingerprint(text):
    """64 hexadecimal digits in small letters, from any usual way to write a SHA-256 fingerprint. Raises ValueError."""
    t = str(text or "").strip()
    t = re.sub(r"^sha-?256(?:\s+fingerprint)?\s*[=:]\s*", "", t, flags=re.I)
    t = re.sub(r"[\s:]", "", t).lower()
    if not re.fullmatch(r"[0-9a-f]{64}", t):
        raise ValueError("A fingerprint is SHA-256, 64 hexadecimal digits (with or without colons).")
    return t


def shown(fingerprint):
    """As openssl and browsers write it: AB:CD:..."""
    return ":".join(fingerprint[i:i + 2] for i in range(0, len(fingerprint), 2)).upper()


def is_https(url):
    return urlparse(url or "").scheme == "https"


def _of(sock):
    return hashlib.sha256(sock.getpeercert(binary_form=True) or b"").hexdigest()


def _open_context():
    """Encrypts but checks nothing: only for looking at a certificate, and for comparing it with a known fingerprint."""
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    return ctx


def _look(host, port, timeout):
    """The fingerprint of the certificate that is there now. Nothing is sent but the greeting."""
    conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=_open_context())
    try:
        conn.connect()
        return _of(conn.sock)
    except OSError:
        return None
    finally:
        conn.close()


def connect(machine, timeout, look=False):
    """An open connection to a machine ({"url", "tls_fingerprint"}), ready for one request. Raises OSError; NotTrusted if it is
    there but may not be used. look: find out the fingerprint of a certificate that isn't trusted, to show it to the admin."""
    u = urlparse(machine["url"])
    try:
        port = u.port or (443 if u.scheme == "https" else 80)
    except ValueError as e:
        raise OSError(f"the address is wrong: {e}") from None
    if u.scheme != "https":
        conn = http.client.HTTPConnection(u.hostname, port, timeout=timeout)
    else:
        known = machine.get("tls_fingerprint")
        conn = http.client.HTTPSConnection(u.hostname, port, timeout=timeout, context=_open_context() if known else ssl.create_default_context())
    conn.auto_open = 0               # a lost connection is not opened again behind our back: it would be one that nobody checked
    try:
        conn.connect()
        if u.scheme == "https" and known:
            now = _of(conn.sock)
            if not hmac.compare_digest(now, str(known)):
                raise NotTrusted("its certificate has changed and is not the one you trusted; nothing was sent", now, changed=True)
    except ssl.SSLCertVerificationError as e:
        conn.close()
        why = (getattr(e, "verify_message", "") or "not valid").rstrip(".")
        raise NotTrusted(f"its certificate is not trusted ({why}); nothing was sent",
                         _look(u.hostname, port, timeout) if look else None) from None
    except (socket.timeout, ssl.SSLEOFError):    # it didn't answer, or hung up: as with any other machine
        conn.close()
        raise
    except ssl.SSLError as e:
        conn.close()
        why = (getattr(e, "reason", None) or "no secure connection").replace("_", " ").lower()
        raise NotTrusted(f"there is no https at this address ({why}); nothing was sent") from None
    except BaseException:
        conn.close()
        raise
    conn.line = conn.sock            # stays known when http.client lets go of it after the headers, so it can still be cut
    return conn
