import datetime
import os
import threading
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ["BOT_DATA_DIR"]) if os.environ.get("BOT_DATA_DIR") else (BASE_DIR / "data")
ENV_PATH = Path(os.environ["BOT_ENV_FILE"]) if os.environ.get("BOT_ENV_FILE") else (BASE_DIR / ".env")
DB_PATH = DATA_DIR / "hub.db"


class ConfigManager:
    """Thread-safe configuration loader and saver syncing .env and environment vars."""

    DEFAULTS = {
        "TELEGRAM_BOT_TOKEN": "",
        "TELEGRAM_CHAT_ID": "",
        "HOST": "0.0.0.0",
        "PORT": "8080",
        "WEB_PASSWORD": "",
        "TZ_OFFSET": "auto",
        "TELEGRAM_PROXY": "",
    }

    def __init__(self, env_path: Path = ENV_PATH):
        self.env_path = env_path
        self._lock = threading.RLock()
        self._values = dict(self.DEFAULTS)
        self.reload()

    def reload(self):
        with self._lock:
            values = dict(self.DEFAULTS)
            if self.env_path.exists():
                try:
                    for raw_line in self.env_path.read_text(encoding="utf-8").splitlines():
                        line = raw_line.strip()
                        if not line or line.startswith("#") or "=" not in line:
                            continue
                        key, val = line.split("=", 1)
                        key = key.strip()
                        val = val.strip()
                        if len(val) >= 2 and ((val[0] == val[-1] == '"') or (val[0] == val[-1] == "'")):
                            val = val[1:-1]
                        if key in values:
                            values[key] = val
                except Exception:
                    pass

            # Environment variables override .env if explicitly set in process env
            for key in self.DEFAULTS:
                env_val = os.environ.get(key)
                if env_val is not None and env_val != "":
                    values[key] = env_val

            self._values = values

    def get(self, key: str, default: str = "") -> str:
        with self._lock:
            return self._values.get(key, default)

    def get_all(self) -> dict:
        with self._lock:
            return dict(self._values)

    def update(self, updates: dict):
        """Update runtime settings and persist to .env file."""
        with self._lock:
            for k, v in updates.items():
                if k in self.DEFAULTS and v is not None:
                    self._values[k] = str(v).strip()

            lines = [
                "# Telegram 机器人配置",
                f"TELEGRAM_BOT_TOKEN={self._values['TELEGRAM_BOT_TOKEN']}",
                f"TELEGRAM_CHAT_ID={self._values['TELEGRAM_CHAT_ID']}",
                "",
                "# 网页服务端口与监听地址",
                f"HOST={self._values['HOST']}",
                f"PORT={self._values['PORT']}",
                "",
                "# 可选：网页访问密码（留空则免密直接打开）",
                f"WEB_PASSWORD={self._values['WEB_PASSWORD']}",
                "",
                "# 时区偏移（auto 表示自动跟随当前环境时区，也可填数字如 8 表示 UTC+8）",
                f"TZ_OFFSET={self._values['TZ_OFFSET']}",
                "",
                "# 可选：访问 Telegram 代理地址（如 http://127.0.0.1:7890）",
                f"TELEGRAM_PROXY={self._values['TELEGRAM_PROXY']}",
                "",
            ]
            try:
                self.env_path.write_text("\n".join(lines), encoding="utf-8")
            except Exception:
                # In read-only container mounts, keep in-memory update active
                pass

    def get_tz_offset_hours(self) -> float:
        raw = self.get("TZ_OFFSET", "auto").strip().lower()
        if raw and raw != "auto":
            try:
                val = float(raw)
                if -14 <= val <= 14:
                    return val
            except ValueError:
                pass
        # Detect local machine UTC offset
        local_offset = datetime.datetime.now().astimezone().utcoffset()
        if local_offset is not None:
            return round(local_offset.total_seconds() / 3600.0, 2)
        return 8.0

    def get_timezone(self) -> datetime.timezone:
        hours = self.get_tz_offset_hours()
        return datetime.timezone(datetime.timedelta(hours=hours))


config = ConfigManager()
