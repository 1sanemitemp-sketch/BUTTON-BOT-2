"""
Per-bot worker.

Every bot that an approved user added and started gets a background task that runs with that
bot's own token: when a new post appears in one of the bot's source channels (and it matches the
keywords, or there are no keywords), the bot posts it to ALL of its destination channels
with a button that links back to the original post.

Edit Sync (optional): when a source post is edited (caption or text), the same edit is applied
to its copies in the destination channels.
"""

import asyncio
import logging
import os
import time
from typing import Awaitable, Callable, Dict, List, Optional, Tuple

from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import (
    BadRequest,
    Conflict,
    Forbidden,
    InvalidToken,
    RetryAfter,
    TelegramError,
)

import db

log = logging.getLogger("worker")

SEND_ATTEMPTS = 5  # tries per destination when Telegram says 'slow down' (flood limit)
NOTICE_COOLDOWN = 600  # send the same kind of error notice at most once per 10 minutes

DEST_PROBLEM_HINTS = (
    "chat not found",
    "not enough rights",
    "have no rights",
    "not a member",
    "need administrator",
    "chat_write_forbidden",
    "can't send",
    "cannot send",
)


def default_button_text() -> str:
    return os.getenv("BUTTON_TEXT", "Click to Watch").strip() or "Click to Watch"


def parse_keywords(text: str) -> List[str]:
    """'Blaze Ash, Toon World' -> ['Blaze Ash', 'Toon World'] (case-insensitive dedupe)."""
    seen = set()
    out = []
    for part in (text or "").split(","):
        k = part.strip()
        if k and k.lower() not in seen:
            seen.add(k.lower())
            out.append(k)
    return out


def matches(cfg: dict, msg) -> bool:
    """Only Posts (optional) keeps photo and text posts. With no keywords every remaining message matches;
    otherwise any keyword must appear in the caption/text."""
    if cfg.get("only_posts") and not (msg.photo or msg.text):
        return False  # "Only Posts": photo posts and text posts only, no videos/files/stickers
    kws = [k.lower() for k in parse_keywords(cfg.get("keywords") or "")]
    if not kws:
        return True
    text = (msg.caption or msg.text or "").lower()
    return any(k in text for k in kws)


def build_link(chat, message_id: int) -> str:
    if chat.username:
        return f"https://t.me/{chat.username}/{message_id}"
    chat_id = str(chat.id)
    chat_id = chat_id[4:] if chat_id.startswith("-100") else chat_id.lstrip("-")
    return f"https://t.me/c/{chat_id}/{message_id}"


def retry_secs(e) -> float:
    """Seconds to wait after a flood-limit error (works with int or timedelta)."""
    v = e.retry_after
    return (v.total_seconds() if hasattr(v, "total_seconds") else float(v)) + 1


def make_button(text: str, url: str, style: Optional[str] = None) -> InlineKeyboardButton:
    """style: None (default) | 'success' (green) | 'primary' (blue) | 'danger' (red)."""
    if style:
        try:
            return InlineKeyboardButton(text, url=url, style=style)
        except TypeError:
            log.warning("This python-telegram-bot version has no button style support (needs 22.7+)")
    return InlineKeyboardButton(text, url=url)


def is_dest_problem(e: TelegramError) -> bool:
    if isinstance(e, Forbidden):
        return True
    m = (e.message or "").lower()
    return any(h in m for h in DEST_PROBLEM_HINTS)


