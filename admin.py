"""
Admin panel: approve, reject and mute users.

How to become an admin:
  - list your Telegram user ID in the ADMIN_IDS env variable (optional), or
  - send /admin to the manager bot and paste the manager bot's token
    (only the owner knows it).
"""

import hmac
import html
import logging
import os
from typing import Dict, Optional, Set

from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup as Markup
from telegram import Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

import db

log = logging.getLogger("admin")

PAGE_SIZE = 8
HTML = ParseMode.HTML

TITLES = {
    "pending": "⏳ Pending",
    "approved": "✅ Approved",
    "rejected": "❌ Rejected",
    "muted": "🔇 Muted",
}

# status -> buttons to show (label, new status)
ACTIONS = {
    "pending": [("✅ Approve", "approved"), ("❌ Reject", "rejected")],
    "approved": [("🔇 Mute", "muted"), ("❌ Reject", "rejected")],
    "muted": [("🔊 Unmute", "approved"), ("❌ Reject", "rejected")],
    "rejected": [("✅ Approve", "approved")],
}


# ------------------------------------------------------------- helpers --- #


def _env_admins() -> Set[int]:
    out = set()
    for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(","):
        if x.isdigit():
            out.add(int(x))
    return out


def admin_ids() -> Set[int]:
    return _env_admins() | db.admin_ids()


def is_admin(user_id: int) -> bool:
    return user_id in admin_ids()


def _name(u: Dict) -> str:
    return (u.get("tg_name") or "").strip() or f"User {u['user_id']}"


def _link(u: Dict) -> str:
    """Tapping the name opens the user's profile (tg://user?id=...)."""
    return f'<a href="tg://user?id={u["user_id"]}">{html.escape(_name(u))}</a>'


def _label(u: Dict) -> str:
    s = _name(u)
    if u.get("tg_username"):
        s += f" @{u['tg_username']}"
    return s[:40]


def _basic(u: Dict) -> str:
    lines = [f"👤 {_link(u)}", f"🆔 <code>{u['user_id']}</code>"]
    lines.append(
        f"🔗 @{html.escape(u['tg_username'])}" if u.get("tg_username") else "🔗 no username"
    )
    return "\n".join(lines)


def _running(context: ContextTypes.DEFAULT_TYPE, uid: int) -> bool:
    w = context.application.bot_data.get("workers")
    return bool(w and w.is_running(uid))


# --------------------------------------------------------------- render --- #


def render_home():
    c = db.count_by_status()
    total = sum(c.values())
    text = f"🛡 <b>Admin Panel</b>\n\nTotal users: {total}"
    rows = [
        [
            Btn(f"{TITLES['pending']} ({c['pending']})", callback_data="adm:l:pending:0"),
            Btn(f"{TITLES['approved']} ({c['approved']})", callback_data="adm:l:approved:0"),
        ],
        [
            Btn(f"{TITLES['rejected']} ({c['rejected']})", callback_data="adm:l:rejected:0"),
            Btn(f"{TITLES['muted']} ({c['muted']})", callback_data="adm:l:muted:0"),
        ],
        [Btn("« Settings", callback_data="menu")],
    ]
    return text, Markup(rows)


