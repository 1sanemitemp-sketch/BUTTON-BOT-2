"""
Storage: SQLite (fast, local) + optional MongoDB backup + Fernet-encrypted bot tokens.

Tables:
  users  - one row per Telegram user who uses the manager bot (status, name)
  bots   - one row per bot a user added: token + every setting of that bot
  admins - admins who claimed the role by pasting the manager bot's token
  posts  - recently copied posts (needed for Edit Sync)

When MONGO_URL is set, every change to users, bots and admins is also saved to MongoDB in the
background, and on startup the data is restored from it. So the data survives redeploys even
without a Railway Volume.
"""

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
MAX_CHANNELS = 5  # max source channels and max destination channels per bot
try:
    MAX_BOTS = max(1, int(os.getenv("MAX_BOTS", "5")))  # max bots one user can add
except ValueError:
    MAX_BOTS = 5
KEEP_ROWS = 300  # tracked posts kept per bot (for Edit Sync)
KEEP_SECONDS = 3 * 24 * 3600

UPDATABLE = {
    "keywords",
    "button_style",
    "bot_username",
    "button_text",
    "enabled",
    "sources",
    "dests",
    "edit_sync",
    "only_posts",
}

USER_COLS = "user_id, status, tg_name, tg_username, created_at"

# Columns that older versions kept in `users` (one bot per user). They are moved into `bots`.
LEGACY_COLS = (
    ("token_enc", "TEXT"),
    ("token_hash", "TEXT"),
    ("bot_username", "TEXT"),
    ("source_id", "INTEGER"),
    ("source_title", "TEXT"),
    ("dest_id", "INTEGER"),
    ("dest_title", "TEXT"),
    ("button_text", "TEXT"),
    ("button_style", "TEXT"),
    ("keywords", "TEXT"),
    ("enabled", "INTEGER NOT NULL DEFAULT 0"),
    ("sources", "TEXT"),
    ("dests", "TEXT"),
    ("edit_sync", "INTEGER NOT NULL DEFAULT 0"),
    ("only_posts", "INTEGER NOT NULL DEFAULT 0"),
)

# ------------------------------------------------------- MongoDB backup --- #

_mongo = None  # dict of collections when MongoDB is used
_dirty_users: Set[int] = set()
_dirty_bots: Set[int] = set()
_dirty_admins: Set[int] = set()
_flush_event = threading.Event()
_flusher_started = False


def _mark_user(user_id: int) -> None:
    """Call while holding _lock, after changing a user row."""
    if _mongo is not None:
        _dirty_users.add(user_id)
        _flush_event.set()


def _mark_bot(bot_id: int) -> None:
    if _mongo is not None:
        _dirty_bots.add(bot_id)
        _flush_event.set()


def _mark_admin(user_id: int) -> None:
    if _mongo is not None:
        _dirty_admins.add(user_id)
        _flush_event.set()


def flush() -> None:
    """Writes pending changes to MongoDB. Safe to call at any time."""
    if _mongo is None:
        return
    from pymongo import DeleteOne, ReplaceOne

    with _lock:
        uids, bids, aids = set(_dirty_users), set(_dirty_bots), set(_dirty_admins)
        _dirty_users.clear()
        _dirty_bots.clear()
        _dirty_admins.clear()
        user_rows, bot_rows, gone = [], [], []
        for uid in uids:
            r = _conn.execute(f"SELECT {USER_COLS} FROM users WHERE user_id = ?", (uid,)).fetchone()
            if r:
                user_rows.append(dict(r))
        for bid in bids:
            r = _conn.execute("SELECT * FROM bots WHERE bot_id = ?", (bid,)).fetchone()
            if r:
                bot_rows.append(dict(r))
            else:
                gone.append(bid)
    try:
        if user_rows:
            _mongo["users"].bulk_write(
                [ReplaceOne({"_id": r["user_id"]}, {**r, "_id": r["user_id"]}, upsert=True) for r in user_rows],
                ordered=False,
            )
        ops = [ReplaceOne({"_id": r["bot_id"]}, {**r, "_id": r["bot_id"]}, upsert=True) for r in bot_rows]
        ops += [DeleteOne({"_id": b}) for b in gone]
        if ops:
            _mongo["bots"].bulk_write(ops, ordered=False)
        if aids:
            _mongo["admins"].bulk_write(
                [ReplaceOne({"_id": a}, {"_id": a}, upsert=True) for a in aids], ordered=False
            )
    except Exception as e:  # network problem: try again on the next round
        log.warning("MongoDB save failed (will retry): %s", e)
        with _lock:
            _dirty_users.update(uids)
            _dirty_bots.update(bids)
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


