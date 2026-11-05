"""SQLite storage + bot token encryption (Fernet)."""

import base64
import hashlib
import logging
import os
import sqlite3
import threading
from typing import Dict, List, Optional

from cryptography.fernet import Fernet

log = logging.getLogger("db")

_lock = threading.Lock()
_conn: Optional[sqlite3.Connection] = None
_fernet: Optional[Fernet] = None

UPDATABLE = {
    "keywords",
    "button_style",
    "bot_username",
    "source_id",
    "source_title",
    "dest_id",
    "dest_title",
    "button_text",
    "enabled",
}


def init() -> None:
    global _conn, _fernet

    key = os.getenv("ENCRYPTION_KEY", "").strip()
    if not key:
        # ENCRYPTION_KEY na dile manager BOT_TOKEN theke key banay,
        # tai Railway te shudhu BOT_TOKEN dilei hoy.
        seed = os.getenv("BOT_TOKEN", "").strip()
        if not seed:
            raise SystemExit("BOT_TOKEN set kora nai.")
        key = base64.urlsafe_b64encode(
            hashlib.sha256(b"autopost-bot-v1:" + seed.encode()).digest()
        ).decode()
    try:
        _fernet = Fernet(key.encode())
    except Exception:
        raise SystemExit("ENCRYPTION_KEY thik na. Ota muche dao ba notun key banao.")

    # DB path: DB_PATH > Railway Volume > local data/ folder
    path = os.getenv("DB_PATH", "").strip()
    if not path:
        vol = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
        path = os.path.join(vol, "bot.db") if vol else "data/bot.db"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if not os.getenv("RAILWAY_VOLUME_MOUNT_PATH") and os.getenv("RAILWAY_ENVIRONMENT"):
        log.warning("Railway Volume nei: redeploy e sob user data muche jabe!")
    log.info("Database: %s", path)

    _conn = sqlite3.connect(path, check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _conn.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            user_id      INTEGER PRIMARY KEY,
            token_enc    TEXT,
            token_hash   TEXT UNIQUE,
            bot_username TEXT,
            source_id    INTEGER,
            source_title TEXT,
            dest_id      INTEGER,
            dest_title   TEXT,
            button_text  TEXT,
            button_style TEXT,
            keywords     TEXT,
            enabled      INTEGER NOT NULL DEFAULT 0,
            created_at   TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    # purono DB te notun column na thakle add koro
    cols = {r["name"] for r in _conn.execute("PRAGMA table_info(users)")}
    for name in ("button_style", "keywords"):
        if name not in cols:
            _conn.execute(f"ALTER TABLE users ADD COLUMN {name} TEXT")
    _conn.commit()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _to_dict(row: Optional[sqlite3.Row]) -> Optional[Dict]:
    if row is None:
        return None
    d = dict(row)
    enc = d.pop("token_enc", None)
    d.pop("token_hash", None)
    token = None
    if enc:
        try:
            token = _fernet.decrypt(enc.encode()).decode()
        except Exception:
            token = None  # key change hole decrypt hobe na
    d["token"] = token
    return d


def ensure_user(user_id: int) -> None:
    with _lock:
        _conn.execute("INSERT OR IGNORE INTO users (user_id) VALUES (?)", (user_id,))
        _conn.commit()


def get_user(user_id: int) -> Optional[Dict]:
    with _lock:
        row = _conn.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
    return _to_dict(row)


def update(user_id: int, **fields) -> None:
    if not fields:
        return
    bad = set(fields) - UPDATABLE
    if bad:
        raise ValueError(f"Invalid fields: {bad}")
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _lock:
        _conn.execute(
            f"UPDATE users SET {cols} WHERE user_id = ?",
            (*fields.values(), user_id),
        )
        _conn.commit()


def set_token(user_id: int, token: str, username: Optional[str]) -> bool:
    """False dey jodi ei token onno user already use kore."""
    h = _hash(token)
    enc = _fernet.encrypt(token.encode()).decode()
    with _lock:
        other = _conn.execute(
            "SELECT user_id FROM users WHERE token_hash = ? AND user_id != ?",
            (h, user_id),
        ).fetchone()
        if other:
            return False
        _conn.execute(
            "UPDATE users SET token_enc = ?, token_hash = ?, bot_username = ? WHERE user_id = ?",
            (enc, h, username, user_id),
        )
        _conn.commit()
    return True


def delete_user(user_id: int) -> None:
    with _lock:
        _conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
        _conn.commit()


def enabled_user_ids() -> List[int]:
    with _lock:
        rows = _conn.execute(
            """
            SELECT user_id FROM users
            WHERE enabled = 1 AND token_enc IS NOT NULL
              AND source_id IS NOT NULL AND dest_id IS NOT NULL
            """
        ).fetchall()
    return [r["user_id"] for r in rows]


def count_users() -> int:
    with _lock:
        return _conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