def render_list(status: str, page: int):
    users = db.list_users(status, PAGE_SIZE + 1, page * PAGE_SIZE)
    has_next = len(users) > PAGE_SIZE
    users = users[:PAGE_SIZE]

    if users:
        text = f"{TITLES[status]} users (page {page + 1})\n\nTap a user to see details:"
    else:
        text = f"{TITLES[status]}: no users."

    rows = [[Btn(_label(u), callback_data=f"adm:u:{u['user_id']}")] for u in users]
    nav = []
    if page > 0:
        nav.append(Btn("« Prev", callback_data=f"adm:l:{status}:{page - 1}"))
    if has_next:
        nav.append(Btn("Next »", callback_data=f"adm:l:{status}:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([Btn("« Admin Panel", callback_data="adm:home")])
    return text, Markup(rows)


def render_user(context: ContextTypes.DEFAULT_TYPE, uid: int):
    u = db.get_user(uid)
    if not u:
        return "User not found.", Markup([[Btn("« Admin Panel", callback_data="adm:home")]])

    status = u["status"]
    lines = [
        _basic(u),
        f"📌 Status: {TITLES[status]}",
        f"🤖 Bot: {'@' + html.escape(u['bot_username']) if u.get('bot_username') else 'not set'}",
        f"📥 Source: {html.escape(u['source_title'] or '') or (u['source_id'] or 'not set')}",
        f"📤 Dest: {html.escape(u['dest_title'] or '') or (u['dest_id'] or 'not set')}",
        f"▶️ Running: {'yes' if _running(context, uid) else 'no'}",
        f"🕒 Joined: {u.get('created_at') or '?'} UTC",
    ]
    rows = [
        [Btn(label, callback_data=f"adm:s:{uid}:{new}") for label, new in ACTIONS[status]],
        [
            Btn(f"« {TITLES[status]} list", callback_data=f"adm:l:{status}:0"),
            Btn("« Panel", callback_data="adm:home"),
        ],
    ]
    return "\n".join(lines), Markup(rows)


async def _edit(q, text: str, markup: Markup) -> None:
    try:
        await q.edit_message_text(
            text, reply_markup=markup, parse_mode=HTML, disable_web_page_preview=True
        )
    except BadRequest as e:
        if "not modified" not in (e.message or "").lower():
            raise


# -------------------------------------------------------------- actions --- #


async def apply_status(context: ContextTypes.DEFAULT_TYPE, uid: int, new: str) -> None:
    old = db.get_status(uid)
    if old is None or old == new:
        return
    db.set_status(uid, new)

    workers = context.application.bot_data.get("workers")
    if workers:
        if new != "approved":
            await workers.stop(uid)
        else:
            cfg = db.get_user(uid)
            if cfg and cfg["enabled"] and cfg["token"] and cfg["source_id"] and cfg["dest_id"]:
                await workers.start(uid)

    # Muting and unmuting are silent; approving and rejecting notify the user
    text: Optional[str] = None
    if new == "approved" and old in ("pending", "rejected"):
        text = "✅ Your request was approved! Send /start to begin setting up."
    elif new == "rejected":
        text = "❌ Your request was rejected."
    if text:
        try:
            await context.bot.send_message(uid, text)
        except TelegramError:
            pass  # the user may have blocked the bot


async def notify_new_user(bot, uid: int, name: Optional[str], username: Optional[str]) -> None:
    u = {"user_id": uid, "tg_name": name, "tg_username": username}
    text = "🆕 <b>New user request</b>\n\n" + _basic(u)
    markup = Markup(
        [
            [
                Btn("✅ Approve", callback_data=f"adm:s:{uid}:approved"),
                Btn("❌ Reject", callback_data=f"adm:s:{uid}:rejected"),
            ],
            [Btn("👤 Details", callback_data=f"adm:u:{uid}")],
        ]
    )
    for aid in admin_ids():
        try:
            await bot.send_message(aid, text, parse_mode=HTML, reply_markup=markup)
        except TelegramError:
            log.warning("Could not notify admin %s (have they started the bot?)", aid)


# ------------------------------------------------------------- handlers --- #


async def cmd_admin(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    uid = update.effective_user.id
    if is_admin(uid):
        text, markup = render_home()
        await update.message.reply_text(text, reply_markup=markup, parse_mode=HTML)
        return
    context.user_data["awaiting"] = "claim"
    await update.message.reply_text(
        "🛡 To become an admin, paste this manager bot's token (the one from BotFather). "
        "I will delete the message right away.\n\nSend /cancel to go back."
    )


async def handle_claim(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Pasting the manager bot's token makes the sender an admin."""
    msg = update.message
    user = update.effective_user
    text = (msg.text or "").strip()
    context.user_data.pop("awaiting", None)
    try:
        await msg.delete()
    except TelegramError:
        pass

    expected = os.getenv("BOT_TOKEN", "").strip()
    if not expected or not hmac.compare_digest(text.encode(), expected.encode()):
        await context.bot.send_message(update.effective_chat.id, "❌ The token does not match.")
        return

    name = " ".join(p for p in (user.first_name, user.last_name) if p) or None
    db.ensure_user(user.id, name, user.username)
    db.add_admin(user.id)
    db.set_status(user.id, "approved")

    panel, markup = render_home()
    await context.bot.send_message(
        update.effective_chat.id,
        "✅ You are now an admin.\n\n" + panel,
        reply_markup=markup,
        parse_mode=HTML,
    )


async def on_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not is_admin(q.from_user.id):
        await q.answer("You are not an admin.", show_alert=True)
        return

    parts = q.data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    try:
        if action == "home":
            await q.answer()
            await _edit(q, *render_home())

        elif action == "l":  # adm:l:<status>:<page>
            status, page = parts[2], int(parts[3])
            if status not in db.STATUSES:
                await q.answer()
                return
            await q.answer()
            await _edit(q, *render_list(status, max(page, 0)))

        elif action == "u":  # adm:u:<uid>
            await q.answer()
            await _edit(q, *render_user(context, int(parts[2])))

        elif action == "s":  # adm:s:<uid>:<new status>
            uid, new = int(parts[2]), parts[3]
            if new not in db.STATUSES:
                await q.answer()
                return
            if is_admin(uid) and new != "approved":
                await q.answer("An admin cannot be rejected or muted.", show_alert=True)
                return
            await apply_status(context, uid, new)
            await q.answer("Done ✅")
            await _edit(q, *render_user(context, uid))

        else:
            await q.answer()
    except (ValueError, IndexError):
        await q.answer()
