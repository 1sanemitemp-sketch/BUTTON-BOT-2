"""SQLite storage + bot token encryption (Fernet)."""

import atexit
import base64
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from typing import Dict, List, Optional, Set

from cryptography.fernet import Fernet

log = logging.getLogger("db")

_lock = threading.Lock()
_conn: Optional[sqlite3.Connection] = None
_fernet: Optional[Fernet] = None

STATUSES = ("approved", "muted", "banned")  # approved = active
MAX_CHANNELS = 5  # max source channels and max destination channels per user
KEEP_ROWS = 300  # tracked posts kept per user (for Edit Sync)
KEEP_SECONDS = 3 * 24 * 3600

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
    "sources",
    "dests",
    "edit_sync",
    "only_posts",
}

# Columns safe to show in lists (no token data)
PUBLIC_COLS = (
    "user_id, tg_name, tg_username, status, bot_username, "
    "source_title, dest_title, enabled, created_at"
)


# ------------------------------------------------------- MongoDB backup --- #
# SQLite stays the fast working database. When MONGO_URL is set, every change to users and
# admins is also saved to MongoDB (in the background), and on startup the data is restored
# from MongoDB. So the data survives redeploys even without a Railway Volume.

_mongo_users = None
_mongo_admins = None
_dirty_users: Set[int] = set()
_dirty_admins: Set[int] = set()
_flush_event = threading.Event()
_flusher_started = False


def _mark_user(user_id: int) -> None:
    """Call while holding _lock, after changing a user row."""
    if _mongo_users is not None:
        _dirty_users.add(user_id)
        _flush_event.set()


def _mark_admin(user_id: int) -> None:
    if _mongo_users is not None:
        _dirty_admins.add(user_id)
        _flush_event.set()


def flush() -> None:
    """Writes pending changes to MongoDB. Safe to call at any time."""
    if _mongo_users is None:
        return
    from pymongo import ReplaceOne

    with _lock:
        uids, aids = set(_dirty_users), set(_dirty_admins)
        _dirty_users.clear()
        _dirty_admins.clear()
        rows = []
        for uid in uids:
            r = _conn.execute("SELECT * FROM users WHERE user_id = ?", (uid,)).fetchone()
            if r:
                rows.append(dict(r))
    try:
        if rows:
            _mongo_users.bulk_write(
                [ReplaceOne({"_id": r["user_id"]}, {**r, "_id": r["user_id"]}, upsert=True) for r in rows],
                ordered=False,
            )
        if aids:
            _mongo_admins.bulk_write(
                [ReplaceOne({"_id": a}, {"_id": a}, upsert=True) for a in aids], ordered=False
            )
    except Exception as e:  # network problem: try again on the next round
        log.warning("MongoDB save failed (will retry): %s", e)
        with _lock:
            _dirty_users.update(uids)
            _dirty_admins.update(aids)


def _flusher() -> None:
    while True:
        _flush_event.wait(timeout=30)  # also wakes up every 30 s to retry failed saves
        _flush_event.clear()
        time.sleep(0.5)  # let a burst of changes collect into one save
        try:
            flush()
        except Exception:
            log.exception("MongoDB flush error")