def _restore_rows(table: str, docs, id_col: str, cols: Set[str]) -> Set[int]:
    seen = set()
    for doc in docs:
        row = {k: v for k, v in doc.items() if k in cols}
        row[id_col] = doc.get("_id")
        seen.add(row[id_col])
        names = ", ".join(row)
        try:
            _conn.execute(
                f"INSERT OR REPLACE INTO {table} ({names}) VALUES ({', '.join('?' * len(row))})",
                tuple(row.values()),
            )
        except sqlite3.Error as e:
            log.warning("Could not restore %s %s from MongoDB: %s", table, row[id_col], e)
    return seen


def _mongo_setup() -> None:
    """Connects to MongoDB, merges its data into the local database, then migrates old data."""
    global _mongo, _flusher_started
    url = os.getenv("MONGO_URL", "").strip()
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
    users, bots, admins = mdb["users"], mdb["bots"], mdb["admins"]

    with _lock:
        ucols = {r["name"] for r in _conn.execute("PRAGMA table_info(users)")}
        bcols = {r["name"] for r in _conn.execute("PRAGMA table_info(bots)")}
        # 1) restore everything that MongoDB has
        users_in_mongo = _restore_rows("users", users.find({}), "user_id", ucols)
        bots_in_mongo = _restore_rows("bots", bots.find({}), "bot_id", bcols)
        for doc in admins.find({}):
            _conn.execute("INSERT OR IGNORE INTO admins (user_id) VALUES (?)", (doc["_id"],))
        _conn.commit()
        # 2) move data of older versions (one bot per user) into the bots table
        migrated_users = _migrate_users_to_bots()
        _conn.commit()
        # 3) whatever exists only locally goes to MongoDB
        local_users = [dict(r) for r in _conn.execute(f"SELECT {USER_COLS} FROM users")]
        local_bots = [dict(r) for r in _conn.execute("SELECT * FROM bots")]
        local_admins = [r["user_id"] for r in _conn.execute("SELECT user_id FROM admins")]
    new_users = [
        r for r in local_users if r["user_id"] not in users_in_mongo or r["user_id"] in migrated_users
    ]
    new_bots = [r for r in local_bots if r["bot_id"] not in bots_in_mongo]
    if new_users:
        users.bulk_write(
            [ReplaceOne({"_id": r["user_id"]}, {**r, "_id": r["user_id"]}, upsert=True) for r in new_users],
            ordered=False,
        )
    if new_bots:
        bots.bulk_write(
            [ReplaceOne({"_id": r["bot_id"]}, {**r, "_id": r["bot_id"]}, upsert=True) for r in new_bots],
            ordered=False,
        )
    if local_admins:
        admins.bulk_write(
            [ReplaceOne({"_id": a}, {"_id": a}, upsert=True) for a in local_admins], ordered=False
        )
    _mongo = {"users": users, "bots": bots, "admins": admins}
    log.info(
        "MongoDB connected: %d user(s) and %d bot(s) restored. Data is saved there.",
        len(users_in_mongo), len(bots_in_mongo),
    )
    if not _flusher_started:
        _flusher_started = True
        threading.Thread(target=_flusher, daemon=True).start()
        atexit.register(flush)


# ------------------------------------------------------------------ init --- #


