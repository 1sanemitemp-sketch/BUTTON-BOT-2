"""
Admin panel: see every user, check their settings, mute or ban them.

How to become an admin:
  - set your Telegram user ID in the OWNER_ID env variable (recommended; several IDs can be
    separated by commas), or
  - send /admin to the manager bot and paste the manager bot's token
    (only the owner knows it).

Admin commands:
  /panel          open the admin panel (/admin works too, it is just not in the command menu)
  /user <id>      open one user directly by Telegram ID
  /stats          user counts and running bots
"""

import hmac
import html
import logging
import os
from typing import Dict, Optional, Set

from telegram import InlineKeyboardButton as Btn
from telegram import InlineKeyboardMarkup as Markup
from telegram import BotCommand, BotCommandScopeChat, BotCommandScopeDefault, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

import db
from fmt import chan_block

log = logging.getLogger("admin")

PAGE_SIZE = 8
HTML = ParseMode.HTML

TITLES = {
    "all": "👥 All users",
    "approved": "✅ Active",
    "muted": "🔇 Muted",
    "banned": "🚫 Banned",
}
ICONS = {"approved": "✅", "muted": "🔇", "banned": "🚫"}
STYLE_NAMES = {None: "Default", "success": "Green", "primary": "Blue", "danger": "Red"}

# status -> buttons to show (label, new status)
ACTIONS = {
    "approved": [("🔇 Mute", "muted"), ("🚫 Ban", "banned")],
    "muted": [("🔊 Unmute", "approved"), ("🚫 Ban", "banned")],
    "banned": [("♻️ Unban", "approved")],
}


USER_COMMANDS = [
    BotCommand("start", "Open the menu"),
    BotCommand("help", "How to set up"),
    BotCommand("cancel", "Cancel the current step"),
]
ADMIN_COMMANDS = [
    BotCommand("start", "Open the menu"),
    BotCommand("panel", "Open the admin panel"),
    BotCommand("stats", "User counts and running bots"),
    BotCommand("user", "Open one user by Telegram ID"),
    BotCommand("help", "How to set up"),
    BotCommand("cancel", "Cancel the current step"),
]


# ------------------------------------------------------------- helpers --- #


def _env_admins() -> Set[int]:
    out = set()
    # OWNER_ID is the setting; ADMIN_IDS (older name) still works
    raw = os.getenv("OWNER_ID", "").strip() or os.getenv("ADMIN_IDS", "")
    for x in raw.replace(" ", "").split(","):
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


def _label(u: Dict, with_icon: bool) -> str:
    s = _name(u)
    if u.get("tg_username"):
        s += f" @{u['tg_username']}"
    if with_icon:
        s = ICONS.get(u.get("status"), "") + " " + s
    return s[:40]


def _workers(context: ContextTypes.DEFAULT_TYPE):
    return context.application.bot_data.get("workers")


def _is_running(context: ContextTypes.DEFAULT_TYPE, bot_id: int) -> bool:
    w = _workers(context)
    return bool(w and w.is_running(bot_id))


# --------------------------------------------------------------- render --- #


def render_home():
    c = db.count_by_status()
    total = sum(c.values())
    text = f"🛡 <b>Admin Panel</b>\n\nTotal users: {total}"
    rows = [
        [Btn(f"{TITLES['all']} ({total})", callback_data="adm:l:all:0")],
        [
            Btn(f"{TITLES['approved']} ({c['approved']})", callback_data="adm:l:approved:0"),
            Btn(f"{TITLES['muted']} ({c['muted']})", callback_data="adm:l:muted:0"),
            Btn(f"{TITLES['banned']} ({c['banned']})", callback_data="adm:l:banned:0"),
        ],
        [Btn("« Settings", callback_data="menu")],
    ]
    return text, Markup(rows)


def render_list(status: str, page: int):
    users = db.list_users(None if status == "all" else status, PAGE_SIZE + 1, page * PAGE_SIZE)
    has_next = len(users) > PAGE_SIZE
    users = users[:PAGE_SIZE]

    if users:
        text = f"{TITLES[status]} (page {page + 1})\n\nTap a user to see details and settings:"
    else:
        text = f"{TITLES[status]}: no users."

    rows = [
        [Btn(_label(u, status == "all"), callback_data=f"adm:u:{u['user_id']}")] for u in users
    ]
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
    bots = db.bots_of(uid)
    running = sum(1 for b in bots if _is_running(context, b["bot_id"]))
    username = f"@{html.escape(u['tg_username'])}" if u.get("tg_username") else "no username"

    lines = [
        f"👤 {_link(u)}",
        f"🆔 <code>{u['user_id']}</code>",
        f"🔗 {username}",
        f"📌 Status: {TITLES.get(status, status)}",
        f"🤖 Bots: {len(bots)} ({running} running)",
        f"🕒 Joined: {u.get('created_at') or '?'} UTC",
    ]
    if bots:
        lines.append("\nTap a bot to see its settings:")
    rows = [[Btn(label, callback_data=f"adm:s:{uid}:{new}") for label, new in ACTIONS[status]]]
    for b in bots:
        icon = "🟢" if _is_running(context, b["bot_id"]) else "🔴"
        name = f"@{b['bot_username']}" if b.get("bot_username") else f"bot {b['bot_id']}"
        rows.append([Btn(f"{icon} {name}", callback_data=f"adm:b:{b['bot_id']}")])
    if running:
        rows.append([Btn("⏹ Stop all their bots", callback_data=f"adm:xa:{uid}")])
    rows.append(
        [
            Btn("🔄 Refresh", callback_data=f"adm:u:{uid}"),
            Btn(f"« {TITLES[status]}", callback_data=f"adm:l:{status}:0"),
            Btn("« Panel", callback_data="adm:home"),
        ]
    )
    return "\n".join(lines), Markup(rows)