def _mongo_setup() -> None:
    """Connects to MongoDB (if MONGO_URL is set) and merges its data into the local database."""
    global _mongo_users, _mongo_admins, _flusher_started
    url = os.getenv("MONGO_URL", "").strip()
    if not url:
        return
    try:
        from pymongo import MongoClient, ReplaceOne
    except ImportError:
        raise SystemExit("MONGO_URL is set but pymongo is not installed (see requirements.txt).")
    try:
        client = MongoClient(url, serverSelectionTimeoutMS=15000)
        client.admin.command("ping")
        name = os.getenv("MONGO_DB", "").strip()
        mdb = client[name] if name else client.get_default_database(default="autopost_bot")
    except Exception as e:
        raise SystemExit(
            f"Could not connect to MongoDB ({type(e).__name__}). Check MONGO_URL: the password, "
            f"and that Network Access allows the connection. Details: {e}"
        )
    users, admins = mdb["users"], mdb["admins"]

    with _lock:
        cols = {r["name"] for r in _conn.execute("PRAGMA table_info(users)")}
        # 1) restore everything that MongoDB has
        in_mongo = set()
        for doc in users.find({}):
            uid = doc.get("_id")
            row = {k: v for k, v in doc.items() if k in cols}
            row["user_id"] = uid
            in_mongo.add(uid)
            names = ", ".join(row)
            try:
                _conn.execute(
                    f"INSERT OR REPLACE INTO users ({names}) VALUES ({', '.join('?' * len(row))})",
                    tuple(row.values()),
                )
            except sqlite3.Error as e:
                log.warning("Could not restore user %s from MongoDB: %s", uid, e)
        for doc in admins.find({}):
            _conn.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (doc["_id"],))
        _conn.commit()
        # 2) users that exist only locally (e.g. from before MongoDB was added) go to MongoDB
        local = [dict(r) for r in _conn.execute("SELECT * FROM users")]
        local_admins = [r["user_id"] for r in _conn.execute("SELECT user_id FROM admins")]
    new = [r for r in local if r["user_id"] not in in_mongo]
    if new:
        users.bulk_write(
            [ReplaceOne({"_id": r["user_id"]}, {**r, "_id": r["user_id"]}, upsert=True) for r in new],
            ordered=False,
        )
    if local_admins:
        admins.bulk_write(
            [ReplaceOne({"_id": a}, {"_id": a}, upsert=True) for a in local_admins], ordered=False
        )
    _mongo_users, _mongo_admins = users, admins
    log.info(
        "MongoDB connected: %d user(s) restored, %d uploaded. User data is saved there.",
        len(in_mongo), len(new),
    )
    if not _flusher_started:
        _flusher_started = True
        threading.Thread(target=_flusher, daemon=True).start()
        atexit.register(flush)