class WorkerManager:
    """Runs one polling task per bot (keyed by bot_id)."""

    def __init__(self, notify: Callable[[int, str], Awaitable[None]]):
        self.notify = notify  # notify(user_id, text): message from the manager bot to the owner
        self.tasks: Dict[int, asyncio.Task] = {}
        self._last_notice: Dict[Tuple[int, str], float] = {}

    def is_running(self, bot_id: int) -> bool:
        t = self.tasks.get(bot_id)
        return t is not None and not t.done()

    def running_count(self) -> int:
        return sum(1 for t in self.tasks.values() if not t.done())

    def running_for(self, user_id: int) -> int:
        return sum(1 for b in db.bots_of(user_id) if self.is_running(b["bot_id"]))

    async def start(self, bot_id: int, drop_pending: bool = False) -> None:
        await self.stop(bot_id)
        self.tasks[bot_id] = asyncio.create_task(
            self._run(bot_id, drop_pending), name=f"worker-{bot_id}"
        )

    async def stop(self, bot_id: int) -> None:
        task = self.tasks.pop(bot_id, None)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def stop_user(self, user_id: int) -> None:
        """Stops every bot of a user (muted or banned)."""
        for b in db.bots_of(user_id):
            await self.stop(b["bot_id"])

    async def start_user(self, user_id: int) -> None:
        """Starts every bot of a user that was running before (unmuted or unbanned)."""
        for b in db.bots_of(user_id):
            if b["enabled"] and b["sources"] and b["dests"]:
                await self.start(b["bot_id"])

    async def stop_all(self) -> None:
        for bid in list(self.tasks):
            await self.stop(bid)

    # ------------------------------------------------------------------ #

    async def _notice(self, user_id: int, key: str, text: str) -> None:
        now = time.time()
        if now - self._last_notice.get((user_id, key), 0) < NOTICE_COOLDOWN:
            return
        self._last_notice[(user_id, key)] = now
        try:
            await self.notify(user_id, text)
        except Exception:
            log.warning("Could not send a notice to user %s", user_id)

    async def _disable(self, bot_id: int, user_id: int, text: str) -> None:
        db.update_bot(bot_id, enabled=0)
        try:
            await self.notify(user_id, text)
        except Exception:
            pass

    async def _run(self, bot_id: int, drop_pending: bool) -> None:
        cfg = db.get_bot(bot_id)
        if not cfg or not cfg["token"] or cfg.get("owner_status") != "approved":
            return
        user_id = cfg["user_id"]
        tag = f"@{cfg['bot_username']}" if cfg.get("bot_username") else f"bot {bot_id}"

        bot = Bot(cfg["token"])
        initialized = False
        offset = None
        backoff = 1
        log.info("Worker started: %s (bot %s, user %s)", tag, bot_id, user_id)

        try:
            while True:
                try:
                    if not initialized:
                        await bot.initialize()
                        # getUpdates does not work while a webhook is set
                        await bot.delete_webhook(drop_pending_updates=drop_pending)
                        drop_pending = False
                        initialized = True

                    updates = await bot.get_updates(
                        offset=offset,
                        timeout=30,
                        read_timeout=45,
                        allowed_updates=["channel_post", "edited_channel_post"],
                    )
                    backoff = 1
                    for upd in updates:
                        offset = upd.update_id + 1
                        await self._handle(bot, bot_id, upd)

                except asyncio.CancelledError:
                    raise
                except InvalidToken:
                    await self._disable(
                        bot_id,
                        user_id,
                        f"⚠️ The token of {tag} no longer works (was it revoked?). "
                        "Remove that bot and add it again with a new token.",
                    )
                    return
                except Conflict:
                    await self._notice(
                        user_id,
                        f"{bot_id}:conflict",
                        f"⚠️ {tag} is also being polled somewhere else (another server or script). "
                        "Stop it there so this one can work.",
                    )
                    await asyncio.sleep(30)
                except RetryAfter as e:
                    await asyncio.sleep(retry_secs(e))
                except TelegramError as e:
                    log.warning("%s telegram error: %s", tag, e)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60)
                except Exception:
                    log.exception("%s worker unexpected error", tag)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60)
        finally:
            try:
                await bot.shutdown()
            except Exception:
                pass
            log.info("Worker stopped: %s", tag)

    async def _post(self, bot: Bot, dest_id: int, msg, markup: InlineKeyboardMarkup) -> int:
        """Posts the message to the destination according to its type (keeping formatting).

        Returns the message id of the new post in the destination."""
        if msg.photo:
            extra = {}
            if getattr(msg, "show_caption_above_media", None):
                extra["show_caption_above_media"] = True
            if getattr(msg, "has_media_spoiler", None):
                extra["has_spoiler"] = True
            sent = await bot.send_photo(
                chat_id=dest_id,
                photo=msg.photo[-1].file_id,
                caption=msg.caption,
                caption_entities=msg.caption_entities if msg.caption else None,
                reply_markup=markup,
                **extra,
            )
            return sent.message_id
        if msg.text:
            sent = await bot.send_message(
                chat_id=dest_id,
                text=msg.text,
                entities=msg.entities,
                reply_markup=markup,
            )
            return sent.message_id
        # video, document, audio, sticker, etc.: let Telegram copy it
        try:
            sent = await bot.copy_message(
                chat_id=dest_id,
                from_chat_id=msg.chat_id,
                message_id=msg.message_id,
                reply_markup=markup,
            )
            return sent.message_id
        except BadRequest as e:
            # If copying fails (e.g. protected content), fall back to the caption as text
            if msg.caption and not is_dest_problem(e):
                sent = await bot.send_message(
                    chat_id=dest_id,
                    text=msg.caption,
                    entities=msg.caption_entities,
                    reply_markup=markup,
                )
                return sent.message_id
            raise

    def _markup(self, cfg: dict, msg) -> InlineKeyboardMarkup:
        link = build_link(msg.chat, msg.message_id)
        label = (cfg["button_text"] or default_button_text())[:64]
        return InlineKeyboardMarkup([[make_button(label, link, cfg.get("button_style"))]])

    async def _send_to_dest(self, bot: Bot, bot_id: int, cfg: dict, msg, dest: dict, markup) -> None:
        user_id = cfg["user_id"]
        tag = f"@{cfg['bot_username']}" if cfg.get("bot_username") else f"bot {bot_id}"
        dest_id = dest["id"]
        name = dest.get("title") or dest_id
        for _ in range(SEND_ATTEMPTS):
            try:
                new_id = await self._post(bot, dest_id, msg, markup)
                db.add_post(
                    bot_id, msg.chat_id, msg.message_id, dest_id, new_id,
                    (msg.caption or msg.text or ""),
                )
                log.info("%s: posted %s -> %s", tag, build_link(msg.chat, msg.message_id), dest_id)
                return
            except RetryAfter as e:
                await asyncio.sleep(retry_secs(e))
            except (Forbidden, BadRequest) as e:
                if is_dest_problem(e):
                    await self._notice(
                        user_id,
                        f"{bot_id}:dest{dest_id}",
                        f"⚠️ {tag} could not post to your destination channel {name}: "
                        f"{e.message}\n\nMake sure your bot is an admin of that channel "
                        "(with the Post Messages permission) and that the channel ID is correct. "
                        "Tap 'Check Setup' in the manager bot for details.",
                    )
                else:
                    log.info("%s: message skipped (%s)", tag, e)
                return
            except TelegramError as e:
                log.warning("%s post error: %s", tag, e)
                return

    async def _sync_edit(self, bot: Bot, bot_id: int, cfg: dict, msg) -> None:
        """The source post was edited: apply the same edit to its copies."""
        rows = db.posts_for_source(bot_id, msg.chat_id, msg.message_id)
        if not rows:
            return
        markup = self._markup(cfg, msg)
        for r in rows:
            for _ in range(2):
                try:
                    if msg.text:
                        await bot.edit_message_text(
                            chat_id=r["dest_chat"],
                            message_id=r["dest_msg"],
                            text=msg.text,
                            entities=msg.entities,
                            reply_markup=markup,
                        )
                    else:
                        await bot.edit_message_caption(
                            chat_id=r["dest_chat"],
                            message_id=r["dest_msg"],
                            caption=msg.caption or "",
                            caption_entities=msg.caption_entities,
                            reply_markup=markup,
                        )
                    log.info("bot %s: edit synced to %s", bot_id, r["dest_chat"])
                    break
                except RetryAfter as e:
                    await asyncio.sleep(retry_secs(e))
                except BadRequest as e:
                    if "not modified" not in (e.message or "").lower():
                        log.info("bot %s: edit not applied (%s)", bot_id, e)
                    break
                except TelegramError as e:
                    log.warning("bot %s edit error: %s", bot_id, e)
                    break

    async def _handle(self, bot: Bot, bot_id: int, upd: Update) -> None:
        is_edit = upd.edited_channel_post is not None
        msg = upd.edited_channel_post or upd.channel_post
        if msg is None:
            return

        cfg = db.get_bot(bot_id)
        if not cfg or not cfg["enabled"] or cfg.get("owner_status") != "approved":
            return
        if msg.chat_id not in {s["id"] for s in cfg["sources"]} or not cfg["dests"]:
            return

        if is_edit:
            if cfg["edit_sync"]:
                await self._sync_edit(bot, bot_id, cfg, msg)
            return

        if not matches(cfg, msg):
            return

        markup = self._markup(cfg, msg)
        # All destinations at the same time (each channel has its own flood limit).
        # Posts are still handled one after another, in the order they arrived.
        results = await asyncio.gather(
            *(self._send_to_dest(bot, bot_id, cfg, msg, d, markup) for d in cfg["dests"]),
            return_exceptions=True,
        )
        for r in results:
            if isinstance(r, Exception) and not isinstance(r, asyncio.CancelledError):
                log.warning("bot %s: posting failed: %r", bot_id, r)
