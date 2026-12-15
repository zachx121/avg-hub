"""Zero-dependency Web Push (VAPID RFC 8292 + aes128gcm RFC 8291) for AGY Hub.

Uses Python stdlib + OpenSSL CLI (P-256 keygen/ECDH/ECDSA) + libcrypto ctypes (AES-128-GCM).
Supports IPv6-preferred HTTPS delivery (critical on IPv6-only egress devboxes).
"""

from __future__ import annotations

import base64
import ctypes
import ctypes.util
import hashlib
import hmac
import http.client
import json
import os
import pathlib
import socket
import ssl
import struct
import subprocess
import tempfile
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

VAPID_SUBJECT = "https://devbox.tiktok-row.net"
VAPID_EXP_SECONDS = 12 * 3600
PUSH_TTL_SECONDS = 86400
PUSH_TIMEOUT_SECONDS = 10.0

# P-256 SubjectPublicKeyInfo DER prefix for a 65-byte uncompressed EC point (0x04 || X || Y)
_P256_SPKI_PREFIX = bytes.fromhex(
    "3059301306072a8648ce3d020106082a8648ce3d030107034200"
)

_STORE_LOCK = threading.Lock()
_LIBCRYPTO: Optional[ctypes.CDLL] = None
_LIBCRYPTO_LOCK = threading.Lock()


def b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(s: str) -> bytes:
    s = s.strip()
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode(s + pad)


def _get_libcrypto() -> ctypes.CDLL:
    global _LIBCRYPTO
    if _LIBCRYPTO is not None:
        return _LIBCRYPTO
    with _LIBCRYPTO_LOCK:
        if _LIBCRYPTO is not None:
            return _LIBCRYPTO
        name = ctypes.util.find_library("crypto") or "libcrypto.so.3"
        lib = ctypes.CDLL(name)
        lib.EVP_CIPHER_CTX_new.restype = ctypes.c_void_p
        lib.EVP_CIPHER_CTX_free.argtypes = [ctypes.c_void_p]
        lib.EVP_aes_128_gcm.restype = ctypes.c_void_p
        lib.EVP_EncryptInit_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
        ]
        lib.EVP_EncryptInit_ex.restype = ctypes.c_int
        lib.EVP_EncryptUpdate.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_char_p,
            ctypes.c_int,
        ]
        lib.EVP_EncryptUpdate.restype = ctypes.c_int
        lib.EVP_EncryptFinal_ex.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_int),
        ]
        lib.EVP_EncryptFinal_ex.restype = ctypes.c_int
        lib.EVP_CIPHER_CTX_ctrl.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
        ]
        lib.EVP_CIPHER_CTX_ctrl.restype = ctypes.c_int
        _LIBCRYPTO = lib
        return lib


def aes_128_gcm_encrypt(key: bytes, nonce: bytes, plaintext: bytes) -> bytes:
    """Encrypt plaintext with AES-128-GCM (12-byte nonce, no AAD), returning ciphertext || 16-byte tag."""
    if len(key) != 16:
        raise ValueError("AES-128-GCM key must be 16 bytes")
    if len(nonce) != 12:
        raise ValueError("AES-128-GCM nonce must be 12 bytes")
    lib = _get_libcrypto()
    ctx = lib.EVP_CIPHER_CTX_new()
    if not ctx:
        raise RuntimeError("EVP_CIPHER_CTX_new failed")
    try:
        EVP_CTRL_GCM_SET_IVLEN = 0x9
        EVP_CTRL_GCM_GET_TAG = 0x10
        if lib.EVP_EncryptInit_ex(ctx, lib.EVP_aes_128_gcm(), None, None, None) != 1:
            raise RuntimeError("EVP_EncryptInit_ex cipher failed")
        if lib.EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_SET_IVLEN, len(nonce), None) != 1:
            raise RuntimeError("EVP_CTRL_GCM_SET_IVLEN failed")
        if lib.EVP_EncryptInit_ex(ctx, None, None, key, nonce) != 1:
            raise RuntimeError("EVP_EncryptInit_ex key/iv failed")
        out_buf = ctypes.create_string_buffer(len(plaintext) + 32)
        out_len = ctypes.c_int(0)
        if plaintext:
            if lib.EVP_EncryptUpdate(ctx, out_buf, ctypes.byref(out_len), plaintext, len(plaintext)) != 1:
                raise RuntimeError("EVP_EncryptUpdate failed")
        final_buf = ctypes.create_string_buffer(32)
        final_len = ctypes.c_int(0)
        if lib.EVP_EncryptFinal_ex(ctx, final_buf, ctypes.byref(final_len)) != 1:
            raise RuntimeError("EVP_EncryptFinal_ex failed")
        tag_buf = ctypes.create_string_buffer(16)
        if lib.EVP_CIPHER_CTX_ctrl(ctx, EVP_CTRL_GCM_GET_TAG, 16, tag_buf) != 1:
            raise RuntimeError("EVP_CTRL_GCM_GET_TAG failed")
        return out_buf.raw[: out_len.value] + final_buf.raw[: final_len.value] + tag_buf.raw
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