def init() -> None:
    global _conn, _fernet

    key = os.getenv("ENCRYPTION_KEY", "").strip()
    if not key:
        # Without ENCRYPTION_KEY, derive the key from the manager BOT_TOKEN,
        # so BOT_TOKEN is the only variable needed on the host.
        seed = os.getenv("BOT_TOKEN", "").strip()
        if not seed:
            raise SystemExit("BOT_TOKEN is not set.")
        key = base64.urlsafe_b64encode(
            hashlib.sha256(b"autopost-bot-v1:" + seed.encode()).digest()
        ).decode()
    try:
        _fernet = Fernet(key.encode())
    except Exception:
        raise SystemExit("ENCRYPTION_KEY is invalid. Remove it or generate a new Fernet key.")

    # DB path: DB_PATH > Railway Volume > local data/ folder
    path = os.getenv("DB_PATH", "").strip()
    if not path:
        vol = os.getenv("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
        path = os.path.join(vol, "bot.db") if vol else "data/bot.db"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if (
        not os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
        and os.getenv("RAILWAY_ENVIRONMENT")
        and not os.getenv("MONGO_URL")
    ):
        log.warning("No Railway Volume and no MONGO_URL: all user data will be lost on redeploy!")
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
            status       TEXT NOT NULL DEFAULT 'approved',
            tg_name      TEXT,
            tg_username  TEXT,
            created_at   TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    _conn.execute("CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY)")

    # Add columns that an older database might be missing
    cols = {r["name"] for r in _conn.execute("PRAGMA table_info(users)")}
    for name, ddl in (
        ("button_style", "TEXT"),
        ("keywords", "TEXT"),
        ("status", "TEXT NOT NULL DEFAULT 'approved'"),
        ("tg_name", "TEXT"),
        ("tg_username", "TEXT"),
        ("sources", "TEXT"),
        ("dests", "TEXT"),
        ("edit_sync", "INTEGER NOT NULL DEFAULT 0"),
        ("only_posts", "INTEGER NOT NULL DEFAULT 0"),
    ):
        if name not in cols:
            _conn.execute(f"ALTER TABLE users ADD COLUMN {name} {ddl}")
    # Older versions had a single source/destination channel: move them into the lists
    for r in _conn.execute(
        "SELECT user_id, source_id, source_title, dest_id, dest_title FROM users"
    ).fetchall():
        if r["source_id"]:
            _conn.execute(
                "UPDATE users SET sources = ? WHERE user_id = ? AND sources IS NULL",
                (json.dumps([{"id": r["source_id"], "title": r["source_title"]}]), r["user_id"]),
            )
        if r["dest_id"]:
            _conn.execute(
                "UPDATE users SET dests = ? WHERE user_id = ? AND dests IS NULL",
                (json.dumps([{"id": r["dest_id"], "title": r["dest_title"]}]), r["user_id"]),
            )

    # Posts that were copied (needed for Edit Sync: edits and deletions)
    _conn.execute(
        """
        CREATE TABLE IF NOT EXISTS posts (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id     INTEGER NOT NULL,
            source_chat INTEGER NOT NULL,
            source_msg  INTEGER NOT NULL,
            dest_chat   INTEGER NOT NULL,
            dest_msg    INTEGER NOT NULL,
            snippet     TEXT,
            created_at  INTEGER NOT NULL
        )
        """
    )
    _conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_posts_src ON posts (user_id, source_chat, source_msg)"
    )

    # Older versions had an approval step: everyone is active now, rejected -> banned
    _conn.execute("UPDATE users SET status = 'approved' WHERE status = 'pending'")
    _conn.execute("UPDATE users SET status = 'banned' WHERE status = 'rejected'")
    _conn.commit()

    _mongo_setup()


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
            token = None  # cannot be decrypted if the key changed
    d["token"] = token
    for k in ("sources", "dests"):
        try:
            d[k] = json.loads(d.get(k) or "[]")
        except ValueError:
            d[k] = []
    d["edit_sync"] = bool(d.get("edit_sync"))
    d["only_posts"] = bool(d.get("only_posts"))
    return d


# ---------------------------------------------------------------- users --- #


def ensure_user(
    user_id: int, name: Optional[str] = None, username: Optional[str] = None
) -> bool:
    """Creates the user as active ('approved') if missing. Returns True when newly created."""
    with _lock:
        cur = _conn.execute(
            "INSERT OR IGNORE INTO users (user_id, status, tg_name, tg_username) "
            "VALUES (?, 'approved', ?, ?)",
            (user_id, name, username),
        )
        created = cur.rowcount == 1
        if not created and (name is not None or username is not None):
            _conn.execute(
                "UPDATE users SET tg_name = ?, tg_username = ? WHERE user_id = ?",
                (name, username, user_id),
            )
        _conn.commit()
        _mark_user(user_id)
    return created


