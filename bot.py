"""
Telegram Auto-Post Manager Bot (multi-user)

Jekono user ei bot ke start kore:
  - nijer bot token dey
  - Source ar Destination channel set kore
  - Start chape
Tarpor oi user er bot er hoye ei server auto post kore dey.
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

import db  # noqa: E402
from worker import WorkerManager, default_button_text, parse_keywords  # noqa: E402

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s", level=logging.INFO
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("manager")

MANAGER_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_IDS = {
    int(x) for x in os.getenv("ADMIN_IDS", "").replace(" ", "").split(",") if x.isdigit()
}
TOKEN_RE = re.compile(r"^\d{6,12}:[A-Za-z0-9_-]{30,}$")

HELP_TEXT = (
    "❓ Kemne set up korbe\n\n"
    "1. @BotFather e giye /newbot diye nijer ekta bot banao, token nao.\n"
    "2. Ekhane '🔑 Bot Token' e chap diye oi token pathao.\n"
    "3. Nijer bot ke Source ar Destination duita channel e admin banao "
    "(Destination e 'Post Messages' permission lagbe).\n"
    "4. '📥 Source Channel' e source channel er ekta post forward koro, "
    "'📤 Dest Channel' e destination channel er ekta post forward koro "
    "(ba channel ID -100... likhe pathao).\n"
    "5. '🔍 Check Setup' diye dekho sob thik ache kina, tarpor '▶️ Start' chapo.\n\n"
    "Kaj kemne hoy: Source channel e notun post ashle bot oi post er link niye button soho "
    "Destination channel e post kore dey (caption er bold/quote formatting thik thake).\n\n"
    "Settings:\n"
    "• 🔘 Button Text: 'Click to Watch' er bodole onno text.\n"
    "• 🎨 Button Color: Default / Green / Blue / Red (sob post e same).\n"
    "• 🔎 Keywords: caption e ei word thakle tobei post nibe (ekadhik hole comma diye). "
    "Keyword na dile source er SOB message (files soho) copy hobe.\n\n"
    "Notes:\n"
    "• Channel e 'Restrict saving content' on thakle forward kora jabe na. "
    "Tokhon channel ID (-100...) likhe pathao.\n"
    "• Bot ta onno kothao (onno script/server) chalaio na, conflict hobe."
)

TOKEN_PROMPT = (
    "🔑 Tomar bot er token ekhane paste koro.\n\n"
    "Token encrypted hoye save hoy ar tomar message ta ami delete kore dibo. "
    "Pore chaile BotFather e /revoke diye token bondho kore dite paro.\n\n"
    "Cancel korte /cancel"
)
SOURCE_PROMPT = (
    "📥 Source channel (jekhane tumi files ar info post forward koro):\n\n"
    "Oi channel er ekta post ekhane forward koro. "
    "Ba channel ID (-100...) ba public channel er @username pathao.\n\n"
    "Cancel korte /cancel"
)
DEST_PROMPT = (
    "📤 Destination channel (jekhane button soho post jabe):\n\n"
    "Oi channel er ekta post ekhane forward koro. "
    "Ba channel ID (-100...) ba public channel er @username pathao.\n\n"
    "Cancel korte /cancel"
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
    "🔎 Keywords: source channel er post er caption e ei word thakle tobei bot oi post ta nibe.\n\n"
    "Ekadhik hole comma diye lekho, jemon:\n"
    "Blaze Ash, Toon World\n\n"
    "Capital/small letter ignore kora hoy.\n"
    "Ekhon: {current}\n\n"
    "Keyword mucte '-' pathao. Keyword na thakle source er SOB message "
    "(files soho) destination e copy hobe.\n\n"
    "Cancel korte /cancel"
)


# --------------------------------------------------------------------------- #
# Menu
# --------------------------------------------------------------------------- #


def _chan(cid, title) -> str:
    if not cid:
        return "❌ set kora nai"
    return f"✅ {title or 'Channel'} ({cid})"


def render_menu(uid: int, running: bool):
    cfg = db.get_user(uid)
    bot_line = f"✅ @{cfg['bot_username']}" if cfg["token"] else "❌ set kora nai"
    text = (
        "⚙️ Settings\n\n"
        f"🔑 Bot: {bot_line}\n"
        f"📥 Source: {_chan(cfg['source_id'], cfg['source_title'])}\n"
        f"📤 Destination: {_chan(cfg['dest_id'], cfg['dest_title'])}\n"
        f"🔘 Button: {cfg['button_text'] or default_button_text()} "
        f"({STYLE_LABELS.get(cfg['button_style'], 'Default')})\n"
        f"🔎 Keywords: {cfg['keywords'] or 'nai (sob post nibe)'}\n\n"
        f"Status: {'🟢 Chalche' if running else '🔴 Bondho'}"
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
    return text, InlineKeyboardMarkup(rows)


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
        return False, f"bot ei channel e nei ba channel ID thik na ({e.message})"
    if m.status not in ("administrator", "creator"):
        return False, "bot ke ei channel e admin banao"
    if need_post and m.status == "administrator" and not getattr(m, "can_post_messages", False):
        return False, "bot er 'Post Messages' permission nei"
    return True, "ok"


async def check_setup(cfg: dict) -> Tuple[bool, str]:
    if not cfg["token"]:
        return False, "❌ Age '🔑 Bot Token' set koro."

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
                    lines.append(f"❌ {label}: channel set kora nai")
                    ok = False
                    continue
                good, msg = await check_channel(bot, me.id, cid, need_post)
                lines.append(f"{'✅' if good else '❌'} {label}: {msg if not good else 'bot admin ache'}")
                ok = ok and good
    except InvalidToken:
        return False, "❌ Bot token kaj korche na. Notun token dao."
    except TelegramError as e:
        return False, f"❌ Telegram error: {e.message}"

    if cfg["source_id"] and cfg["source_id"] == cfg["dest_id"]:
        lines.append("❌ Source ar Destination same hoyna")
        ok = False
    return ok, "\n".join(lines)


async def resolve_channel(msg, cfg: dict) -> Tuple[Optional[int], Optional[str], Optional[str]]:
    """(channel_id, title, error)"""
    origin = msg.forward_origin
    if isinstance(origin, MessageOriginChannel):
        return origin.chat.id, origin.chat.title, None

    text = (msg.text or "").strip()
    if re.fullmatch(r"-100\d{5,}", text):
        return int(text), None, None

    if re.fullmatch(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", text):
        if not cfg["token"]:
            return None, None, "@username diye khujte age Bot Token set koro, na hole channel er post forward koro."
        username = "@" + text.lstrip("@")
        try:
            async with Bot(cfg["token"]) as bot:
                chat = await bot.get_chat(username)
        except TelegramError:
            return None, None, "Ei username e kono channel pailam na."
        if chat.type != "channel":
            return None, None, "Eta channel na."
        return chat.id, chat.title, None

    return None, None, "Bujhte parlam na. Channel er post forward koro, ba -100... ID, ba @username pathao."


# --------------------------------------------------------------------------- #
# Handlers
# --------------------------------------------------------------------------- #


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    db.ensure_user(user.id)
    context.user_data.pop("awaiting", None)
    await update.message.reply_text(
        "Welcome! Ei bot tomar jonno channel e auto post kore dey: "
        "source channel e info post (photo + caption) ashle destination channel e "
        "'Click to Watch' button soho post kore.\n\n"
        "Niche theke set up koro. Help e step gulo ache."
    )
    await send_menu(context, update.effective_chat.id, user.id)


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop("awaiting", None)
    db.ensure_user(update.effective_user.id)
    await send_menu(context, update.effective_chat.id, update.effective_user.id)


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.effective_user.id not in ADMIN_IDS:
        return
    await update.message.reply_text(
        f"Users: {db.count_users()}\nRunning bots: {_workers(context).running_count()}"
    )


async def on_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    await q.answer()
    uid = q.from_user.id
    data = q.data
    db.ensure_user(uid)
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
            text = KW_PROMPT.format(current=cfg["keywords"] or "nai (sob post nibe)")
        else:
            cfg = db.get_user(uid)
            text = (
                f"🔘 Button e ki lekha thakbe? (ekhon: {cfg['button_text'] or default_button_text()})\n\n"
                "Notun text pathao (max 40 akkhor).\n\nCancel korte /cancel"
            )
        await q.edit_message_text(text, reply_markup=back_markup())

    elif data == "color":
        cur = db.get_user(uid)["button_style"]

        def lab(name: str, style) -> str:
            return ("✅ " if cur == style else "") + name

        markup = InlineKeyboardMarkup(
            [
                [InlineKeyboardButton(lab("Default", None), callback_data="color_default")],
                [
                    InlineKeyboardButton(lab("🟢 Green", "success"), callback_data="color_green"),
                    InlineKeyboardButton(lab("🔵 Blue", "primary"), callback_data="color_blue"),
                    InlineKeyboardButton(lab("🔴 Red", "danger"), callback_data="color_red"),
                ],
                [InlineKeyboardButton("« Menu", callback_data="menu")],
            ]
        )
        await q.edit_message_text(
            "🎨 Button er color bachho (sob post e same thakbe).\n"
            "Note: color shudhu notun Telegram app e dekha jay.",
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
                await q.answer("Age set koro: " + ", ".join(missing), show_alert=True)
                return
            db.update(uid, enabled=1)
            await workers.start(uid, drop_pending=True)
            ok, report = await check_setup(cfg)
            if not ok:
                await q.message.reply_text(
                    "⚠️ Start hoyeche, kintu kichu thik nai:\n\n" + report
                )
            if not cfg["keywords"]:
                await q.message.reply_text(
                    "ℹ️ Keyword set kora nai, tai source channel er SOB message "
                    "(files soho) destination e copy hobe. Shudhu info post chaile "
                    "'🔎 Keywords' e keyword dao."
                )
        await edit_menu(q, context, uid)

    elif data == "remove":
        await q.edit_message_text(
            "🗑 Tomar sob settings (token soho) delete hobe ar bot bondho hoye jabe. Nishchit?",
            reply_markup=InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton("Ha, delete koro", callback_data="remove_yes"),
                        InlineKeyboardButton("Na", callback_data="menu"),
                    ]
                ]
            ),
        )

    elif data == "remove_yes":
        await workers.stop(uid)
        db.delete_user(uid)
        db.ensure_user(uid)
        context.user_data.pop("awaiting", None)
        await q.edit_message_text(
            "✅ Delete hoye gese. Ar ekta kaj: BotFather e /revoke diye purono token bondho kore dite paro.",
            reply_markup=back_markup(),
        )


async def on_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    msg = update.message
    uid = update.effective_user.id
    db.ensure_user(uid)
    awaiting = context.user_data.get("awaiting")

    if not awaiting:
        await send_menu(context, update.effective_chat.id, uid)
        return

    workers = _workers(context)
    cfg = db.get_user(uid)

    # ---- token ----
    if awaiting == "token":
        text = (msg.text or "").strip()
        try:
            await msg.delete()  # token chat e theke jabe na
        except TelegramError:
            pass

        chat_id = update.effective_chat.id
        if not TOKEN_RE.match(text):
            await context.bot.send_message(
                chat_id, "❌ Eta token er moto na. BotFather er deya token ta pura paste koro. (/cancel)"
            )
            return
        if text == MANAGER_TOKEN:
            await context.bot.send_message(
                chat_id, "❌ Eta ei manager bot er token. Tomar nijer alada bot er token dao."
            )
            return
        try:
            async with Bot(text) as tb:
                me = await tb.get_me()
        except TelegramError:
            await context.bot.send_message(chat_id, "❌ Token ta kaj korche na. Abar check kore dao. (/cancel)")
            return

        if not db.set_token(uid, text, me.username):
            await context.bot.send_message(chat_id, "❌ Ei bot ta already onno ekjon use korche.")
            return

        context.user_data.pop("awaiting", None)
        if workers.is_running(uid):
            await workers.start(uid, drop_pending=True)  # notun token diye restart
        await context.bot.send_message(
            chat_id,
            f"✅ Bot save hoyeche: @{me.username}\n\n"
            "Ekhon @" + me.username + " ke Source ar Destination duita channel e admin banao.",
        )
        await send_menu(context, chat_id, uid)
        return

    # ---- button text ----
    if awaiting == "btn":
        text = (msg.text or "").strip()
        if not text or len(text) > 40:
            await msg.reply_text("❌ 1 theke 40 akkhor er moddhe text dao. (/cancel)")
            return
        db.update(uid, button_text=text)
        context.user_data.pop("awaiting", None)
        await msg.reply_text("✅ Button text save hoyeche.")
        await send_menu(context, update.effective_chat.id, uid)
        return

    # ---- keywords ----
    if awaiting == "kw":
        text = (msg.text or "").strip()
        if text.lower() in ("-", "off", "clear"):
            db.update(uid, keywords=None)
            await msg.reply_text("✅ Keyword muche geche. Ekhon source er sob message nibe.")
        else:
            kws = parse_keywords(text)
            if not kws or len(kws) > 20 or any(len(k) > 50 for k in kws):
                await msg.reply_text(
                    "❌ 1 theke 20 ta keyword dao (protyek max 50 akkhor), comma diye. (/cancel)"
                )
                return
            db.update(uid, keywords=", ".join(kws))
            await msg.reply_text("✅ Keywords save hoyeche: " + ", ".join(kws))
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
            await msg.reply_text("❌ Source ar Destination same channel hote parbe na.")
            return

        db.update(uid, **{f"{awaiting}_id": cid, f"{awaiting}_title": title})
        context.user_data.pop("awaiting", None)

        note = ""
        if cfg["token"]:
            try:
                async with Bot(cfg["token"]) as tb:
                    me = await tb.get_me()
                    good, m = await check_channel(tb, me.id, cid, need_post=(awaiting == "dest"))
                note = "\n✅ Bot ei channel e admin ache." if good else f"\n⚠️ {m}"
            except TelegramError:
                pass
        else:
            note = "\n(Bot Token dile ami admin check kore dekhabo.)"

        label = "Source" if awaiting == "source" else "Destination"
        await msg.reply_text(f"✅ {label} save hoyeche: {title or ''} ({cid}){note}")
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


async def post_shutdown(app: Application) -> None:
    workers = app.bot_data.get("workers")
    if workers:
        await workers.stop_all()


def start_health_server() -> None:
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
        raise SystemExit("BOT_TOKEN set kora nai (eta manager bot er token).")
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
    app.add_handler(CallbackQueryHandler(on_button))
    app.add_handler(MessageHandler(private & ~filters.COMMAND, on_message))

    start_health_server()
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