def init() -> None:
    global _conn, _fernet, _mongo
    _mongo = None

    key = os.getenv("ENCRYPTION_KEY", "").strip()
    if not key:
        # Without ENCRYPTION_KEY, derive the key from the manager BOT_TOKEN,
        # so BOT_TOKEN is the only secret needed on the host.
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
            status       TEXT NOT NULL DEFAULT 'approved',
            tg_name      TEXT,
            tg_username  TEXT,
            created_at   TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    # Columns of older versions (one bot per user), needed to move that data into `bots`
    have = {r["name"] for r in _conn.execute("PRAGMA table_info(users)")}
    for name, ddl in LEGACY_COLS:
        if name not in have:
            _conn.execute(f"ALTER TABLE users ADD COLUMN {name} {ddl}")
    _conn.execute("UPDATE users SET status = 'approved' WHERE status = 'pending'")
    _conn.execute("UPDATE users SET status = 'banned' WHERE status = 'rejected'")

    _conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bots (
            bot_id       INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id      INTEGER NOT NULL,
            token_enc    TEXT NOT NULL,
            token_hash   TEXT NOT NULL UNIQUE,
            bot_username TEXT,
            sources      TEXT,
            dests        TEXT,
            button_text  TEXT,
            button_style TEXT,
            keywords     TEXT,
            enabled      INTEGER NOT NULL DEFAULT 0,
            edit_sync    INTEGER NOT NULL DEFAULT 0,
            only_posts   INTEGER NOT NULL DEFAULT 0,
            created_at   TEXT DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    _conn.execute("CREATE INDEX IF NOT EXISTS idx_bots_user ON bots (user_id)")
    _conn.execute("CREATE TABLE IF NOT EXISTS admins (user_id INTEGER PRIMARY KEY)")

    # Copied posts (Edit Sync). Short-lived data: an older layout is simply recreated.
    pcols = {r["name"] for r in _conn.execute("PRAGMA table_info(posts)")}
    if pcols and "bot_id" not in pcols:
        _conn.execute("DROP TABLE posts")
    _conn.execute(
        """
        CREATE TABLE IF NOT EXISTS posts (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            bot_id      INTEGER NOT NULL,
            source_chat INTEGER NOT NULL,
            source_msg  INTEGER NOT NULL,
            dest_chat   INTEGER NOT NULL,
            dest_msg    INTEGER NOT NULL,
            snippet     TEXT,
            created_at  INTEGER NOT NULL
        )
        """
    )
    _conn.execute("CREATE INDEX IF NOT EXISTS idx_posts_src ON posts (bot_id, source_chat, source_msg)")
    _conn.commit()

    if os.getenv("MONGO_URL", "").strip():
        _mongo_setup()  # also migrates old data
    else:
        with _lock:
            _migrate_users_to_bots()
            _conn.commit()


def _migrate_users_to_bots() -> Set[int]:
    """Older versions kept ONE bot per user inside `users`. Moves it into `bots`.

    Safe to run repeatedly (the token hash is unique). Call while holding _lock.
    Returns the ids of the users that were migrated."""
    migrated = set()
    rows = _conn.execute("SELECT * FROM users WHERE token_enc IS NOT NULL").fetchall()
    for r in rows:
        h = r["token_hash"]
        if not h:
            try:
                h = _hash(_fernet.decrypt(r["token_enc"].encode()).decode())
            except Exception:
                log.error("Could not migrate the bot of user %s (token cannot be decrypted)", r["user_id"])
                continue  # leave the old data untouched
        sources, dests = r["sources"], r["dests"]
        if not sources and r["source_id"]:
            sources = json.dumps([{"id": r["source_id"], "title": r["source_title"]}])
        if not dests and r["dest_id"]:
            dests = json.dumps([{"id": r["dest_id"], "title": r["dest_title"]}])
        _conn.execute(
            "INSERT OR IGNORE INTO bots (user_id, token_enc, token_hash, bot_username, sources, dests, "
            "button_text, button_style, keywords, enabled, edit_sync, only_posts) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                r["user_id"], r["token_enc"], h, r["bot_username"], sources, dests,
                r["button_text"], r["button_style"], r["keywords"], r["enabled"], r["edit_sync"],
                r["only_posts"],
            ),
        )
        _conn.execute(
            "UPDATE users SET token_enc = NULL, token_hash = NULL, bot_username = NULL, "
            "source_id = NULL, source_title = NULL, dest_id = NULL, dest_title = NULL, "
            "sources = NULL, dests = NULL, button_text = NULL, button_style = NULL, keywords = NULL, "
            "enabled = 0, edit_sync = 0, only_posts = 0 WHERE user_id = ?",
            (r["user_id"],),
        )
        migrated.add(r["user_id"])
    if migrated:
        log.info("Moved the bots of %d user(s) to the new bots table", len(migrated))
    return migrated


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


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
        changed = created
        if not created and (name is not None or username is not None):
            cur = _conn.execute(
                "UPDATE users SET tg_name = ?, tg_username = ? WHERE user_id = ? "
                "AND (tg_name IS NOT ? OR tg_username IS NOT ?)",
                (name, username, user_id, name, username),
            )
            changed = cur.rowcount == 1
        _conn.commit()
        if changed:
            _mark_user(user_id)
    return created