def _run_openssl(args: List[str], stdin_bytes: Optional[bytes] = None) -> bytes:
    proc = subprocess.run(
        ["openssl", *args],
        input=stdin_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=10,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"openssl {' '.join(args[:3])} failed: {err}")
    return proc.stdout


def generate_p256_keypair() -> Tuple[str, bytes]:
    """Generate a NIST P-256 keypair. Returns (private_pem, public_uncompressed_65b)."""
    priv_pem = _run_openssl(
        ["ecparam", "-name", "prime256v1", "-genkey", "-noout"]
    ).decode("ascii")
    pub_der = _run_openssl(
        ["ec", "-pubout", "-outform", "DER"],
        stdin_bytes=priv_pem.encode("ascii"),
    )
    if not pub_der.startswith(_P256_SPKI_PREFIX) or len(pub_der) != len(_P256_SPKI_PREFIX) + 65:
        raise RuntimeError(f"Unexpected P-256 SPKI DER length: {len(pub_der)}")
    pub_raw = pub_der[len(_P256_SPKI_PREFIX) :]
    if pub_raw[0] != 0x04:
        raise RuntimeError("Expected uncompressed P-256 public key")
    return priv_pem, pub_raw


def _der_sig_to_raw_p256(der: bytes) -> bytes:
    """Convert ASN.1 DER ECDSA signature to 64-byte IEEE P1363 (r || s)."""
    idx = 0
    if len(der) < 8 or der[idx] != 0x30:
        raise ValueError("Invalid DER ECDSA signature")
    idx += 1
    seq_len = der[idx]
    idx += 1
    if seq_len & 0x80:
        n_bytes = seq_len & 0x7F
        idx += n_bytes

    def _read_int() -> bytes:
        nonlocal idx
        if der[idx] != 0x02:
            raise ValueError("Expected ASN.1 INTEGER")
        idx += 1
        length = der[idx]
        idx += 1
        val = der[idx : idx + length]
        idx += length
        # Strip leading sign-padding 0x00 and left-pad to 32 bytes
        val = val.lstrip(b"\x00")
        if len(val) > 32:
            raise ValueError("ECDSA integer > 32 bytes")
        return val.rjust(32, b"\x00")

    r = _read_int()
    s = _read_int()
    return r + s


def ecdsa_sign_es256(priv_pem: str, data: bytes) -> bytes:
    """Sign data with P-256 ECDSA-SHA256, returning 64-byte raw (r || s) signature."""
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as kf:
        kf.write(priv_pem)
        key_path = kf.name
    try:
        os.chmod(key_path, 0o600)
        der_sig = _run_openssl(["dgst", "-sha256", "-sign", key_path], stdin_bytes=data)
        return _der_sig_to_raw_p256(der_sig)
    finally:
        try:
            os.unlink(key_path)
        except OSError:
            pass