def render_bot(context: ContextTypes.DEFAULT_TYPE, bot_id: int):
    b = db.get_bot(bot_id)
    if not b:
        return "Bot not found.", Markup([[Btn("« Admin Panel", callback_data="adm:home")]])

    running = _is_running(context, bot_id)
    owner = {"user_id": b["user_id"], "tg_name": b.get("owner_name")}
    style = STYLE_NAMES.get(b.get("button_style"), "Default")
    lines = [
        f"🤖 {'@' + html.escape(b['bot_username']) if b.get('bot_username') else 'Bot ' + str(bot_id)}",
        f"👤 Owner: {_link(owner)} (<code>{b['user_id']}</code>)",
        f"▶️ Running: {'yes' if running else 'no'}",
        "",
        f"📥 Sources ({len(b['sources'])}):{chan_block(b['sources'])}",
        f"📤 Destinations ({len(b['dests'])}):{chan_block(b['dests'])}",
        f"🔘 Button: {html.escape(b.get('button_text') or 'Click to Watch')} ({style})",
        f"🔎 Keywords: {html.escape(b.get('keywords') or 'none (every post is copied)')}",
        f"🔄 Edit Sync: {'ON' if b['edit_sync'] else 'OFF'}",
        f"📰 Only Posts: {'ON' if b['only_posts'] else 'OFF'}",
    ]
    rows = []
    if running:
        rows.append([Btn("⏹ Stop this bot", callback_data=f"adm:x:{bot_id}")])
    rows.append(
        [
            Btn("🔄 Refresh", callback_data=f"adm:b:{bot_id}"),
            Btn("« User", callback_data=f"adm:u:{b['user_id']}"),
            Btn("« Panel", callback_data="adm:home"),
        ]
    )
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

    workers = _workers(context)
    if workers:
        if new != "approved":
            await workers.stop_user(uid)  # muted or banned: all their bots stop
        else:
            await workers.start_user(uid)  # unmuted or unbanned: their bots resume

    # Muting and unmuting are silent; banning and unbanning notify the user
    text: Optional[str] = None
    if new == "banned":
        text = "🚫 You have been banned from using this bot."
    elif new == "approved" and old == "banned":
        text = "✅ Your access was restored. Send /start to continue."
    if text:
        try:
            await context.bot.send_message(uid, text)
        except TelegramError:
            pass  # the user may have blocked the bot


async def set_admin_commands(bot, uid: int) -> None:
    """Shows the admin commands in the Telegram command menu of this admin only."""
    try:
        await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(uid))
    except TelegramError as e:
        log.warning("Could not set admin commands for %s: %s", uid, e)


async def setup_commands(bot) -> None:
    """Sets the command menu automatically, no need to use BotFather."""
    try:
        await bot.set_my_commands(USER_COMMANDS, scope=BotCommandScopeDefault())
    except TelegramError as e:
        log.warning("Could not set the default commands: %s", e)
    for uid in admin_ids():
        await set_admin_commands(bot, uid)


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


async def cmd_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/user <telegram id>: open one user directly (admins only)."""
    if not is_admin(update.effective_user.id):
        return
    arg = context.args[0] if context.args else ""
    if not arg.isdigit():
        await update.message.reply_text("Usage: /user <telegram user id>\nExample: /user 123456789")
        return
    text, markup = render_user(context, int(arg))
    await update.message.reply_text(
        text, reply_markup=markup, parse_mode=HTML, disable_web_page_preview=True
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
    await set_admin_commands(context.bot, user.id)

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

        elif action == "l":  # adm:l:<all|status>:<page>
            status, page = parts[2], int(parts[3])
            if status not in TITLES:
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
                await q.answer("An admin cannot be muted or banned.", show_alert=True)
                return
            await apply_status(context, uid, new)
            await q.answer("Done ✅")
            await _edit(q, *render_user(context, uid))

        elif action == "b":  # adm:b:<bot_id>  one bot with all its settings
            await q.answer()
            await _edit(q, *render_bot(context, int(parts[2])))

        elif action == "x":  # adm:x:<bot_id>  stop one bot
            bot_id = int(parts[2])
            b = db.get_bot(bot_id)
            if not b:
                await q.answer()
                return
            workers = _workers(context)
            if workers:
                await workers.stop(bot_id)
            db.update_bot(bot_id, enabled=0)
            who = f"@{b['bot_username']}" if b.get("bot_username") else "one of your bots"
            try:
                await context.bot.send_message(b["user_id"], f"⏹ {who} was stopped by the admin.")
            except TelegramError:
                pass
            await q.answer("Stopped ✅")
            await _edit(q, *render_bot(context, bot_id))

        elif action == "xa":  # adm:xa:<uid>  stop all bots of a user
            uid = int(parts[2])
            workers = _workers(context)
            for b in db.bots_of(uid):
                if workers:
                    await workers.stop(b["bot_id"])
                db.update_bot(b["bot_id"], enabled=0)
            try:
                await context.bot.send_message(uid, "⏹ Your bots were stopped by the admin.")
            except TelegramError:
                pass
            await q.answer("Stopped ✅")
            await _edit(q, *render_user(context, uid))

        else:
            await q.answer()
    except (ValueError, IndexError):
        await q.answer()
