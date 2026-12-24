"""
Telegram Auto-Post Manager Bot (multi-user, several bots per user)

Anyone who starts this bot can:
  - add up to MAX_BOTS bots of their own (each with its own token),
  - for every bot: set source and destination channels (up to 5 each), button, keywords, ...,
  - press Start on a bot.
After that, this server runs those bots and posts automatically on the user's behalf.
Everyone can use it right away; admins can see, mute and ban users (see admin.py).
"""

import html
import logging
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Optional, Tuple

from dotenv import load_dotenv

load_dotenv()

from telegram import (  # noqa: E402
    Bot,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    MessageOriginChannel,
    Update,
)
from telegram.constants import ParseMode  # noqa: E402
from telegram.error import BadRequest, InvalidToken, TelegramError  # noqa: E402
from telegram.ext import (  # noqa: E402
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

import admin  # noqa: E402
import db  # noqa: E402
from fmt import chan_block, chan_line  # noqa: E402
from worker import WorkerManager, default_button_text, parse_keywords  # noqa: E402

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("manager")

MANAGER_TOKEN = os.getenv("BOT_TOKEN", "").strip()
TOKEN_RE = re.compile(r"^\d{6,12}:[A-Za-z0-9_-]{30,}$")
HTML = ParseMode.HTML

NO_KEYWORDS = "none (every post is copied)"

HELP_TEXT = (
    "❓ How to set up\n\n"
    "1. Open @BotFather, send /newbot to create a bot and copy its token.\n"
    "2. Here, tap '➕ Add Bot' and send that token. You can add more bots the same way, "
    "each with a different token, and set each one up separately.\n"
    "3. Tap a bot to open its settings. Add that bot as an admin to every source and "
    "destination channel (destinations need the 'Post Messages' permission).\n"
    "4. Tap '📥 Source Channels' and forward a post from each source channel one by one, "
    "or send up to 5 channel IDs (-100...) or @usernames separated by commas. "
    "Do the same for '📤 Dest Channels' (up to 5).\n"
    "5. Tap '🔍 Check Setup' to verify everything, then tap '▶️ Start'.\n\n"
    "How it works: when a new post appears in a source channel, the bot posts it to ALL "
    "destination channels with a button that links to the original post "
    "(caption formatting such as bold and quotes is preserved).\n\n"
    "Settings of every bot:\n"
    "• 🔘 Button Text: use any text instead of 'Click to Watch'.\n"
    "• 🎨 Button Color: Default / Green / Blue / Red (the same for every post).\n"
    "• 🔎 Keywords: only posts whose caption contains one of these words are copied "
    "(separate several with commas). With no keywords, EVERY message "
    "(files included) is copied.\n"
    "• 📰 Only Posts: ON = only photo posts and text posts are copied (no videos, files, "
    "stickers). Keywords still apply.\n"
    "• 🔄 Edit Sync: ON = if you edit a caption or text in a source channel, the same post is "
    "edited in the destination channels too (posts copied in the last 3 days).\n\n"
    "Notes:\n"
    "• If a channel has 'Restrict saving content' turned on, you cannot forward from it. "
    "Send the channel ID (-100...) instead.\n"
    "• Do not run the same bot anywhere else (another script or server), or the two will conflict."
)

TOKEN_PROMPT = (
    "🔑 Send the token of your bot here.\n\n"
    "It is stored encrypted and I will delete your message right away. "
    "You can revoke the token later with /revoke in BotFather.\n\n"
    "Send /cancel to go back."
)
CHANNEL_PROMPT = (
    "{icon} <b>{title}</b> (up to 5)\n{purpose}\n\n"
    "• Forward a post from a channel here (repeat for each channel), or\n"
    "• send up to 5 channel IDs (-100...) or @usernames separated by commas, e.g.\n"
    "<code>-1001111111111, -1002222222222</code>\n\n"
    "Current:{current}\n\n"
    "Sending a list replaces the current channels. Send - to remove all.\n"
    "Send /cancel to go back."
)

# menu button -> what the next message from the user means
PROMPTS = {"src": "source", "dst": "dest", "btn": "btn", "kw": "kw"}

STYLE_LABELS = {None: "Default", "success": "🟢 Green", "primary": "🔵 Blue", "danger": "🔴 Red"}
COLOR_CHOICES = {"default": None, "green": "success", "blue": "primary", "red": "danger"}

KW_PROMPT = (
    "🔎 Keywords: the bot only picks posts whose caption contains one of these words.\n\n"
    "Separate several keywords with commas, for example:\n"
    "Blaze Ash, Toon World\n\n"
    "Capital and small letters are ignored.\n"
    "Current: {current}\n\n"
    "Send - to remove all keywords. With no keywords, EVERY message "
    "(files included) is copied to the destination.\n\n"
    "Send /cancel to go back."
)


# --------------------------------------------------------------------------- #
# Screens
# --------------------------------------------------------------------------- #


def styled(text: str, data: str, style=None) -> InlineKeyboardButton:
    """Callback button with an optional color: success (green), primary (blue), danger (red)."""
    if style:
        try:
            return InlineKeyboardButton(text, callback_data=data, style=style)
        except TypeError:
            pass  # old python-telegram-bot without button styles: plain button
    return InlineKeyboardButton(text, callback_data=data)


def _workers(context: ContextTypes.DEFAULT_TYPE) -> WorkerManager:
    return context.application.bot_data["workers"]


def _bot_name(b: dict) -> str:
    return f"@{b['bot_username']}" if b.get("bot_username") else f"Bot {b['bot_id']}"


def render_home(uid: int, workers: WorkerManager):
    bots = db.bots_of(uid)
    mx = db.MAX_BOTS
    if bots:
        text = (
            f"🤖 <b>Your bots</b> ({len(bots)}/{mx})\n\n"
            "Tap a bot to open its settings. 🟢 running, 🔴 stopped."
        )
    else:
        text = "🤖 You have no bots yet.\n\nTap ➕ Add Bot to connect your first bot."
    rows = [
        [
            InlineKeyboardButton(
                f"{'🟢' if workers.is_running(b['bot_id']) else '🔴'} {_bot_name(b)}",
                callback_data=f"b:{b['bot_id']}:open",
            )
        ]
        for b in bots
    ]
    if len(bots) < mx:
        rows.append([InlineKeyboardButton("➕ Add Bot", callback_data="add")])
    rows.append([InlineKeyboardButton("❓ Help", callback_data="help")])
    if admin.is_admin(uid):
        rows.append([InlineKeyboardButton("🛡 Admin Panel", callback_data="adm:home")])
    return text, InlineKeyboardMarkup(rows)


def render_bot_menu(bot_id: int, running: bool):
    cfg = db.get_bot(bot_id)
    mx = db.MAX_CHANNELS
    sync_on, only_on = cfg["edit_sync"], cfg["only_posts"]
    text = (
        f"⚙️ <b>{html.escape(_bot_name(cfg))}</b> settings\n\n"
        f"📥 <b>Sources</b> ({len(cfg['sources'])}/{mx}):{chan_block(cfg['sources'])}\n\n"
        f"📤 <b>Destinations</b> ({len(cfg['dests'])}/{mx}):{chan_block(cfg['dests'])}\n\n"
        f"🔘 Button: {html.escape(cfg['button_text'] or default_button_text())} "
        f"({STYLE_LABELS.get(cfg['button_style'], 'Default')})\n"
        f"🔎 Keywords: {html.escape(cfg['keywords'] or NO_KEYWORDS)}\n"
        f"🔄 Edit Sync: {'ON' if sync_on else 'OFF'}\n"
        f"📰 Only Posts: {'ON' if only_on else 'OFF'}\n\n"
        f"Status: {'🟢 Running' if running else '🔴 Stopped'}"
    )
    p = f"b:{bot_id}:"
    rows = [
        [
            InlineKeyboardButton("📥 Source Channels", callback_data=p + "src"),
            InlineKeyboardButton("📤 Dest Channels", callback_data=p + "dst"),
        ],
        [
            InlineKeyboardButton("🔘 Button Text", callback_data=p + "btn"),
            InlineKeyboardButton("🎨 Button Color", callback_data=p + "color"),
        ],
        [
            InlineKeyboardButton("🔎 Keywords", callback_data=p + "kw"),
            InlineKeyboardButton("🔍 Check Setup", callback_data=p + "check"),
        ],
        [
            styled(f"🔄 Edit Sync: {'ON' if sync_on else 'OFF'}", p + "sync", "success" if sync_on else None),
            styled(f"📰 Only Posts: {'ON' if only_on else 'OFF'}", p + "only", "success" if only_on else None),
        ],
        [InlineKeyboardButton("⏹ Stop" if running else "▶️ Start", callback_data=p + "run")],
        [
            InlineKeyboardButton("❓ Help", callback_data="help"),
            InlineKeyboardButton("🗑 Remove Bot", callback_data=p + "rm"),
        ],
        [InlineKeyboardButton("« My Bots", callback_data="home")],
    ]
    return text, InlineKeyboardMarkup(rows)


def back_markup(bot_id: Optional[int] = None) -> InlineKeyboardMarkup:
    if bot_id:
        return InlineKeyboardMarkup([[InlineKeyboardButton("« Settings", callback_data=f"b:{bot_id}:open")]])
    return InlineKeyboardMarkup([[InlineKeyboardButton("« My Bots", callback_data="home")]])


async def send_home(context: ContextTypes.DEFAULT_TYPE, chat_id: int, uid: int) -> None:
    text, markup = render_home(uid, _workers(context))
    await context.bot.send_message(chat_id, text, reply_markup=markup, parse_mode=HTML)


async def edit_home(query, context: ContextTypes.DEFAULT_TYPE, uid: int) -> None:
    text, markup = render_home(uid, _workers(context))
    try:
        await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
    except BadRequest:
        pass  # message not modified


async def send_bot_menu(context: ContextTypes.DEFAULT_TYPE, chat_id: int, bot_id: int) -> None:
    text, markup = render_bot_menu(bot_id, _workers(context).is_running(bot_id))
    await context.bot.send_message(chat_id, text, reply_markup=markup, parse_mode=HTML)


async def edit_bot_menu(query, context: ContextTypes.DEFAULT_TYPE, bot_id: int) -> None:
    text, markup = render_bot_menu(bot_id, _workers(context).is_running(bot_id))
    try:
        await query.edit_message_text(text, reply_markup=markup, parse_mode=HTML)
    except BadRequest:
        pass  # message not modified


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #


async def check_channel(bot: Bot, bot_id: int, cid: int, need_post: bool) -> Tuple[bool, str]:
    try:
        m = await bot.get_chat_member(cid, bot_id)
    except TelegramError as e:
        return False, f"the bot is not in this channel or the channel ID is wrong ({e.message})"
    if m.status not in ("administrator", "creator"):
        return False, "make the bot an admin of this channel"
    if need_post and m.status == "administrator" and not getattr(m, "can_post_messages", False):
        return False, "the bot is missing the 'Post Messages' permission"
    return True, "ok"


async def check_setup(cfg: dict) -> Tuple[bool, str]:
    """Checks the bot and all its channels. Returns (all ok, report in HTML)."""
    if not cfg["token"]:
        return False, "❌ This bot has no working token. Remove it and add it again."

    lines = []
    ok = True
    changed = False
    try:
        async with Bot(cfg["token"]) as bot:
            me = await bot.get_me()
            lines.append(f"✅ Bot: @{html.escape(me.username)}")
            for label, items, need_post in (
                ("Source", cfg["sources"], False),
                ("Destination", cfg["dests"], True),
            ):
                if not items:
                    lines.append(f"❌ {label}: no channel set")
                    ok = False
                    continue
                for c in items:
                    try:  # learn the channel name, so it can be shown in the settings
                        chat = await bot.get_chat(c["id"])
                        if chat.title and chat.title != c.get("title"):
                            c["title"] = chat.title
                            changed = True
                    except TelegramError:
                        pass
                    good, msg = await check_channel(bot, me.id, c["id"], need_post)
                    lines.append(
                        f"{'✅' if good else '❌'} {label} {chan_line(c)}: "
                        f"{html.escape(msg) if not good else 'bot is an admin'}"
                    )
                    ok = ok and good
    except InvalidToken:
        return False, "❌ The bot token does not work. Remove this bot and add it again with a new token."
    except TelegramError as e:
        return False, f"❌ Telegram error: {html.escape(e.message)}"

    if changed:
        db.update_bot(cfg["bot_id"], sources=cfg["sources"], dests=cfg["dests"])
    src_ids = {c["id"] for c in cfg["sources"]}
    if src_ids & {c["id"] for c in cfg["dests"]}:
        lines.append("❌ A channel cannot be both a source and a destination")
        ok = False
    return ok, "\n".join(lines)


async def parse_channels(msg, cfg: dict):
    """Returns (mode, channels, error). mode: 'add' (forwarded post), 'replace' (list) or 'clear'."""
    origin = msg.forward_origin
    if isinstance(origin, MessageOriginChannel):
        return "add", [{"id": origin.chat.id, "title": origin.chat.title}], None

    text = (msg.text or "").strip()
    if text.lower() in ("-", "off", "clear"):
        return "clear", [], None

    tokens = [t for t in re.split(r"[,\s;|]+", text) if t]
    if not tokens:
        return None, [], "I did not understand that. Forward a post from the channel, or send -100... IDs or @usernames separated by commas."
    if len(tokens) > db.MAX_CHANNELS:
        return None, [], f"You can set at most {db.MAX_CHANNELS} channels."

    items, seen = [], set()
    bot = None

    async def get_bot_client():
        nonlocal bot
        if bot is None and cfg.get("token"):
            bot = Bot(cfg["token"])
            await bot.initialize()
        return bot

    try:
        for t in tokens:
            if re.fullmatch(r"-100\d{5,}", t):
                cid, title = int(t), None
                client = await get_bot_client()
                if client is not None:  # learn the channel name (works when the bot is in the channel)
                    try:
                        title = (await client.get_chat(cid)).title
                    except TelegramError:
                        pass
            elif re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", t):
                client = await get_bot_client()
                if client is None:
                    return None, [], "To look up an @username, forward a post from the channel instead."
                try:
                    chat = await client.get_chat("@" + t.lstrip("@"))
                except TelegramError:
                    return None, [], f"I could not find a channel with the username {t}."
                if chat.type != "channel":
                    return None, [], f"{t} is not a channel."
                cid, title = chat.id, chat.title
            else:
                return None, [], f"I did not understand: {t}"
            if cid not in seen:
                seen.add(cid)
                items.append({"id": cid, "title": title})
    finally:
        if bot is not None:
            try:
                await bot.shutdown()
            except Exception:
                pass
    return "replace", items, None


# --------------------------------------------------------------------------- #
# Handlers
# --------------------------------------------------------------------------- #


async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Everyone is allowed in, except banned and muted users.

    banned -> the user is told they are banned
    muted  -> silently ignored
    """
    user = update.effective_user
    name = " ".join(p for p in (user.first_name, user.last_name) if p) or None
    db.ensure_user(user.id, name, user.username)
    status = db.get_status(user.id)

    if admin.is_admin(user.id):
        if status != "approved":
            db.set_status(user.id, "approved")
        return True

    q = update.callback_query
    if status == "muted":
        if q:
            await q.answer()
        return False
    if status == "banned":
        text = "🚫 You are banned from using this bot."
        if q:
            await q.answer(text, show_alert=True)
        elif update.message:
            await update.message.reply_text(text)
        return False
    return True


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("awaiting", None)
    if not await gate(update, context):
        return
    await send_home(context, update.effective_chat.id, update.effective_user.id)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await gate(update, context):
        return
    await update.message.reply_text(HELP_TEXT, reply_markup=back_markup())


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("awaiting", None)
    if not await gate(update, context):
        return
    await send_home(context, update.effective_chat.id, update.effective_user.id)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not admin.is_admin(update.effective_user.id):
        return
    c = db.count_by_status()
    await update.message.reply_text(
        f"Users: {db.count_users()} "
        f"(active {c['approved']}, muted {c['muted']}, banned {c['banned']})\n"
        f"Bots: {db.count_bots()} (running {_workers(context).running_count()})"
    )


def _own_bot(uid: int, bot_id: int) -> Optional[dict]:
    """The bot, but only if it belongs to this user."""
    cfg = db.get_bot(bot_id)
    return cfg if cfg and cfg["user_id"] == uid else None


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not await gate(update, context):
        return
    await q.answer()
    uid = q.from_user.id
    data = q.data
    workers = _workers(context)

    # ---------------- screens that are not about one bot ----------------
    if data == "home":
        context.user_data.pop("awaiting", None)
        await edit_home(q, context, uid)
        return

    if data == "help":
        await q.edit_message_text(HELP_TEXT, reply_markup=back_markup())
        return

    if data == "add":
        if db.count_bots(uid) >= db.MAX_BOTS:
            await q.message.reply_text(f"⚠️ You can add at most {db.MAX_BOTS} bots.")
            return
        context.user_data["awaiting"] = "token"
        context.user_data.pop("bot_id", None)
        await q.edit_message_text(TOKEN_PROMPT, reply_markup=back_markup())
        return

    # ---------------- b:<bot_id>:<action> ----------------
    parts = data.split(":")
    if len(parts) != 3 or parts[0] != "b" or not parts[1].isdigit():
        return
    bot_id, action = int(parts[1]), parts[2]
    cfg = _own_bot(uid, bot_id)
    if not cfg:
        await edit_home(q, context, uid)  # removed meanwhile
        return

    if action == "open":
        context.user_data.pop("awaiting", None)
        await edit_bot_menu(q, context, bot_id)

    elif action in PROMPTS:
        context.user_data["awaiting"] = PROMPTS[action]
        context.user_data["bot_id"] = bot_id
        parse = None
        if action == "src":
            text = CHANNEL_PROMPT.format(
                icon="📥", title="Source channels",
                purpose="Where you forward your files and info posts.",
                current=chan_block(cfg["sources"], indent=""),
            )
            parse = HTML
        elif action == "dst":
            text = CHANNEL_PROMPT.format(
                icon="📤", title="Destination channels",
                purpose="Where the posts with the button are sent.",
                current=chan_block(cfg["dests"], indent=""),
            )
            parse = HTML
        elif action == "kw":
            text = KW_PROMPT.format(current=cfg["keywords"] or NO_KEYWORDS)
        else:
            text = (
                f"🔘 What should the button say? (current: {cfg['button_text'] or default_button_text()})\n\n"
                "Send the new text (max 40 characters).\n\nSend /cancel to go back."
            )
        await q.edit_message_text(text, reply_markup=back_markup(bot_id), parse_mode=parse)

    elif action == "color":
        cur = cfg["button_style"]

        def lab(name: str, style) -> str:
            return ("✅ " if cur == style else "") + name

        p = f"b:{bot_id}:c_"
        markup = InlineKeyboardMarkup(
            [
                [styled(lab("Default", None), p + "default")],
                [
                    styled(lab("Green", "success"), p + "green", "success"),
                    styled(lab("Blue", "primary"), p + "blue", "primary"),
                    styled(lab("Red", "danger"), p + "red", "danger"),
                ],
                [InlineKeyboardButton("« Settings", callback_data=f"b:{bot_id}:open")],
            ]
        )
        await q.edit_message_text(
            "🎨 Choose the button color (the same for every post).\n"
            "Note: colors only show in recent Telegram apps.",
            reply_markup=markup,
        )

    elif action.startswith("c_") and action[2:] in COLOR_CHOICES:
        db.update_bot(bot_id, button_style=COLOR_CHOICES[action[2:]])
        await edit_bot_menu(q, context, bot_id)

    elif action == "check":
        _, report = await check_setup(cfg)
        await q.message.reply_text("🔍 Setup check:\n\n" + report, parse_mode=HTML)

    elif action == "run":
        if workers.is_running(bot_id):
            await workers.stop(bot_id)
            db.update_bot(bot_id, enabled=0)
        else:
            missing = []
            if not cfg["sources"]:
                missing.append("Source Channels")
            if not cfg["dests"]:
                missing.append("Dest Channels")
            if missing:
                await q.message.reply_text("⚠️ Please set these first: " + ", ".join(missing))
                return
            db.update_bot(bot_id, enabled=1)
            await workers.start(bot_id, drop_pending=True)
            ok, report = await check_setup(cfg)
            if not ok:
                await q.message.reply_text(
                    "⚠️ Started, but something is not right:\n\n" + report, parse_mode=HTML
                )
            if not cfg["keywords"]:
                await q.message.reply_text(
                    "ℹ️ No keywords are set, so EVERY message from the source channel "
                    "(files included) will be copied to the destination. "
                    "To copy only info posts, add keywords under '🔎 Keywords'."
                )
        await edit_bot_menu(q, context, bot_id)

    elif action == "sync":
        db.update_bot(bot_id, edit_sync=0 if cfg["edit_sync"] else 1)
        await edit_bot_menu(q, context, bot_id)

    elif action == "only":
        db.update_bot(bot_id, only_posts=0 if cfg["only_posts"] else 1)
        await edit_bot_menu(q, context, bot_id)

    elif action == "rm":
        await q.edit_message_text(
            f"🗑 {_bot_name(cfg)} and all its settings (including the token) will be deleted "
            "and the bot will stop. Are you sure?",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("Yes, delete", callback_data=f"b:{bot_id}:rmy"),
                        InlineKeyboardButton("No", callback_data=f"b:{bot_id}:open"),
                    ]
                ]
            ),
        )

    elif action == "rmy":
        await workers.stop(bot_id)
        db.delete_bot(bot_id)
        context.user_data.pop("awaiting", None)
        await q.edit_message_text(
            f"✅ {_bot_name(cfg)} was deleted. One more thing you can do: send /revoke to BotFather "
            "to invalidate its old token.",
            reply_markup=back_markup(),
        )


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    uid = update.effective_user.id
    awaiting = context.user_data.get("awaiting")

    if awaiting == "claim":  # becoming admin via /admin
        await admin.handle_claim(update, context)
        return
    if not await gate(update, context):
        return

    if not awaiting:
        await send_home(context, update.effective_chat.id, uid)
        return

    workers = _workers(context)
    chat_id = update.effective_chat.id

    # ---- new bot: token ----
    if awaiting == "token":
        text = (msg.text or "").strip()
        try:
            await msg.delete()  # do not leave the token in the chat
        except TelegramError:
            pass

        if not TOKEN_RE.match(text):
            await context.bot.send_message(
                chat_id, "❌ That does not look like a token. Paste the full token from BotFather. (/cancel)"
            )
            return
        if text == MANAGER_TOKEN:
            await context.bot.send_message(
                chat_id, "❌ That is this manager bot's own token. Send the token of your own separate bot."
            )
            return
        if db.count_bots(uid) >= db.MAX_BOTS:
            context.user_data.pop("awaiting", None)
            await context.bot.send_message(chat_id, f"⚠️ You can add at most {db.MAX_BOTS} bots.")
            return
        try:
            async with Bot(text) as tb:
                me = await tb.get_me()
        except TelegramError:
            await context.bot.send_message(chat_id, "❌ That token does not work. Please check it and try again. (/cancel)")
            return

        bot_id = db.add_bot(uid, text, me.username)
        if bot_id is None:
            await context.bot.send_message(chat_id, "❌ This bot is already added (by you or by someone else).")
            return

        context.user_data.pop("awaiting", None)
        await context.bot.send_message(
            chat_id,
            f"✅ Bot added: @{me.username}\n\n"
            f"Now add @{me.username} as an admin to your source and destination channels, "
            "then set the channels below.",
        )
        await send_bot_menu(context, chat_id, bot_id)
        return

    # ---- everything else is a setting of one bot ----
    bot_id = context.user_data.get("bot_id")
    cfg = _own_bot(uid, bot_id) if bot_id else None
    if not cfg:
        context.user_data.pop("awaiting", None)
        await send_home(context, chat_id, uid)
        return

    # ---- button text ----
    if awaiting == "btn":
        text = (msg.text or "").strip()
        if not text or len(text) > 40:
            await msg.reply_text("❌ Send a text between 1 and 40 characters. (/cancel)")
            return
        db.update_bot(bot_id, button_text=text)
        context.user_data.pop("awaiting", None)
        await msg.reply_text("✅ Button text saved.")
        await send_bot_menu(context, chat_id, bot_id)
        return

    # ---- keywords ----
    if awaiting == "kw":
        text = (msg.text or "").strip()
        if text.lower() in ("-", "off", "clear"):
            db.update_bot(bot_id, keywords=None)
            await msg.reply_text("✅ Keywords removed. Every message from the source will be copied.")
        else:
            kws = parse_keywords(text)
            if not kws or len(kws) > 20 or any(len(k) > 50 for k in kws):
                await msg.reply_text(
                    "❌ Send 1 to 20 keywords (max 50 characters each), separated by commas. (/cancel)"
                )
                return
            db.update_bot(bot_id, keywords=", ".join(kws))
            await msg.reply_text("✅ Keywords saved: " + ", ".join(kws))
        context.user_data.pop("awaiting", None)
        await send_bot_menu(context, chat_id, bot_id)
        return

    # ---- source / dest channels (up to 5 each) ----
    if awaiting in ("source", "dest"):
        mode, items, err = await parse_channels(msg, cfg)
        if err:
            await msg.reply_text("❌ " + err + "\n\n(/cancel)")
            return

        key = "sources" if awaiting == "source" else "dests"
        other_key = "dests" if key == "sources" else "sources"
        label = "Source" if awaiting == "source" else "Destination"
        mx = db.MAX_CHANNELS

        if mode == "add":
            new = list(cfg[key])
            for it in items:
                if all(c["id"] != it["id"] for c in new):
                    new.append(it)
        elif mode == "clear":
            new = []
        else:
            new = items

        if len(new) > mx:
            await msg.reply_text(
                f"❌ You can set at most {mx} {label.lower()} channels. "
                "Send - to clear the list, then add again."
            )
            return
        other_ids = {c["id"] for c in cfg[other_key]}
        if any(c["id"] in other_ids for c in new):
            await msg.reply_text("❌ The same channel cannot be both a source and a destination.")
            return

        db.update_bot(bot_id, **{key: new})

        notes = []
        if items and cfg["token"]:
            try:
                async with Bot(cfg["token"]) as tb:
                    me = await tb.get_me()
                    for c in items:
                        good, m = await check_channel(tb, me.id, c["id"], need_post=(key == "dests"))
                        notes.append(
                            f"{'✅' if good else '⚠️'} {chan_line(c)}: "
                            f"{'bot is an admin' if good else html.escape(m)}"
                        )
            except TelegramError:
                pass

        summary = f"✅ <b>{label} channels saved</b> ({len(new)}/{mx}):{chan_block(new)}"
        if notes:
            summary += "\n\n" + "\n".join(notes)

        if mode == "add":
            # stay in this step so more channels can be added by forwarding
            await msg.reply_text(
                summary + "\n\nForward a post from another channel to add it, or tap « Settings when you are done.",
                reply_markup=back_markup(bot_id),
                parse_mode=HTML,
            )
            return

        context.user_data.pop("awaiting", None)
        await msg.reply_text(summary, parse_mode=HTML)
        await send_bot_menu(context, chat_id, bot_id)
        return


# --------------------------------------------------------------------------- #
# Lifecycle
# --------------------------------------------------------------------------- #


async def post_init(app: Application) -> None:
    async def notify(user_id: int, text: str) -> None:
        await app.bot.send_message(user_id, text)

    workers = WorkerManager(notify)
    app.bot_data["workers"] = workers

    ids = db.enabled_bot_ids()
    for bid in ids:
        await workers.start(bid)
    log.info("Resumed %d user bot(s)", len(ids))
    await admin.setup_commands(app.bot)  # command menu: set automatically, no BotFather needed


async def post_shutdown(app: Application) -> None:
    workers = app.bot_data.get("workers")
    if workers:
        await workers.stop_all()
    db.flush()  # save any last changes to MongoDB (if MONGO_URL is set)


def start_health_server() -> None:
    """Tiny HTTP server so platforms that require an open port keep the service alive."""
    port = os.getenv("PORT")
    if not port:
        return

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    server = HTTPServer(("0.0.0.0", int(port)), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def main() -> None:
    if not MANAGER_TOKEN:
        raise SystemExit("BOT_TOKEN is not set (it is the manager bot's token).")
    db.init()

    app = (
        Application.builder()
        .token(MANAGER_TOKEN)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )

    private = filters.ChatType.PRIVATE
    app.add_handler(CommandHandler(["start", "settings"], cmd_start, filters=private))
    app.add_handler(CommandHandler("help", cmd_help, filters=private))
    app.add_handler(CommandHandler("cancel", cmd_cancel, filters=private))
    app.add_handler(CommandHandler("stats", cmd_stats, filters=private))
    app.add_handler(CommandHandler(["admin", "panel"], admin.cmd_admin, filters=private))
    app.add_handler(CommandHandler("user", admin.cmd_user, filters=private))
    app.add_handler(CallbackQueryHandler(admin.on_admin_callback, pattern=r"^adm:"))
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(private & ~filters.COMMAND, on_message))

    start_health_server()
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