def get_user(user_id: int) -> Optional[Dict]:
    with _lock:
        row = _conn.execute(
            f"SELECT {USER_COLS} FROM users WHERE user_id = ?", (user_id,)
        ).fetchone()
    return dict(row) if row else None


def get_status(user_id: int) -> Optional[str]:
    with _lock:
        row = _conn.execute("SELECT status FROM users WHERE user_id = ?", (user_id,)).fetchone()
    return row["status"] if row else None


def set_status(user_id: int, status: str) -> None:
    if status not in STATUSES:
        raise ValueError(f"Invalid status: {status}")
    with _lock:
        _conn.execute("UPDATE users SET status = ? WHERE user_id = ?", (status, user_id))
        _conn.commit()
        _mark_user(user_id)


def count_users() -> int:
    with _lock:
        return _conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]


def count_by_status() -> Dict[str, int]:
    out = {s: 0 for s in STATUSES}
    with _lock:
        for r in _conn.execute("SELECT status, COUNT(*) AS n FROM users GROUP BY status"):
            if r["status"] in out:
                out[r["status"]] = r["n"]
    return out


def list_users(status: Optional[str], limit: int, offset: int) -> List[Dict]:
    """status=None lists every user."""
    where, args = ("WHERE status = ? ", [status]) if status else ("", [])
    with _lock:
        rows = _conn.execute(
            f"SELECT {USER_COLS} FROM users {where}"
            "ORDER BY created_at DESC, user_id DESC LIMIT ? OFFSET ?",
            (*args, limit, offset),
        ).fetchall()
    return [dict(r) for r in rows]


# ----------------------------------------------------------------- bots --- #


def _bot_dict(row: sqlite3.Row, with_token: bool) -> Dict:
    d = dict(row)
    token = None
    if with_token:
        try:
            token = _fernet.decrypt(d["token_enc"].encode()).decode()
        except Exception:
            log.error("Could not decrypt the token of bot %s (was ENCRYPTION_KEY or BOT_TOKEN changed?)", d.get("bot_id"))
    d["token"] = token
    d.pop("token_enc", None)
    d.pop("token_hash", None)
    for k in ("sources", "dests"):
        try:
            d[k] = json.loads(d.get(k) or "[]")
        except ValueError:
            d[k] = []
    for k in ("enabled", "edit_sync", "only_posts"):
        d[k] = bool(d.get(k))
    return d


_BOT_SELECT = (
    "SELECT b.*, u.status AS owner_status, u.tg_name AS owner_name, u.tg_username AS owner_username "
    "FROM bots b JOIN users u ON u.user_id = b.user_id "
)


