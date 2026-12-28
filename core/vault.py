"""
TeleMemo Vault — 服务端静态加密文件保险库 + 防爆破登录卫士
零第三方依赖 (Pure Python 3.8+ Standard Library)

安全特性:
1. 静态落盘加密 (Encrypt-then-MAC):
   - 独立 256-bit 主密钥存储于 DATA_DIR/.vault_key (权限 0600)
   - 每个文件使用随机 16 字节 Nonce + SHA-256 CTR 高速流加密 + HMAC-SHA256 完整性校验
   - 磁盘上仅保存随机无语义 UUID 文件名，不泄露原始文件名与扩展名
2. 登录防暴力破解 (LoginGuard):
   - 单 IP 连续 5 次密码错误自动锁定 15 分钟
3. 强会话密钥派生 (PBKDF2-HMAC-SHA256):
   - 结合持久化随机盐值派生高强度会话令牌
"""

import hashlib
import hmac
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Optional

from core.config import DATA_DIR

VAULT_DIR = DATA_DIR / "vault"
VAULT_KEY_FILE = DATA_DIR / ".vault_key"
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB max per file


def _xor_bytes(a: bytes, b: bytes) -> bytes:
    """Fast C-speed byte-buffer XOR via Python arbitrary-precision int."""
    n = len(a)
    return (int.from_bytes(a, "big") ^ int.from_bytes(b[:n], "big")).to_bytes(n, "big")


def _generate_keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    """Deterministic SHA-256 counter-mode keystream."""
    out = bytearray()
    counter = 0
    prefix = enc_key + nonce
    while len(out) < length:
        out.extend(hashlib.sha256(prefix + counter.to_bytes(8, "big")).digest())
        counter += 1
    return bytes(out[:length])


class EncryptedVault:
    MAGIC = b"TMV1"  # 4B magic + 16B nonce + ciphertext + 32B HMAC-SHA256

    def __init__(self, vault_dir: Path = VAULT_DIR, key_file: Path = VAULT_KEY_FILE):
        self.vault_dir = vault_dir
        self.key_file = key_file
        self._lock = threading.RLock()
        self._enc_key: Optional[bytes] = None
        self._mac_key: Optional[bytes] = None
        self._ensure_ready()

    def _ensure_ready(self):
        with self._lock:
            self.vault_dir.mkdir(parents=True, exist_ok=True)
            if not self.key_file.exists():
                master = secrets.token_bytes(32)
                self.key_file.write_bytes(master)
                try:
                    os.chmod(self.key_file, 0o600)
                except Exception:
                    pass
            else:
                master = self.key_file.read_bytes()
                if len(master) < 32:
                    master = hashlib.sha256(master).digest()

            self._enc_key = hashlib.sha256(master + b":enc-v1").digest()
            self._mac_key = hashlib.sha256(master + b":mac-v1").digest()

    def derive_session_token(self, password: str) -> str:
        """Strong PBKDF2-HMAC-SHA256 session token bound to this server's vault salt."""
        if not password:
            return ""
        self._ensure_ready()
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), self._mac_key, 120_000, dklen=32)
        return dk.hex()

    def save_blob(self, raw_bytes: bytes) -> str:
        """Encrypt raw_bytes and store under an opaque UUID filename. Returns storage_name."""
        if len(raw_bytes) > MAX_UPLOAD_BYTES:
            raise ValueError(f"单个文件体积不能超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
        self._ensure_ready()

        nonce = secrets.token_bytes(16)
        # Encrypt in 256KB chunks to keep peak memory low on small VPS
        chunk_size = 256 * 1024
        mac = hmac.new(self._mac_key, self.MAGIC + nonce, hashlib.sha256)
        storage_name = secrets.token_hex(16) + ".bin"
        dest = self.vault_dir / storage_name

        counter = 0
        prefix = self._enc_key + nonce
        with open(dest, "wb") as f:
            f.write(self.MAGIC)
            f.write(nonce)
            offset = 0
            total = len(raw_bytes)
            while offset < total:
                chunk = raw_bytes[offset : offset + chunk_size]
                # Generate keystream for this chunk
                ks = bytearray()
                while len(ks) < len(chunk):
                    ks.extend(hashlib.sha256(prefix + counter.to_bytes(8, "big")).digest())
                    counter += 1
                ct = _xor_bytes(chunk, bytes(ks))
                mac.update(ct)
                f.write(ct)
                offset += chunk_size
            f.write(mac.digest())

        try:
            os.chmod(dest, 0o600)
        except Exception:
            pass
        return storage_name

    def read_blob(self, storage_name: str) -> bytes:
        """Verify MAC integrity and decrypt blob from vault."""
        self._ensure_ready()
        clean = Path(storage_name).name
        src = self.vault_dir / clean
        if not src.exists():
            raise FileNotFoundError("附件文件不存在或已被安全销毁")

        data = src.read_bytes()
        if len(data) < 4 + 16 + 32 or data[:4] != self.MAGIC:
            raise ValueError("附件格式损坏或校验头无效")

        nonce = data[4:20]
        ciphertext = data[20:-32]
        tag = data[-32:]

        expected_tag = hmac.new(self._mac_key, self.MAGIC + nonce + ciphertext, hashlib.sha256).digest()
        if not hmac.compare_digest(tag, expected_tag):
            raise ValueError("附件完整性校验失败（文件可能已被篡改）")

        chunk_size = 256 * 1024
        out = bytearray()
        counter = 0
        prefix = self._enc_key + nonce
        offset = 0
        total = len(ciphertext)
        while offset < total:
            ct = ciphertext[offset : offset + chunk_size]
            ks = bytearray()
            while len(ks) < len(ct):
                ks.extend(hashlib.sha256(prefix + counter.to_bytes(8, "big")).digest())
                counter += 1
            out.extend(_xor_bytes(ct, bytes(ks)))
            offset += chunk_size
        return bytes(out)

    def copy_blob(self, storage_name: str) -> str:
        """Duplicate an encrypted vault blob (e.g. when promoting a Transfer attachment into a Memo)."""
        raw = self.read_blob(storage_name)
        return self.save_blob(raw)

    def delete_blob(self, storage_name: str):
        """Securely unlink encrypted blob file from disk."""
        if not storage_name:
            return
        clean = Path(storage_name).name
        target = self.vault_dir / clean
        try:
            if target.exists():
                target.unlink()
        except Exception:
            pass


class LoginGuard:
    """In-memory per-IP brute-force protection: 5 failures -> 15 min lockout."""

    MAX_ATTEMPTS = 5
    LOCK_SECONDS = 15 * 60

    def __init__(self):
        self._lock = threading.RLock()
        self._records: dict[str, dict] = {}

    def check_locked(self, ip: str) -> int:
        """Returns remaining lock seconds (0 if not locked)."""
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
        """Returns (attempts_left, locked_seconds)."""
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


vault = EncryptedVault()
login_guard = LoginGuard()
