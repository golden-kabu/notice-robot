"""
FriendGuard Configuration & Password/Session Crypto Helpers.
Zero third-party dependencies (Pure Python 3.8+ Standard Library).
"""

import base64
import datetime
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("BOT_DATA_DIR") or (BASE_DIR / "data"))
ENV_PATH = Path(os.environ.get("BOT_ENV_FILE") or (BASE_DIR / ".env"))
DB_PATH = DATA_DIR / "friend_monitor.db"
SECRET_FILE = DATA_DIR / ".session_secret"

DEFAULTS = {
    "HOST": "0.0.0.0",
    "PORT": "8082",
    "ADMIN_USERNAME": "admin",
    "ADMIN_PASSWORD": "",
    "ADMIN_PASSWORD_HASH": "",
    "AGENT_TOKEN": "",
    "NODE_ID": "DMIT-LAX-ProTiny",
    "NODE_IP": "179.253.229.194",
    "LANDING_NOTE": "LA ISP (Gemini App / Muse App 专线)",
    "RATE_LIMIT_TEXT": "~32 Mbps",
    "TZ_OFFSET": "8",
    "PUBLIC_URL": "",
}


def safe_compare(a: str, b: str) -> bool:
    return hmac.compare_digest(str(a).encode("utf-8"), str(b).encode("utf-8"))


def hash_password(password: str, iterations: int = 120_000) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations, dklen=32)
    return f"pbkdf2_sha256${iterations}${salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        parts = str(stored_hash).split("$")
        if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
            return False
        iters = int(parts[1])
        salt = parts[2]
        expected = parts[3]
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), iters, dklen=32).hex()
        return safe_compare(dk, expected)
    except Exception:
        return False


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode((s + pad).encode("ascii"))


