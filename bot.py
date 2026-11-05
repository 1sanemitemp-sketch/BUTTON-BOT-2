"""
Telegram Auto-Post Manager Bot (multi-user)

Anyone who starts this bot can:
  - give their own bot token,
  - set a source and a destination channel,
  - press Start.
After that, this server runs their bot and posts automatically on their behalf.
Everyone can use it right away; admins can see, mute and ban users (see admin.py).
"""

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
from worker import WorkerManager, default_button_text, parse_keywords  # noqa: E402

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("manager")

MANAGER_TOKEN = os.getenv("BOT_TOKEN", "").strip()
TOKEN_RE = re.compile(r"^\d{6,12}:[A-Za-z0-9_-]{30,}$")

NO_KEYWORDS = "none (every post is copied)"

HELP_TEXT = (
    "❓ How to set up\n\n"
    "1. Open @BotFather, send /newbot to create your own bot and copy its token.\n"
    "2. Tap '🔑 Bot Token' here and send that token.\n"
    "3. Add your bot as an admin to both the source and the destination channel "
    "(the destination needs the 'Post Messages' permission).\n"
    "4. Tap '📥 Source Channel' and forward any post from your source channel, then tap "
    "'📤 Dest Channel' and forward any post from your destination channel "
    "(or send the channel ID like -100... or the @username).\n"
    "5. Tap '🔍 Check Setup' to verify everything, then tap '▶️ Start'.\n\n"
    "How it works: when a new post appears in the source channel, the bot posts it to the "
    "destination channel with a button that links to the original post "
    "(caption formatting such as bold and quotes is preserved).\n\n"
    "Settings:\n"
    "• 🔘 Button Text: use any text instead of 'Click to Watch'.\n"
    "• 🎨 Button Color: Default / Green / Blue / Red (the same for every post).\n"
    "• 🔎 Keywords: only posts whose caption contains one of these words are copied "
    "(separate several with commas). With no keywords, EVERY message "
    "(files included) is copied.\n\n"
    "Notes:\n"
    "• If a channel has 'Restrict saving content' turned on, you cannot forward from it. "
    "Send the channel ID (-100...) instead.\n"
    "• Do not run the same bot anywhere else (another script or server), or the two will conflict."
)

TOKEN_PROMPT = (
    "🔑 Send your bot's token here.\n\n"
    "It is stored encrypted and I will delete your message right away. "
    "You can revoke the token later with /revoke in BotFather.\n\n"
    "Send /cancel to go back."
)
SOURCE_PROMPT = (
    "📥 Source channel (where you forward your files and info posts):\n\n"
    "Forward any post from that channel here, or send the channel ID (-100...) "
    "or the @username of a public channel.\n\n"
    "Send /cancel to go back."
)
DEST_PROMPT = (
    "📤 Destination channel (where the posts with the button will be sent):\n\n"
    "Forward any post from that channel here, or send the channel ID (-100...) "
    "or the @username of a public channel.\n\n"
    "Send /cancel to go back."
)

PROMPTS = {
    "set_token": "token",
    "set_source": "source",
    "set_dest": "dest",
    "set_btn": "btn",
    "set_kw": "kw",
}

STYLE_LABELS = {None: "Default", "success": "🟢 Green", "primary": "🔵 Blue", "danger": "🔴 Red"}
COLOR_CHOICES = {
    "color_default": None,
    "color_green": "success",
    "color_blue": "primary",
    "color_red": "danger",
}

KW_PROMPT = (
    "🔎 Keywords: the bot only picks posts whose caption contains one of these words.\n\n"
    "Separate several keywords with commas, for example:\n"
    "Blaze Ash, Toon World\n\n"
    "Capital and small letters are ignored.\n"
    "Current: {current}\n\n"
    "Send '-' to remove all keywords. With no keywords, EVERY message "
    "(files included) is copied to the destination.\n\n"
    "Send /cancel to go back."
)


# --------------------------------------------------------------------------- #
# Menu
# --------------------------------------------------------------------------- #


def _chan(cid, title) -> str:
    if not cid:
        return "❌ not set"
    return f"✅ {title or 'Channel'} ({cid})"