def ecdh_derive_p256(priv_pem: str, peer_pub_raw_65b: bytes) -> bytes:
    """Derive 32-byte ECDH shared secret with a 65-byte uncompressed P-256 peer public key."""
    if len(peer_pub_raw_65b) != 65 or peer_pub_raw_65b[0] != 0x04:
        raise ValueError("Peer P-256 public key must be 65-byte uncompressed point")
    peer_spki_der = _P256_SPKI_PREFIX + peer_pub_raw_65b
    peer_pem = (
        "-----BEGIN PUBLIC KEY-----\n"
        + base64.encodebytes(peer_spki_der).decode("ascii")
        + "-----END PUBLIC KEY-----\n"
    )
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as kf, \
         tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as pf:
        kf.write(priv_pem)
        pf.write(peer_pem)
        key_path = kf.name
        peer_path = pf.name
    try:
        os.chmod(key_path, 0o600)
        secret = _run_openssl(
            ["pkeyutl", "-derive", "-inkey", key_path, "-peerkey", peer_path]
        )
        if len(secret) != 32:
            raise RuntimeError(f"Unexpected ECDH secret length: {len(secret)}")
        return secret
    finally:
        for p in (key_path, peer_path):
            try:
                os.unlink(p)
            except OSError:
                pass


def hkdf_extract(salt: bytes, ikm: bytes) -> bytes:
    return hmac.new(salt, ikm, hashlib.sha256).digest()


def hkdf_expand(prk: bytes, info: bytes, length: int) -> bytes:
    if length > 32:
        raise ValueError("Single-block HKDF-Expand supports length <= 32")
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()[:length]


def encrypt_aes128gcm(
    plaintext: bytes,
    ua_pub_65b: bytes,
    auth_secret_16b: bytes,
    *,
    as_priv_pem: Optional[str] = None,
    as_pub_65b: Optional[bytes] = None,
    salt: Optional[bytes] = None,
    record_size: int = 4096,
) -> bytes:
    """Encrypt payload according to RFC 8291 (aes128gcm) + RFC 8188."""
    if as_priv_pem is None or as_pub_65b is None:
        as_priv_pem, as_pub_65b = generate_p256_keypair()
    if salt is None:
        salt = os.urandom(16)
    ecdh_secret = ecdh_derive_p256(as_priv_pem, ua_pub_65b)
    return _encrypt_aes128gcm_with_secret(
        plaintext=plaintext,
        ua_pub_65b=ua_pub_65b,
        as_pub_65b=as_pub_65b,
        auth_secret_16b=auth_secret_16b,
        ecdh_secret_32b=ecdh_secret,
        salt_16b=salt,
        record_size=record_size,
    )