class FriendConfig:
    def __init__(self, env_path: Path = ENV_PATH, data_dir: Path = DATA_DIR):
        self.env_path = env_path
        self.data_dir = data_dir
        self.secret_file = data_dir / ".session_secret"
        self._lock = threading.RLock()
        self._values: dict[str, str] = dict(DEFAULTS)
        self._session_secret: bytes = b""
        self.reload()

    def _ensure_session_secret(self):
        self.data_dir.mkdir(parents=True, exist_ok=True)
        if not self.secret_file.exists():
            sec = secrets.token_bytes(32)
            self.secret_file.write_bytes(sec)
            try:
                os.chmod(self.secret_file, 0o600)
            except Exception:
                pass
            self._session_secret = sec
        else:
            raw = self.secret_file.read_bytes()
            self._session_secret = raw if len(raw) >= 32 else hashlib.sha256(raw).digest()

    def reload(self):
        with self._lock:
            self._ensure_session_secret()
            vals = dict(DEFAULTS)
            if self.env_path.exists():
                for line in self.env_path.read_text(encoding="utf-8").splitlines():
                    s = line.strip()
                    if not s or s.startswith("#") or "=" not in s:
                        continue
                    k, v = s.split("=", 1)
                    k = k.strip()
                    v = v.strip().strip('"').strip("'")
                    if k in vals:
                        vals[k] = v

            # Environment variables override .env (useful for tests / containers)
            for k in list(vals.keys()):
                ev = os.environ.get(f"FG_{k}")
                if ev is None and k in ("HOST", "PORT", "ADMIN_USERNAME", "ADMIN_PASSWORD", "ADMIN_PASSWORD_HASH", "AGENT_TOKEN", "TZ_OFFSET", "PUBLIC_URL", "NODE_ID", "NODE_IP"):
                    ev = os.environ.get(k)
                if ev is not None and ev != "":
                    vals[k] = ev

            dirty = False
            # Auto-generate strong 48-char random X-Agent-Token if missing
            if not vals["AGENT_TOKEN"] or len(vals["AGENT_TOKEN"]) < 32:
                vals["AGENT_TOKEN"] = secrets.token_hex(24)
                dirty = True

            # Upgrade plaintext ADMIN_PASSWORD into strong PBKDF2 hash
            if vals["ADMIN_PASSWORD"] and not vals["ADMIN_PASSWORD_HASH"]:
                vals["ADMIN_PASSWORD_HASH"] = hash_password(vals["ADMIN_PASSWORD"])
                vals["ADMIN_PASSWORD"] = ""
                dirty = True
            elif not vals["ADMIN_PASSWORD_HASH"]:
                # Generate secure initial password if neither was set
                init_pwd = secrets.token_urlsafe(12)
                vals["ADMIN_PASSWORD_HASH"] = hash_password(init_pwd)
                vals["ADMIN_PASSWORD"] = ""
                # Write one-time initial credential note into data dir (0600)
                note = self.data_dir / ".initial_admin_password"
                try:
                    note.write_text(f"username={vals['ADMIN_USERNAME']}\npassword={init_pwd}\n", encoding="utf-8")
                    os.chmod(note, 0o600)
                except Exception:
                    pass
                dirty = True

            self._values = vals
            if dirty:
                self._save_locked()

    def _save_locked(self):
        self.env_path.parent.mkdir(parents=True, exist_ok=True)
        lines = [
            "# FriendGuard Configuration (auto-managed, chmod 0600)",
            f"HOST={self._values['HOST']}",
            f"PORT={self._values['PORT']}",
            f"ADMIN_USERNAME={self._values['ADMIN_USERNAME']}",
            f"ADMIN_PASSWORD_HASH={self._values['ADMIN_PASSWORD_HASH']}",
            f"AGENT_TOKEN={self._values['AGENT_TOKEN']}",
            f"NODE_ID={self._values['NODE_ID']}",
            f"NODE_IP={self._values['NODE_IP']}",
            f"LANDING_NOTE={self._values['LANDING_NOTE']}",
            f"RATE_LIMIT_TEXT={self._values['RATE_LIMIT_TEXT']}",
            f"TZ_OFFSET={self._values['TZ_OFFSET']}",
            f"PUBLIC_URL={self._values['PUBLIC_URL']}",
            "",
        ]
        self.env_path.write_text("\n".join(lines), encoding="utf-8")
        try:
            os.chmod(self.env_path, 0o600)
        except Exception:
            pass

    def get(self, key: str, default: str = "") -> str:
        with self._lock:
            return self._values.get(key, default)

    def update(self, updates: dict):
        with self._lock:
            for k, v in updates.items():
                if k in DEFAULTS and v is not None:
                    self._values[k] = str(v)
            self._save_locked()

    def set_admin_password(self, new_password: str, new_username: Optional[str] = None):
        with self._lock:
            if new_username:
                self._values["ADMIN_USERNAME"] = new_username.strip()
            self._values["ADMIN_PASSWORD_HASH"] = hash_password(new_password)
            self._values["ADMIN_PASSWORD"] = ""
            # Rotate session secret to invalidate all old cookies!
            sec = secrets.token_bytes(32)
            self.secret_file.write_bytes(sec)
            try:
                os.chmod(self.secret_file, 0o600)
            except Exception:
                pass
            self._session_secret = sec
            self._save_locked()

    def rotate_agent_token(self) -> str:
        with self._lock:
            tok = secrets.token_hex(24)
            self._values["AGENT_TOKEN"] = tok
            self._save_locked()
            return tok

    def check_credentials(self, username: str, password: str) -> bool:
        with self._lock:
            u_ok = safe_compare(username.strip(), self._values["ADMIN_USERNAME"])
            p_hash = self._values["ADMIN_PASSWORD_HASH"]
            if p_hash and verify_password(password, p_hash):
                return u_ok
            return False

    def create_session_jwt(self, username: str, ttl_seconds: int = 7 * 86400) -> str:
        with self._lock:
            now = int(time.time())
            header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
            payload = _b64url_encode(
                json.dumps({"sub": username, "iat": now, "exp": now + ttl_seconds}, separators=(",", ":")).encode(
                    "utf-8"
                )
            )
            signing_input = f"{header}.{payload}".encode("ascii")
            sig = _b64url_encode(hmac.new(self._session_secret, signing_input, hashlib.sha256).digest())
            return f"{header}.{payload}.{sig}"

    def verify_session_jwt(self, token: str) -> Optional[dict]:
        if not token or token.count(".") != 2:
            return None
        with self._lock:
            try:
                h_b64, p_b64, sig_b64 = token.split(".")
                signing_input = f"{h_b64}.{p_b64}".encode("ascii")
                expected_sig = _b64url_encode(hmac.new(self._session_secret, signing_input, hashlib.sha256).digest())
                if not safe_compare(sig_b64, expected_sig):
                    return None
                payload = json.loads(_b64url_decode(p_b64).decode("utf-8"))
                if int(payload.get("exp") or 0) < int(time.time()):
                    return None
                if not safe_compare(payload.get("sub", ""), self._values["ADMIN_USERNAME"]):
                    return None
                return payload
            except Exception:
                return None

    def get_tz_offset_hours(self) -> float:
        raw = self.get("TZ_OFFSET", "8").strip().lower()
        if raw in ("", "auto"):
            local_offset = datetime.datetime.now().astimezone().utcoffset()
            return round(local_offset.total_seconds() / 3600, 2) if local_offset else 8.0
        try:
            return max(-12.0, min(14.0, float(raw)))
        except ValueError:
            return 8.0

    def get_timezone(self) -> datetime.timezone:
        return datetime.timezone(datetime.timedelta(hours=self.get_tz_offset_hours()))


class LoginGuard:
    """Per-IP brute-force protection: 5 failures -> 15 min lock."""

    MAX_ATTEMPTS = 5
    LOCK_SECONDS = 15 * 60

    def __init__(self):
        self._lock = threading.RLock()
        self._records: dict[str, dict] = {}

    def check_locked(self, ip: str) -> int:
        with self._lock:
            rec = self._records.get(ip)
            if not rec:
                return 0
            rem = int(rec.get("locked_until", 0) - time.time())
            if rem <= 0:
                if rec.get("locked_until", 0) > 0:
                    self._records.pop(ip, None)
                return 0
            return rem

    def record_failure(self, ip: str) -> tuple[int, int]:
        with self._lock:
            rec = self._records.setdefault(ip, {"fails": 0, "locked_until": 0})
            rec["fails"] += 1
            if rec["fails"] >= self.MAX_ATTEMPTS:
                rec["locked_until"] = time.time() + self.LOCK_SECONDS
                return 0, self.LOCK_SECONDS
            return self.MAX_ATTEMPTS - rec["fails"], 0

    def record_success(self, ip: str):
        with self._lock:
            self._records.pop(ip, None)


fg_config = FriendConfig()
fg_login_guard = LoginGuard()