def render_menu(uid: int, running: bool):
    cfg = db.get_user(uid)
    bot_line = f"✅ @{cfg['bot_username']}" if cfg["token"] else "❌ not set"
    text = (
        "⚙️ Settings\n\n"
        f"🔑 Bot: {bot_line}\n"
        f"📥 Source: {_chan(cfg['source_id'], cfg['source_title'])}\n"
        f"📤 Destination: {_chan(cfg['dest_id'], cfg['dest_title'])}\n"
        f"🔘 Button: {cfg['button_text'] or default_button_text()} "
        f"({STYLE_LABELS.get(cfg['button_style'], 'Default')})\n"
        f"🔎 Keywords: {cfg['keywords'] or NO_KEYWORDS}\n\n"
        f"Status: {'🟢 Running' if running else '🔴 Stopped'}"
    )
    rows = [
        [InlineKeyboardButton("🔑 Bot Token", callback_data="set_token")],
        [
            InlineKeyboardButton("📥 Source Channel", callback_data="set_source"),
            InlineKeyboardButton("📤 Dest Channel", callback_data="set_dest"),
        ],
        [
            InlineKeyboardButton("🔘 Button Text", callback_data="set_btn"),
            InlineKeyboardButton("🎨 Button Color", callback_data="color"),
        ],
        [
            InlineKeyboardButton("🔎 Keywords", callback_data="set_kw"),
            InlineKeyboardButton("🔍 Check Setup", callback_data="check"),
        ],
        [
            InlineKeyboardButton(
                "⏹ Stop" if running else "▶️ Start", callback_data="toggle"
            )
        ],
        [
            InlineKeyboardButton("❓ Help", callback_data="help"),
            InlineKeyboardButton("🗑 Remove", callback_data="remove"),
        ],
    ]
    if admin.is_admin(uid):
        rows.append([InlineKeyboardButton("🛡 Admin Panel", callback_data="adm:home")])
    return text, InlineKeyboardMarkup(rows)


def styled(text: str, data: str, style=None) -> InlineKeyboardButton:
    """Callback button with an optional color: success (green), primary (blue), danger (red)."""
    if style:
        try:
            return InlineKeyboardButton(text, callback_data=data, style=style)
        except TypeError:
            pass  # old python-telegram-bot without button styles: plain button
    return InlineKeyboardButton(text, callback_data=data)


def back_markup() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("« Menu", callback_data="menu")]])


def _workers(context: ContextTypes.DEFAULT_TYPE) -> WorkerManager:
    return context.application.bot_data["workers"]


async def send_menu(context: ContextTypes.DEFAULT_TYPE, chat_id: int, uid: int) -> None:
    text, markup = render_menu(uid, _workers(context).is_running(uid))
    await context.bot.send_message(chat_id, text, reply_markup=markup)


async def edit_menu(query, context: ContextTypes.DEFAULT_TYPE, uid: int) -> None:
    text, markup = render_menu(uid, _workers(context).is_running(uid))
    try:
        await query.edit_message_text(text, reply_markup=markup)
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
    if not cfg["token"]:
        return False, "❌ Set your '🔑 Bot Token' first."

    lines = []
    ok = True
    try:
        async with Bot(cfg["token"]) as bot:
            me = await bot.get_me()
            lines.append(f"✅ Bot: @{me.username}")
            for label, cid, need_post in (
                ("Source", cfg["source_id"], False),
                ("Destination", cfg["dest_id"], True),
            ):
                if not cid:
                    lines.append(f"❌ {label}: channel not set")
                    ok = False
                    continue
                good, msg = await check_channel(bot, me.id, cid, need_post)
                lines.append(f"{'✅' if good else '❌'} {label}: {msg if not good else 'bot is an admin'}")
                ok = ok and good
    except InvalidToken:
        return False, "❌ The bot token does not work. Please send a new token."
    except TelegramError as e:
        return False, f"❌ Telegram error: {e.message}"

    if cfg["source_id"] and cfg["source_id"] == cfg["dest_id"]:
        lines.append("❌ Source and destination must be different channels")
        ok = False
    return ok, "\n".join(lines)