def _encrypt_aes128gcm_with_secret(
    *,
    plaintext: bytes,
    ua_pub_65b: bytes,
    as_pub_65b: bytes,
    auth_secret_16b: bytes,
    ecdh_secret_32b: bytes,
    salt_16b: bytes,
    record_size: int = 4096,
) -> bytes:
    prk_key = hkdf_extract(auth_secret_16b, ecdh_secret_32b)
    key_info = b"WebPush: info\x00" + ua_pub_65b + as_pub_65b
    ikm = hkdf_expand(prk_key, key_info, 32)

    prk = hkdf_extract(salt_16b, ikm)
    cek = hkdf_expand(prk, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = hkdf_expand(prk, b"Content-Encoding: nonce\x00", 12)

    padded = plaintext + b"\x02"
    ciphertext = aes_128_gcm_encrypt(cek, nonce, padded)
    header = salt_16b + struct.pack("!IB", record_size, len(as_pub_65b)) + as_pub_65b
    return header + ciphertext


def build_vapid_auth_header(
    endpoint: str,
    vapid_priv_pem: str,
    vapid_pub_b64url: str,
    subject: str = VAPID_SUBJECT,
    exp_seconds: int = VAPID_EXP_SECONDS,
) -> str:
    """Build RFC 8292 'vapid t=<jwt>, k=<pub>' Authorization header."""
    parsed = urllib.parse.urlsplit(endpoint)
    aud = f"{parsed.scheme}://{parsed.netloc}"
    header = b64url_encode(json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode("utf-8"))
    payload = b64url_encode(
        json.dumps(
            {
                "aud": aud,
                "exp": int(time.time()) + exp_seconds,
                "sub": subject,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = b64url_encode(ecdsa_sign_es256(vapid_priv_pem, signing_input))
    jwt_token = f"{header}.{payload}.{sig}"
    return f"vapid t={jwt_token}, k={vapid_pub_b64url}"


class _IPv6PreferredHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that tries IPv6 addresses first before falling back to IPv4."""

    def connect(self) -> None:
        infos = socket.getaddrinfo(self.host, self.port, 0, socket.SOCK_STREAM)
        # Prefer AF_INET6 first (devboxes often have IPv6-only public egress)
        infos.sort(key=lambda x: 0 if x[0] == socket.AF_INET6 else 1)
        last_err: Optional[Exception] = None
        raw_sock: Optional[socket.socket] = None
        for af, socktype, proto, _, sa in infos:
            s = None
            try:
                s = socket.socket(af, socktype, proto)
                s.settimeout(self.timeout)
                s.connect(sa)
                raw_sock = s
                break
            except OSError as e:
                last_err = e
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass
        if raw_sock is None:
            raise last_err or OSError(f"Cannot connect to {self.host}:{self.port}")
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)


def send_web_push(
    subscription: Dict[str, Any],
    payload: Dict[str, Any],
    vapid_priv_pem: str,
    vapid_pub_b64url: str,
    *,
    ttl: int = PUSH_TTL_SECONDS,
    urgency: str = "high",
    topic: Optional[str] = None,
    timeout: float = PUSH_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Send a single Web Push notification. Returns {ok, status, expired, error, body}."""
    endpoint = str(subscription.get("endpoint") or "").strip()
    keys = subscription.get("keys") or {}
    p256dh_s = str(keys.get("p256dh") or "").strip()
    auth_s = str(keys.get("auth") or "").strip()
    if not endpoint or not p256dh_s or not auth_s:
        return {"ok": False, "status": 0, "expired": True, "error": "invalid_subscription", "body": ""}

    try:
        ua_pub = b64url_decode(p256dh_s)
        auth_secret = b64url_decode(auth_s)
        raw_payload = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        encrypted = encrypt_aes128gcm(raw_payload, ua_pub, auth_secret)
        auth_header = build_vapid_auth_header(endpoint, vapid_priv_pem, vapid_pub_b64url)

        parsed = urllib.parse.urlsplit(endpoint)
        host = parsed.hostname or ""
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query

        headers = {
            "Authorization": auth_header,
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(encrypted)),
            "TTL": str(ttl),
            "Urgency": urgency,
        }
        if topic:
            headers["Topic"] = topic[:32]

        ctx = ssl.create_default_context()
        conn = _IPv6PreferredHTTPSConnection(host, port=port, timeout=timeout, context=ctx)
        try:
            conn.request("POST", path, body=encrypted, headers=headers)
            resp = conn.getresponse()
            resp_body = resp.read(1024).decode("utf-8", errors="replace").strip()
            status = resp.status
        finally:
            conn.close()

        ok = 200 <= status < 300
        expired = status in (404, 410)
        return {
            "ok": ok,
            "status": status,
            "expired": expired,
            "error": "" if ok else f"http_{status}",
            "body": resp_body[:300],
        }
    except Exception as e:
        return {"ok": False, "status": 0, "expired": False, "error": str(e)[:240], "body": ""}


class WebPushStore:
    """Persistent VAPID keypair, push subscriptions, and notification preferences."""

    DEFAULT_CONFIG = {
        "attention_alerts": True,
        "turn_complete_alerts": False,
        "lark_fallback": False,
    }

    def __init__(self, path: pathlib.Path) -> None:
        self.path = path

    def _load_unlocked(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {}
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except Exception:
                data = {}
        changed = False
        vapid = data.get("vapid")
        if not isinstance(vapid, dict) or not vapid.get("private_pem") or not vapid.get("public_b64url"):
            priv_pem, pub_raw = generate_p256_keypair()
            data["vapid"] = {
                "private_pem": priv_pem,
                "public_b64url": b64url_encode(pub_raw),
                "created_at": time.time(),
            }
            changed = True
        if not isinstance(data.get("subscriptions"), list):
            data["subscriptions"] = []
            changed = True
        cfg = data.get("config")
        if not isinstance(cfg, dict):
            data["config"] = dict(self.DEFAULT_CONFIG)
            changed = True
        else:
            for k, v in self.DEFAULT_CONFIG.items():
                if k not in cfg:
                    cfg[k] = v
                    changed = True
        if changed:
            self._save_unlocked(data)
        return data

    def _save_unlocked(self, data: Dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.path)

    def get_public_key(self) -> str:
        with _STORE_LOCK:
            data = self._load_unlocked()
            return str(data["vapid"]["public_b64url"])

    def get_status(self) -> Dict[str, Any]:
        with _STORE_LOCK:
            data = self._load_unlocked()
            subs_out = []
            for s in data["subscriptions"]:
                ep = str(s.get("endpoint") or "")
                subs_out.append({
                    "id": s.get("id") or hashlib.sha256(ep.encode("utf-8")).hexdigest()[:12],
                    "device": s.get("device") or "Unknown Device",
                    "endpoint_host": urllib.parse.urlsplit(ep).hostname or "",
                    "enabled": bool(s.get("enabled", True)),
                    "created_at": s.get("created_at", 0),
                    "last_ok_at": s.get("last_ok_at", 0),
                })
            return {
                "vapid_public_key": data["vapid"]["public_b64url"],
                "config": dict(data["config"]),
                "subscriptions": subs_out,
                "subscription_count": len(subs_out),
            }

    def upsert_subscription(self, subscription: Dict[str, Any], device: str = "") -> Dict[str, Any]:
        endpoint = str(subscription.get("endpoint") or "").strip()
        keys = subscription.get("keys") or {}
        if not endpoint or not keys.get("p256dh") or not keys.get("auth"):
            raise ValueError("Invalid PushSubscription object")
        sub_id = hashlib.sha256(endpoint.encode("utf-8")).hexdigest()[:12]
        now = time.time()
        with _STORE_LOCK:
            data = self._load_unlocked()
            subs: List[Dict[str, Any]] = data["subscriptions"]
            existing = next((s for s in subs if s.get("endpoint") == endpoint), None)
            if existing is not None:
                existing["keys"] = {"p256dh": str(keys["p256dh"]), "auth": str(keys["auth"])}
                if device:
                    existing["device"] = device[:80]
                existing["updated_at"] = now
            else:
                subs.append({
                    "id": sub_id,
                    "endpoint": endpoint,
                    "keys": {"p256dh": str(keys["p256dh"]), "auth": str(keys["auth"])},
                    "device": (device or "Mobile / Browser")[:80],
                    "enabled": True,
                    "created_at": now,
                    "updated_at": now,
                    "last_ok_at": 0,
                })
            self._save_unlocked(data)
        return {"id": sub_id, "endpoint_host": urllib.parse.urlsplit(endpoint).hostname or ""}

    def set_subscription_enabled(self, sub_id: str, enabled: bool) -> bool:
        with _STORE_LOCK:
            data = self._load_unlocked()
            subs: List[Dict[str, Any]] = data["subscriptions"]
            for s in subs:
                ep = str(s.get("endpoint") or "")
                sid = s.get("id") or hashlib.sha256(ep.encode("utf-8")).hexdigest()[:12]
                if sid == sub_id:
                    s["enabled"] = bool(enabled)
                    s["updated_at"] = time.time()
                    self._save_unlocked(data)
                    return True
            return False

    def remove_subscription(self, *, endpoint: str = "", sub_id: str = "") -> bool:
        with _STORE_LOCK:
            data = self._load_unlocked()
            subs: List[Dict[str, Any]] = data["subscriptions"]
            before = len(subs)
            subs[:] = [
                s for s in subs
                if not ((endpoint and s.get("endpoint") == endpoint) or (sub_id and s.get("id") == sub_id))
            ]
            if len(subs) != before:
                self._save_unlocked(data)
                return True
            return False

    def update_config(
        self,
        attention_alerts: Optional[bool] = None,
        turn_complete_alerts: Optional[bool] = None,
        lark_fallback: Optional[bool] = None,
    ) -> Dict[str, Any]:
        with _STORE_LOCK:
            data = self._load_unlocked()
            cfg = data["config"]
            if isinstance(attention_alerts, bool):
                cfg["attention_alerts"] = attention_alerts
            if isinstance(turn_complete_alerts, bool):
                cfg["turn_complete_alerts"] = turn_complete_alerts
            if isinstance(lark_fallback, bool):
                cfg["lark_fallback"] = lark_fallback
            cfg.pop("mode", None)
            self._save_unlocked(data)
            return dict(cfg)

    def get_config(self) -> Dict[str, Any]:
        with _STORE_LOCK:
            data = self._load_unlocked()
            return dict(data["config"])

    def broadcast(
        self,
        title: str,
        body: str,
        *,
        url: str = "./",
        tag: str = "agy-hub",
        conv_id: str = "",
        urgency: str = "high",
        target_endpoint: str = "",
    ) -> Dict[str, Any]:
        """Broadcast a notification to all (or one) registered subscriptions."""
        with _STORE_LOCK:
            data = self._load_unlocked()
            vapid_priv = str(data["vapid"]["private_pem"])
            vapid_pub = str(data["vapid"]["public_b64url"])
            subs = list(data["subscriptions"])

        if target_endpoint:
            subs = [s for s in subs if s.get("endpoint") == target_endpoint]
        else:
            subs = [s for s in subs if s.get("enabled", True)]

        if not subs:
            return {"ok": False, "sent": 0, "total": 0, "error": "no_subscriptions", "results": []}

        payload = {
            "title": (title or "AGY Hub")[:120],
            "body": (body or "")[:240],
            "url": url or "./",
            "tag": (tag or "agy-hub")[:64],
            "conv_id": conv_id,
            "ts": int(time.time() * 1000),
        }

        results: List[Dict[str, Any]] = []
        expired_endpoints: List[str] = []
        ok_endpoints: List[str] = []
        for s in subs:
            r = send_web_push(s, payload, vapid_priv, vapid_pub, urgency=urgency)
            results.append({
                "id": s.get("id", ""),
                "device": s.get("device", ""),
                "host": urllib.parse.urlsplit(str(s.get("endpoint") or "")).hostname or "",
                **r,
            })
            if r["ok"]:
                ok_endpoints.append(str(s.get("endpoint") or ""))
            elif r["expired"]:
                expired_endpoints.append(str(s.get("endpoint") or ""))

        if expired_endpoints or ok_endpoints:
            now = time.time()
            with _STORE_LOCK:
                data = self._load_unlocked()
                cur_subs: List[Dict[str, Any]] = data["subscriptions"]
                if expired_endpoints:
                    cur_subs[:] = [s for s in cur_subs if s.get("endpoint") not in expired_endpoints]
                for s in cur_subs:
                    if s.get("endpoint") in ok_endpoints:
                        s["last_ok_at"] = now
                self._save_unlocked(data)

        sent = len(ok_endpoints)
        return {
            "ok": sent > 0,
            "sent": sent,
            "total": len(subs),
            "pruned": len(expired_endpoints),
            "results": results,
        }