def get_user(user_id: int) -> Optional[Dict]:
    with _lock:
        row = _conn.execute(
            "SELECT * FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
    return _to_dict(row)


def get_status(user_id: int) -> Optional[str]:
    with _lock:
        row = _conn.execute(
            "SELECT status FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
    return row["status"] if row else None


def set_status(user_id: int, status: str) -> None:
    if status not in STATUSES:
        raise ValueError(f"Invalid status: {status}")
    with _lock:
        _conn.execute(
            "UPDATE users SET status = ? WHERE user_id = ?", (status, user_id)
        )
        _conn.commit()
        _mark_user(user_id)


def update(user_id: int, **fields) -> None:
    if not fields:
        return
    bad = set(fields) - UPDATABLE
    if bad:
        raise ValueError(f"Invalid fields: {bad}")
    fields = {
        k: (json.dumps(v) if k in ("sources", "dests") and isinstance(v, list) else v)
        for k, v in fields.items()
    }
    cols = ", ".join(f"{k} = ?" for k in fields)
    with _lock:
        _conn.execute(
            f"UPDATE users SET {cols} WHERE user_id = ?",
            (*fields.values(), user_id),
        )
        _conn.commit()
        _mark_user(user_id)


def set_token(user_id: int, token: str, username: Optional[str]) -> bool:
    """Returns False if another user already uses this token."""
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
        _mark_user(user_id)
    return True


def reset_config(user_id: int) -> None:
    """Clears all of the user's settings (token included) but keeps status and name."""
    with _lock:
        _conn.execute(
            """
            UPDATE users SET token_enc = NULL, token_hash = NULL, bot_username = NULL,
                source_id = NULL, source_title = NULL, dest_id = NULL, dest_title = NULL,
                sources = NULL, dests = NULL, edit_sync = 0, only_posts = 0,
                button_text = NULL, button_style = NULL, keywords = NULL, enabled = 0
            WHERE user_id = ?
            """,
            (user_id,),
        )
        _conn.execute("DELETE FROM posts WHERE user_id = ?", (user_id,))
        _conn.commit()
        _mark_user(user_id)


def enabled_user_ids() -> List[int]:
    """Approved users with a complete setup who have pressed Start."""
    with _lock:
        rows = _conn.execute(
            """
            SELECT user_id FROM users
            WHERE enabled = 1 AND status = 'approved' AND token_enc IS NOT NULL
              AND sources IS NOT NULL AND sources != '[]'
              AND dests IS NOT NULL AND dests != '[]'
            """
        ).fetchall()
    return [r["user_id"] for r in rows]


def count_users() -> int:
    with _lock:
        return _conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def count_by_status() -> Dict[str, int]:
    out = {s: 0 for s in STATUSES}
    with _lock:
        for r in _conn.execute("SELECT status, COUNT(*) AS n FROM users GROUP BY status"):
            out[r["status"]] = r["n"]
    return out


def list_users(status: Optional[str], limit: int, offset: int) -> List[Dict]:
    """status=None lists every user."""
    where, args = ("WHERE status = ? ", [status]) if status else ("", [])
    with _lock:
        rows = _conn.execute(
            f"SELECT {PUBLIC_COLS} FROM users {where}"
            "ORDER BY created_at DESC, user_id DESC LIMIT ? OFFSET ?",
            (*args, limit, offset),
        ).fetchall()
    return [dict(r) for r in rows]


# --------------------------------------------------------------- admins --- #


def add_admin(user_id: int) -> None:
    with _lock:
        _conn.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (user_id,))
        _conn.commit()
        _mark_admin(user_id)


def admin_ids() -> Set[int]:
    with _lock:
        return {r["user_id"] for r in _conn.execute("SELECT user_id FROM admins")}


# ---------------------------------------------------------------- posts --- #


def add_post(
    user_id: int, source_chat: int, source_msg: int, dest_chat: int, dest_msg: int, snippet: str
) -> None:
    """Remembers which destination message was created from which source message (for Edit Sync)."""
    now = int(time.time())
    with _lock:
        _conn.execute(
            "INSERT INTO posts (user_id, source_chat, source_msg, dest_chat, dest_msg, snippet, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (user_id, source_chat, source_msg, dest_chat, dest_msg, (snippet or "")[:200], now),
        )
        _conn.execute(
            "DELETE FROM posts WHERE user_id = ? AND (created_at < ? OR id NOT IN "
            "(SELECT id FROM posts WHERE user_id = ? ORDER BY id DESC LIMIT ?))",
            (user_id, now - KEEP_SECONDS, user_id, KEEP_ROWS),
        )
        _conn.commit()


def posts_for_source(user_id: int, source_chat: int, source_msg: int) -> List[Dict]:
    with _lock:
        rows = _conn.execute(
            "SELECT dest_chat, dest_msg, snippet FROM posts "
            "WHERE user_id = ? AND source_chat = ? AND source_msg = ?",
            (user_id, source_chat, source_msg),
        ).fetchall()
    return [dict(r) for r in rows]