async def resolve_channel(msg, cfg: dict) -> Tuple[Optional[int], Optional[str], Optional[str]]:
    """Returns (channel_id, title, error)."""
    origin = msg.forward_origin
    if isinstance(origin, MessageOriginChannel):
        return origin.chat.id, origin.chat.title, None

    text = (msg.text or "").strip()
    if re.fullmatch(r"-100\d{5,}", text):
        return int(text), None, None

    if re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", text):
        if not cfg["token"]:
            return None, None, "To look up an @username, set your Bot Token first, or forward a post from the channel."
        username = "@" + text.lstrip("@")
        try:
            async with Bot(cfg["token"]) as bot:
                chat = await bot.get_chat(username)
        except TelegramError:
            return None, None, "I could not find a channel with that username."
        if chat.type != "channel":
            return None, None, "That is not a channel."
        return chat.id, chat.title, None

    return None, None, "I did not understand that. Forward a post from the channel, or send a -100... ID, or an @username."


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
    user = update.effective_user
    context.user_data.pop("awaiting", None)
    if not await gate(update, context):
        return
    await update.message.reply_text(
        "Welcome! This bot posts to your channel automatically: when a new post appears "
        "in your source channel, it is posted to your destination channel with a "
        "'Click to Watch' button.\n\n"
        "Use the menu below to set it up. The Help button explains each step."
    )
    await send_menu(context, update.effective_chat.id, user.id)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("awaiting", None)
    if not await gate(update, context):
        return
    await send_menu(context, update.effective_chat.id, update.effective_user.id)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not admin.is_admin(update.effective_user.id):
        return
    c = db.count_by_status()
    await update.message.reply_text(
        f"Users: {db.count_users()} "
        f"(active {c['approved']}, muted {c['muted']}, banned {c['banned']})\n"
        f"Running bots: {_workers(context).running_count()}"
    )


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not await gate(update, context):
        return
    await q.answer()
    uid = q.from_user.id
    data = q.data
    workers = _workers(context)

    if data == "menu":
        context.user_data.pop("awaiting", None)
        await edit_menu(q, context, uid)

    elif data in PROMPTS:
        context.user_data["awaiting"] = PROMPTS[data]
        if data == "set_token":
            text = TOKEN_PROMPT
        elif data == "set_source":
            text = SOURCE_PROMPT
        elif data == "set_dest":
            text = DEST_PROMPT
        elif data == "set_kw":
            cfg = db.get_user(uid)
            text = KW_PROMPT.format(current=cfg["keywords"] or NO_KEYWORDS)
        else:
            cfg = db.get_user(uid)
            text = (
                f"🔘 What should the button say? (current: {cfg['button_text'] or default_button_text()})\n\n"
                "Send the new text (max 40 characters).\n\nSend /cancel to go back."
            )
        await q.edit_message_text(text, reply_markup=back_markup())

    elif data == "color":
        cur = db.get_user(uid)["button_style"]

        def lab(name: str, style) -> str:
            return ("✅ " if cur == style else "") + name

        markup = InlineKeyboardMarkup(
            [
                [styled(lab("Default", None), "color_default")],
                [
                    styled(lab("Green", "success"), "color_green", "success"),
                    styled(lab("Blue", "primary"), "color_blue", "primary"),
                    styled(lab("Red", "danger"), "color_red", "danger"),
                ],
                [InlineKeyboardButton("« Menu", callback_data="menu")],
            ]
        )
        await q.edit_message_text(
            "🎨 Choose the button color (the same for every post).\n"
            "Note: colors only show in recent Telegram apps.",
            reply_markup=markup,
        )

    elif data in COLOR_CHOICES:
        db.update(uid, button_style=COLOR_CHOICES[data])
        await edit_menu(q, context, uid)

    elif data == "help":
        await q.edit_message_text(HELP_TEXT, reply_markup=back_markup())

    elif data == "check":
        cfg = db.get_user(uid)
        _, report = await check_setup(cfg)
        await q.message.reply_text("🔍 Setup check:\n\n" + report)

    elif data == "toggle":
        cfg = db.get_user(uid)
        if workers.is_running(uid):
            await workers.stop(uid)
            db.update(uid, enabled=0)
        else:
            missing = []
            if not cfg["token"]:
                missing.append("Bot Token")
            if not cfg["source_id"]:
                missing.append("Source Channel")
            if not cfg["dest_id"]:
                missing.append("Dest Channel")
            if missing:
                await q.message.reply_text("⚠️ Please set these first: " + ", ".join(missing))
                return
            db.update(uid, enabled=1)
            await workers.start(uid, drop_pending=True)
            ok, report = await check_setup(cfg)
            if not ok:
                await q.message.reply_text(
                    "⚠️ Started, but something is not right:\n\n" + report
                )
            if not cfg["keywords"]:
                await q.message.reply_text(
                    "ℹ️ No keywords are set, so EVERY message from the source channel "
                    "(files included) will be copied to the destination. "
                    "To copy only info posts, add keywords under '🔎 Keywords'."
                )
        await edit_menu(q, context, uid)

    elif data == "remove":
        await q.edit_message_text(
            "🗑 All your settings (including the token) will be deleted and your bot will stop. Are you sure?",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("Yes, delete", callback_data="remove_yes"),
                        InlineKeyboardButton("No", callback_data="menu"),
                    ]
                ]
            ),
        )

    elif data == "remove_yes":
        await workers.stop(uid)
        db.reset_config(uid)  # keeps the approval status, only clears the settings
        context.user_data.pop("awaiting", None)
        await q.edit_message_text(
            "✅ Deleted. One more thing you can do: send /revoke to BotFather to invalidate the old token.",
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
        await send_menu(context, update.effective_chat.id, uid)
        return

    workers = _workers(context)
    cfg = db.get_user(uid)

    # ---- token ----
    if awaiting == "token":
        text = (msg.text or "").strip()
        try:
            await msg.delete()  # do not leave the token in the chat
        except TelegramError:
            pass

        chat_id = update.effective_chat.id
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
        try:
            async with Bot(text) as tb:
                me = await tb.get_me()
        except TelegramError:
            await context.bot.send_message(chat_id, "❌ That token does not work. Please check it and try again. (/cancel)")
            return

        if not db.set_token(uid, text, me.username):
            await context.bot.send_message(chat_id, "❌ This bot is already in use by someone else.")
            return

        context.user_data.pop("awaiting", None)
        if workers.is_running(uid):
            await workers.start(uid, drop_pending=True)  # restart with the new token
        await context.bot.send_message(
            chat_id,
            f"✅ Bot saved: @{me.username}\n\n"
            f"Now add @{me.username} as an admin to both your source and destination channels.",
        )
        await send_menu(context, chat_id, uid)
        return

    # ---- button text ----
    if awaiting == "btn":
        text = (msg.text or "").strip()
        if not text or len(text) > 40:
            await msg.reply_text("❌ Send a text between 1 and 40 characters. (/cancel)")
            return
        db.update(uid, button_text=text)
        context.user_data.pop("awaiting", None)
        await msg.reply_text("✅ Button text saved.")
        await send_menu(context, update.effective_chat.id, uid)
        return

    # ---- keywords ----
    if awaiting == "kw":
        text = (msg.text or "").strip()
        if text.lower() in ("-", "off", "clear"):
            db.update(uid, keywords=None)
            await msg.reply_text("✅ Keywords removed. Every message from the source will be copied.")
        else:
            kws = parse_keywords(text)
            if not kws or len(kws) > 20 or any(len(k) > 50 for k in kws):
                await msg.reply_text(
                    "❌ Send 1 to 20 keywords (max 50 characters each), separated by commas. (/cancel)"
                )
                return
            db.update(uid, keywords=", ".join(kws))
            await msg.reply_text("✅ Keywords saved: " + ", ".join(kws))
        context.user_data.pop("awaiting", None)
        await send_menu(context, update.effective_chat.id, uid)
        return

    # ---- source / dest ----
    if awaiting in ("source", "dest"):
        cid, title, err = await resolve_channel(msg, cfg)
        if err:
            await msg.reply_text("❌ " + err + "\n\n(/cancel)")
            return

        other = cfg["dest_id"] if awaiting == "source" else cfg["source_id"]
        if other and other == cid:
            await msg.reply_text("❌ Source and destination cannot be the same channel.")
            return

        db.update(uid, **{f"{awaiting}_id": cid, f"{awaiting}_title": title})
        context.user_data.pop("awaiting", None)

        note = ""
        if cfg["token"]:
            try:
                async with Bot(cfg["token"]) as tb:
                    me = await tb.get_me()
                    good, m = await check_channel(tb, me.id, cid, need_post=(awaiting == "dest"))
                note = "\n✅ The bot is an admin of this channel." if good else f"\n⚠️ {m}"
            except TelegramError:
                pass
        else:
            note = "\n(Once you set your Bot Token, I can check the admin rights for you.)"

        label = "Source" if awaiting == "source" else "Destination"
        await msg.reply_text(f"✅ {label} saved: {title or ''} ({cid}){note}")
        await send_menu(context, update.effective_chat.id, uid)
        return


# --------------------------------------------------------------------------- #
# Lifecycle
# --------------------------------------------------------------------------- #


async def post_init(app: Application) -> None:
    async def notify(user_id: int, text: str) -> None:
        await app.bot.send_message(user_id, text)

    workers = WorkerManager(notify)
    app.bot_data["workers"] = workers

    ids = db.enabled_user_ids()
    for uid in ids:
        await workers.start(uid)
    log.info("Resumed %d user bot(s)", len(ids))
    await admin.setup_commands(app.bot)  # command menu: set automatically, no BotFather needed


async def post_shutdown(app: Application) -> None:
    workers = app.bot_data.get("workers")
    if workers:
        await workers.stop_all()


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