def add_bot(user_id: int, token: str, username: Optional[str]) -> Optional[int]:
    """Adds a bot. Returns its id, or None if this token is already used by another bot."""
    h = _hash(token)
    enc = _fernet.encrypt(token.encode()).decode()
    with _lock:
        cur = _conn.execute(
            "INSERT OR IGNORE INTO bots (user_id, token_enc, token_hash, bot_username) VALUES (?, ?, ?, ?)",
            (user_id, enc, h, username),
        )
        if cur.rowcount != 1:
            return None
        bot_id = cur.lastrowid
        _conn.commit()
        _mark_bot(bot_id)
    return bot_id


def get_bot(bot_id: int) -> Optional[Dict]:
    """One bot with its decrypted token, settings and the owner's status."""
    with _lock:
        row = _conn.execute(_BOT_SELECT + "WHERE b.bot_id = ?", (bot_id,)).fetchone()
    return _bot_dict(row, with_token=True) if row else None


def bots_of(user_id: int) -> List[Dict]:
    """All bots of a user (without tokens), oldest first."""
    with _lock:
        rows = _conn.execute(
            _BOT_SELECT + "WHERE b.user_id = ? ORDER BY b.bot_id", (user_id,)
        ).fetchall()
    return [_bot_dict(r, with_token=False) for r in rows]


def count_bots(user_id: Optional[int] = None) -> int:
    with _lock:
        if user_id is None:
            return _conn.execute("SELECT COUNT(*) FROM bots").fetchone()[0]
        return _conn.execute("SELECT COUNT(*) FROM bots WHERE user_id = ?", (user_id,)).fetchone()[0]


def update_bot(bot_id: int, **fields) -> None:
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
        _conn.execute(f"UPDATE bots SET {cols} WHERE bot_id = ?", (*fields.values(), bot_id))
        _conn.commit()
        _mark_bot(bot_id)


def delete_bot(bot_id: int) -> None:
    with _lock:
        _conn.execute("DELETE FROM bots WHERE bot_id = ?", (bot_id,))
        _conn.execute("DELETE FROM posts WHERE bot_id = ?", (bot_id,))
        _conn.commit()
        _mark_bot(bot_id)  # flush sees the row is gone and removes it from MongoDB too


def enabled_bot_ids() -> List[int]:
    """Bots of active users with a complete setup that were started."""
    with _lock:
        rows = _conn.execute(
            """
            SELECT b.bot_id FROM bots b JOIN users u ON u.user_id = b.user_id
            WHERE b.enabled = 1 AND u.status = 'approved'
              AND b.sources IS NOT NULL AND b.sources != '[]'
              AND b.dests IS NOT NULL AND b.dests != '[]'
            """
        ).fetchall()
    return [r["bot_id"] for r in rows]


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
    bot_id: int, source_chat: int, source_msg: int, dest_chat: int, dest_msg: int, snippet: str
) -> None:
    """Remembers which destination message was created from which source message (for Edit Sync)."""
    now = int(time.time())
    with _lock:
        _conn.execute(
            "INSERT INTO posts (bot_id, source_chat, source_msg, dest_chat, dest_msg, snippet, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (bot_id, source_chat, source_msg, dest_chat, dest_msg, (snippet or "")[:200], now),
        )
        _conn.execute(
            "DELETE FROM posts WHERE bot_id = ? AND (created_at < ? OR id NOT IN "
            "(SELECT id FROM posts WHERE bot_id = ? ORDER BY id DESC LIMIT ?))",
            (bot_id, now - KEEP_SECONDS, bot_id, KEEP_ROWS),
        )
        _conn.commit()


def posts_for_source(bot_id: int, source_chat: int, source_msg: int) -> List[Dict]:
    with _lock:
        rows = _conn.execute(
            "SELECT dest_chat, dest_msg, snippet FROM posts "
            "WHERE bot_id = ? AND source_chat = ? AND source_msg = ?",
            (bot_id, source_chat, source_msg),
        ).fetchall()
    return [dict(r) for r in rows]
