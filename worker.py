"""
Per-user worker.

Every approved user gets a background task that runs with their own bot token:
when a new post appears in the user's source channel (and it matches the keywords,
or the user has no keywords), the bot posts it to the user's destination channel
with a button that links back to the original post.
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
    """With no keywords every message matches; otherwise any keyword must appear in the caption/text."""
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
    def __init__(self, notify: Callable[[int, str], Awaitable[None]]):
        self.notify = notify
        self.tasks: Dict[int, asyncio.Task] = {}
        self._last_notice: Dict[Tuple[int, str], float] = {}

    def is_running(self, user_id: int) -> bool:
        t = self.tasks.get(user_id)
        return t is not None and not t.done()

    def running_count(self) -> int:
        return sum(1 for t in self.tasks.values() if not t.done())

    async def start(self, user_id: int, drop_pending: bool = False) -> None:
        await self.stop(user_id)
        self.tasks[user_id] = asyncio.create_task(
            self._run(user_id, drop_pending), name=f"worker-{user_id}"
        )

    async def stop(self, user_id: int) -> None:
        task = self.tasks.pop(user_id, None)
        if task and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    async def stop_all(self) -> None:
        for uid in list(self.tasks):
            await self.stop(uid)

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

    async def _disable(self, user_id: int, text: str) -> None:
        db.update(user_id, enabled=0)
        try:
            await self.notify(user_id, text)
        except Exception:
            pass

    async def _run(self, user_id: int, drop_pending: bool) -> None:
        cfg = db.get_user(user_id)
        if not cfg or not cfg["token"] or cfg.get("status") != "approved":
            return

        bot = Bot(cfg["token"])
        initialized = False
        offset = None
        backoff = 1
        log.info("Worker started: user %s (@%s)", user_id, cfg.get("bot_username"))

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
                        allowed_updates=["channel_post"],
                    )
                    backoff = 1
                    for upd in updates:
                        offset = upd.update_id + 1
                        await self._handle(bot, user_id, upd)

                except asyncio.CancelledError:
                    raise
                except InvalidToken:
                    await self._disable(
                        user_id,
                        "⚠️ Your bot token no longer works (was it revoked?). "
                        "Send a new token and press Start again.",
                    )
                    return
                except Conflict:
                    await self._notice(
                        user_id,
                        "conflict",
                        "⚠️ Your bot is also being polled somewhere else (another server or script). "
                        "Stop it there so this one can work.",
                    )
                    await asyncio.sleep(30)
                except RetryAfter as e:
                    await asyncio.sleep(e.retry_after + 1)
                except TelegramError as e:
                    log.warning("User %s telegram error: %s", user_id, e)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60)
                except Exception:
                    log.exception("User %s worker unexpected error", user_id)
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 60)
        finally:
            try:
                await bot.shutdown()
            except Exception:
                pass
            log.info("Worker stopped: user %s", user_id)

    async def _post(self, bot: Bot, dest_id: int, msg, markup: InlineKeyboardMarkup) -> None:
        """Posts the message to the destination according to its type (keeping formatting)."""
        if msg.photo:
            extra = {}
            if getattr(msg, "show_caption_above_media", None):
                extra["show_caption_above_media"] = True
            if getattr(msg, "has_media_spoiler", None):
                extra["has_spoiler"] = True
            await bot.send_photo(
                chat_id=dest_id,
                photo=msg.photo[-1].file_id,
                caption=msg.caption,
                caption_entities=msg.caption_entities if msg.caption else None,
                reply_markup=markup,
                **extra,
            )
        elif msg.text:
            await bot.send_message(
                chat_id=dest_id,
                text=msg.text,
                entities=msg.entities,
                reply_markup=markup,
            )
        else:
            # video, document, audio, sticker, etc.: let Telegram copy it
            try:
                await bot.copy_message(
                    chat_id=dest_id,
                    from_chat_id=msg.chat_id,
                    message_id=msg.message_id,
                    reply_markup=markup,
                )
            except BadRequest as e:
                # If copying fails (e.g. protected content), fall back to the caption as text
                if msg.caption and not is_dest_problem(e):
                    await bot.send_message(
                        chat_id=dest_id,
                        text=msg.caption,
                        entities=msg.caption_entities,
                        reply_markup=markup,
                    )
                else:
                    raise

    async def _handle(self, bot: Bot, user_id: int, upd: Update) -> None:
        msg = upd.channel_post
        if msg is None:
            return

        cfg = db.get_user(user_id)
        if (
            not cfg
            or not cfg["enabled"]
            or cfg.get("status") != "approved"
            or msg.chat_id != cfg["source_id"]
        ):
            return
        if not matches(cfg, msg):
            return

        link = build_link(msg.chat, msg.message_id)
        label = (cfg["button_text"] or default_button_text())[:64]
        markup = InlineKeyboardMarkup(
            [[make_button(label, link, cfg.get("button_style"))]]
        )

        for _ in range(2):
            try:
                await self._post(bot, cfg["dest_id"], msg, markup)
                log.info("User %s: posted %s", user_id, link)
                return
            except RetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
            except (Forbidden, BadRequest) as e:
                if is_dest_problem(e):
                    await self._notice(
                        user_id,
                        "dest",
                        "⚠️ I could not post to your destination channel: "
                        f"{e.message}\n\nMake sure your bot is an admin of the destination channel "
                        "(with the Post Messages permission) and that the channel ID is correct. "
                        "Tap 'Check Setup' in the manager bot for details.",
                    )
                else:
                    log.info("User %s: message skipped (%s)", user_id, e)
                return
            except TelegramError as e:
                log.warning("User %s post error: %s", user_id, e)
                return
