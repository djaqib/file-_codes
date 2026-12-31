import asyncio
import io
import re
import time
import uuid
import zipfile
from urllib.parse import quote

from telegram import (
    Update,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    InputFile,
    InputMediaPhoto,
    InputMediaVideo,
)
from telegram.ext import ContextTypes
from telegram.error import TimedOut, RetryAfter, BadRequest

import db
from config import VAULT_CHANNEL_ID
from utils import restricted, file_type_and_id, is_expired, back_to_menu_keyboard, md

SEND_METHOD = {
    "photo": "send_photo",
    "video": "send_video",
    "document": "send_document",
    "animation": "send_animation",
    "audio": "send_audio",
    "voice": "send_voice",
}

PAGE_SIZE = 10
JUMP_SIZE = 30
FLOOD_DELAY = 3.5
ALBUM_DELAY = 0.25
ALBUM_MAX_SIZE = 10

# ---------- ZIP limits (Render RAM safety & Bot API get_file limits) ----------
ZIP_MAX_ITEMS = 75
ZIP_MAX_BYTES = 45 * 1024 * 1024  # 45 MB uncompressed guard

# ---------- Dead-file scan settings ----------
SCAN_DELAY = 0.15
SCAN_MAX_ITEMS_PER_RUN = 400

# ---------- upload pacing & flood-wait coordination ----------
UPLOAD_DELAY = 1.2
MAX_UPLOAD_RETRIES = 5
_vault_lock = asyncio.Lock()
_vault_cooldown_until = 0.0
_vault_notice_until = 0.0
_chat_cooldown_until: dict[int, float] = {}

# ---------- mid-batch /stop abort state ----------
_stopped_sessions: dict[int, set[int]] = {}
_stop_notice_shown: set[tuple[int, int]] = set()


def request_stop_uploads(owner_id: int, session_id: int | None):
    """Call from /stop so queued uploads in a huge batch are dropped immediately."""
    if session_id is None:
        return
    _stopped_sessions.setdefault(owner_id, set()).add(session_id)


def clear_stop_uploads(owner_id: int, session_id: int | None = None):
    if session_id is None:
        _stopped_sessions.pop(owner_id, None)
        return
    bucket = _stopped_sessions.get(owner_id)
    if bucket:
        bucket.discard(session_id)


def _is_upload_stopped(owner_id: int, session_id: int) -> bool:
    return session_id in _stopped_sessions.get(owner_id, set())


# ---------- milestone progress confirmations ----------
PROGRESS_MILESTONE = 25
UPLOAD_BATCH_DELAY = 4.0
_pending_uploads = {}


async def _emit_progress_message(context: ContextTypes.DEFAULT_TYPE, chat_id: int, final: bool = False):
    pending = _pending_uploads.get(chat_id)
    if not pending:
        return

    count = pending["count"]
    session_id = pending.get("session_id")
    progress_msg_id = pending.get("progress_msg_id")

    if count <= 0 and not final:
        return

    total_in_session = None
    if session_id is not None:
        try:
            total_in_session = len(db.get_items(session_id))
        except Exception:
            total_in_session = None

    if final:
        del _pending_uploads[chat_id]
        if total_in_session is not None:
            text = f"🛑 Session stopped — total saved: {total_in_session} item{'s' if total_in_session != 1 else ''}."
        else:
            text = "🛑 Session stopped."
    else:
        pending["count"] = 0
        if total_in_session is not None:
            text = f"⏳ Progress: +{count} saved (total in session: {total_in_session})."
        else:
            text = f"⏳ Progress: +{count} saved."

    for _ in range(2):
        try:
            if progress_msg_id and not final:
                await context.bot.edit_message_text(chat_id=chat_id, message_id=progress_msg_id, text=text)
            else:
                sent = await context.bot.send_message(chat_id=chat_id, text=text)
                if not final and chat_id in _pending_uploads:
                    _pending_uploads[chat_id]["progress_msg_id"] = sent.message_id
            return
        except RetryAfter as e:
            await asyncio.sleep(float(e.retry_after) + 1.0)
        except Exception:
            if progress_msg_id and not final:
                progress_msg_id = None
            else:
                return


async def _send_batched_confirmation(context: ContextTypes.DEFAULT_TYPE):
    chat_id = context.job.data["chat_id"]
    pending = _pending_uploads.get(chat_id)
    if not pending:
        return
    if pending["count"] < PROGRESS_MILESTONE:
        return
    await _emit_progress_message(context, chat_id, final=False)


async def flush_upload_progress(context: ContextTypes.DEFAULT_TYPE, chat_id: int):
    pending = _pending_uploads.get(chat_id)
    if not pending:
        return
    if pending.get("job"):
        pending["job"].schedule_removal()
        pending["job"] = None
    await _emit_progress_message(context, chat_id, final=True)


def _schedule_upload_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE, session_id: int):
    chat_id = update.effective_chat.id
    if chat_id not in _pending_uploads:
        _pending_uploads[chat_id] = {
            "count": 0,
            "job": None,
            "session_id": session_id,
            "progress_msg_id": None,
        }
    pending = _pending_uploads[chat_id]
    pending["count"] += 1
    pending["session_id"] = session_id

    if pending["count"] >= PROGRESS_MILESTONE:
        if pending["job"]:
            pending["job"].schedule_removal()
            pending["job"] = None
        if context.job_queue:
            pending["job"] = context.job_queue.run_once(
                _send_batched_confirmation,
                0.5,
                data={"chat_id": chat_id},
            )
    else:
        if pending["job"]:
            pending["job"].schedule_removal()
        if context.job_queue:
            pending["job"] = context.job_queue.run_once(
                _send_batched_confirmation,
                UPLOAD_BATCH_DELAY,
                data={"chat_id": chat_id},
            )
# -----------------------------------------------


async def _wait_for_vault_cooldown(message, retry_after: float):
    global _vault_cooldown_until, _vault_notice_until
    now = time.monotonic()
    until = now + retry_after + 1.5
    if until > _vault_cooldown_until:
        _vault_cooldown_until = until

    if now >= _vault_notice_until:
        _vault_notice_until = now + max(15.0, retry_after)
        try:
            await message.reply_text(
                f"⏳ Vault rate limited — pausing uploads for ~{int(retry_after + 1)}s..."
            )
        except Exception:
            pass

    sleep_for = max(0.0, _vault_cooldown_until - time.monotonic())
    if sleep_for > 0:
        await asyncio.sleep(sleep_for)


async def _reply(update: Update, text: str, **kwargs):
    if update.callback_query:
        await update.callback_query.message.reply_text(text, **kwargs)
    else:
        await update.message.reply_text(text, **kwargs)


@restricted
async def handle_upload(update: Update, context: ContextTypes.DEFAULT_TYPE):
    owner_id = update.effective_user.id
    message = update.message

    file_type, file_id, file_unique_id = file_type_and_id(message)
    if not file_type:
        return

    settings = db.get_settings(owner_id)

    if file_type == "photo" and not settings["accept_photos_enabled"]:
        await message.reply_text("🚫 Photo uploads are currently disabled in /settings.")
        return
    if file_type == "document" and not settings["accept_documents_enabled"]:
        await message.reply_text("🚫 Document uploads are currently disabled in /settings.")
        return

    session = db.get_active_session(owner_id)
    if not session:
        if _stopped_sessions.get(owner_id):
            return
        session = db.create_session(owner_id)
        await message.reply_text(
            f"📥 No open session — started one automatically "
            f"(code `{session['code']}`). Send /stop when done.",
            parse_mode="Markdown",
        )

    if _is_upload_stopped(owner_id, session["id"]):
        notice_key = (owner_id, session["id"])
        if notice_key not in _stop_notice_shown:
            _stop_notice_shown.add(notice_key)
            try:
                await message.reply_text("🛑 Stopped — skipping remaining queued uploads.")
            except Exception:
                pass
        return

    if settings["dedup_enabled"] and file_unique_id and db.is_duplicate_in_session(session["id"], file_unique_id):
        await message.reply_text("⚠️ Duplicate — already in this session, skipped.")
        return

    caption = message.caption if settings["captions_enabled"] else None

    send = getattr(context.bot, SEND_METHOD[file_type])
    vault_message = None

    async with _vault_lock:
        if _is_upload_stopped(owner_id, session["id"]):
            return

        for attempt in range(MAX_UPLOAD_RETRIES):
            remaining = _vault_cooldown_until - time.monotonic()
            if remaining > 0:
                await asyncio.sleep(remaining)

            try:
                vault_message = await send(
                    chat_id=VAULT_CHANNEL_ID,
                    **{file_type: file_id},
                    caption=caption,
                )
                await asyncio.sleep(UPLOAD_DELAY)
                break
            except TimedOut:
                if attempt == MAX_UPLOAD_RETRIES - 1:
                    await message.reply_text(
                        "⚠️ Upload timed out — file too large or connection too slow. Try again later."
                    )
                    return
                await asyncio.sleep(5 * (attempt + 1))
            except RetryAfter as e:
                if attempt == MAX_UPLOAD_RETRIES - 1:
                    await message.reply_text("⚠️ Still rate limited after retries. Try again in a minute.")
                    return
                await _wait_for_vault_cooldown(message, float(e.retry_after))

    if vault_message is None:
        await message.reply_text("⚠️ Upload failed after multiple retries. Please try again later.")
        return

    db.add_item(
        session["id"],
        VAULT_CHANNEL_ID,
        vault_message.message_id,
        file_type,
        caption,
        file_unique_id,
        file_id=file_id,
    )
    _schedule_upload_confirmation(update, context, session["id"])


@restricted
async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    owner_id = update.effective_user.id
    message = update.message
    settings = db.get_settings(owner_id)

    if not settings["accept_text_enabled"]:
        return

    session = db.get_active_session(owner_id)
    if not session:
        if _stopped_sessions.get(owner_id):
            return
        session = db.create_session(owner_id)
        await message.reply_text(
            f"📥 No open session — started one automatically "
            f"(code `{session['code']}`). Send /stop when done.",
            parse_mode="Markdown",
        )

    if _is_upload_stopped(owner_id, session["id"]):
        return

    vault_message = None
    async with _vault_lock:
        if _is_upload_stopped(owner_id, session["id"]):
            return

        for attempt in range(MAX_UPLOAD_RETRIES):
            remaining = _vault_cooldown_until - time.monotonic()
            if remaining > 0:
                await asyncio.sleep(remaining)

            try:
                vault_message = await context.bot.send_message(chat_id=VAULT_CHANNEL_ID, text=message.text)
                await asyncio.sleep(UPLOAD_DELAY)
                break
            except TimedOut:
                if attempt == MAX_UPLOAD_RETRIES - 1:
                    await message.reply_text("⚠️ Upload timed out. Please try again later.")
                    return
                await asyncio.sleep(2 * (attempt + 1))
            except RetryAfter as e:
                if attempt == MAX_UPLOAD_RETRIES - 1:
                    await message.reply_text("⚠️ Still rate limited after retries. Try again in a minute.")
                    return
                await _wait_for_vault_cooldown(message, float(e.retry_after))

    if vault_message is None:
        await message.reply_text("⚠️ Failed to save text. Please try again.")
        return

    db.add_item(session["id"], VAULT_CHANNEL_ID, vault_message.message_id, "text", message.text, None)
    _schedule_upload_confirmation(update, context, session["id"])


@restricted
async def auto_open(update: Update, context: ContextTypes.DEFAULT_TYPE):
    code = update.message.text.strip().split()[0]
    await send_share_card(update, context, code)


def build_pagination_keyboard(code: str, page: int, total_pages: int, file_filter: str = "all") -> InlineKeyboardMarkup:
    rows = []
    if total_pages > 1:
        nav_row = []
        if page > 1:
            nav_row.append(InlineKeyboardButton("◀", callback_data=f"page:{code}:{page-1}"))

        window = 1
        start = max(1, page - window)
        end = min(total_pages, page + window)

        if start > 1:
            nav_row.append(InlineKeyboardButton("1", callback_data=f"page:{code}:1"))
            if start > 2:
                nav_row.append(InlineKeyboardButton("…", callback_data="noop"))
        for p in range(start, end + 1):
            label = f"·{p}·" if p == page else str(p)
            nav_row.append(InlineKeyboardButton(label, callback_data=f"page:{code}:{p}"))
        if end < total_pages:
            if end < total_pages - 1:
                nav_row.append(InlineKeyboardButton("…", callback_data="noop"))
            nav_row.append(InlineKeyboardButton(str(total_pages), callback_data=f"page:{code}:{total_pages}"))

        if page < total_pages:
            nav_row.append(InlineKeyboardButton("▶", callback_data=f"page:{code}:{page+1}"))

        rows.append(nav_row)

        if total_pages > 50:
            jump_row = []
            if page > JUMP_SIZE:
                jump_row.append(InlineKeyboardButton(f"«{JUMP_SIZE}", callback_data=f"page:{code}:{max(1, page - JUMP_SIZE)}"))
            if page + JUMP_SIZE <= total_pages:
                jump_row.append(InlineKeyboardButton(f"{JUMP_SIZE}»", callback_data=f"page:{code}:{min(total_pages, page + JUMP_SIZE)}"))
            if jump_row:
                rows.append(jump_row)

    filter_row = [
        InlineKeyboardButton(("·All·" if file_filter == "all" else "All"), callback_data=f"filter:{code}:all"),
        InlineKeyboardButton(("·Photos·" if file_filter == "photo" else "Photos"), callback_data=f"filter:{code}:photo"),
        InlineKeyboardButton(("·Videos·" if file_filter == "video" else "Videos"), callback_data=f"filter:{code}:video"),
        InlineKeyboardButton(("·Docs·" if file_filter == "document" else "Docs"), callback_data=f"filter:{code}:document"),
    ]
    rows.append(filter_row)
    return InlineKeyboardMarkup(rows)


async def _copy_single_with_retry(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, item: dict, notified_ref: list):
    for attempt in range(3):
        chat_wait = _chat_cooldown_until.get(chat_id, 0.0) - time.monotonic()
        if chat_wait > 0:
            await asyncio.sleep(chat_wait)

        try:
            copied = await context.bot.copy_message(
                chat_id=chat_id,
                from_chat_id=item["vault_chat_id"],
                message_id=item["vault_message_id"],
                caption="",
            )
            try:
                db.add_delivered_item(item["id"], chat_id, copied.message_id)
            except Exception:
                pass
            return
        except RetryAfter as e:
            wait_time = float(e.retry_after) + 1.5
            _chat_cooldown_until[chat_id] = time.monotonic() + wait_time
            if not notified_ref[0]:
                notified_ref[0] = True
                try:
                    await _reply(update, f"⏳ Rate limited — waiting {int(wait_time)}s before continuing delivery...")
                except Exception:
                    pass
            await asyncio.sleep(wait_time)
        except TimedOut:
            if attempt == 2:
                await _reply(update, "⚠️ Delivery timed out. Skipping item...")
                return
            await asyncio.sleep(2 * (attempt + 1))


async def _send_media_group_with_retry(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    batch: list[dict],
    notified_ref: list,
):
    media = []
    for b_item in batch:
        file_id = b_item.get("file_id")
        if not file_id:
            return False
        if b_item["file_type"] == "photo":
            media.append(InputMediaPhoto(media=file_id))
        elif b_item["file_type"] == "video":
            media.append(InputMediaVideo(media=file_id))
        else:
            return False

    for attempt in range(3):
        chat_wait = _chat_cooldown_until.get(chat_id, 0.0) - time.monotonic()
        if chat_wait > 0:
            await asyncio.sleep(chat_wait)

        try:
            sent_messages = await context.bot.send_media_group(chat_id=chat_id, media=media)
            for b_item, msg in zip(batch, sent_messages):
                try:
                    db.add_delivered_item(b_item["id"], chat_id, msg.message_id)
                except Exception:
                    pass
            return True
        except RetryAfter as e:
            wait_time = float(e.retry_after) + 1.5
            _chat_cooldown_until[chat_id] = time.monotonic() + wait_time
            if not notified_ref[0]:
                notified_ref[0] = True
                try:
                    await _reply(update, f"⏳ Rate limited — waiting {int(wait_time)}s before continuing delivery...")
                except Exception:
                    pass
            await asyncio.sleep(wait_time)
        except TimedOut:
            if attempt == 2:
                return False
            await asyncio.sleep(2 * (attempt + 1))
        except Exception:
            return False

    return False


async def _send_page(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    session: dict,
    code: str,
    page: int,
    file_filter: str = "all",
):
    all_items = db.get_items_by_type(session["id"], file_filter)
    total = len(all_items)
    if total == 0:
        await _reply(update, f"No items matching filter `{md(file_filter)}` in this session.", parse_mode="Markdown")
        return

    total_pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(1, min(page, total_pages))
    start = (page - 1) * PAGE_SIZE
    chunk = all_items[start:start + PAGE_SIZE]

    owner_id = update.effective_user.id
    settings = db.get_settings(owner_id)
    chat_id = update.effective_chat.id

    groupable_types = {"photo", "video"}
    idx = 0
    notified_ref = [False]

    while idx < len(chunk):
        item = chunk[idx]

        if idx > 0:
            await asyncio.sleep(FLOOD_DELAY)

        if settings["album_grouping"] and item["file_type"] in groupable_types:
            batch = []
            while (
                idx < len(chunk)
                and len(batch) < ALBUM_MAX_SIZE
                and chunk[idx]["file_type"] in groupable_types
            ):
                batch.append(chunk[idx])
                idx += 1

            if len(batch) >= 2 and all(b.get("file_id") for b in batch):
                grouped_ok = await _send_media_group_with_retry(
                    update, context, chat_id, batch, notified_ref
                )
                if grouped_ok:
                    continue

            for b_idx, b_item in enumerate(batch):
                if b_idx > 0:
                    await asyncio.sleep(ALBUM_DELAY)
                await _copy_single_with_retry(update, context, chat_id, b_item, notified_ref)
        else:
            await _copy_single_with_retry(update, context, chat_id, item, notified_ref)
            idx += 1

    keyboard = build_pagination_keyboard(code, page, total_pages, file_filter=file_filter)
    filter_label = "" if file_filter == "all" else f" [{file_filter}]"
    text = f"Page {page}/{total_pages}{filter_label} — items {start + 1}–{min(start + PAGE_SIZE, total)} of {total}"
    await _reply(update, text, reply_markup=keyboard)


@restricted
async def page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    _, code, page_str = query.data.split(":", 2)
    session = db.get_session_by_code(code)
    if not session:
        await query.message.reply_text("No session found with that code.")
        return
    if is_expired(session):
        await query.message.reply_text("This share has expired.")
        return
    active_filter = context.user_data.get(f"filter:{code}", "all")
    await _send_page(update, context, session, code, int(page_str), file_filter=active_filter)


@restricted
async def filter_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    parts = query.data.split(":", 2)
    if len(parts) < 3:
        return
    _, code, file_filter = parts
    file_filter = file_filter.strip().lower()
    session = db.get_session_by_code(code)
    if not session:
        await query.message.reply_text("No session found with that code.")
        return
    if is_expired(session):
        await query.message.reply_text("This share has expired.")
        return
    context.user_data[f"filter:{code}"] = file_filter
    await _send_page(update, context, session, code, page=1, file_filter=file_filter)


@restricted
async def noop_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()


async def deliver_session(update: Update, context: ContextTypes.DEFAULT_TYPE, code: str = None, password: str = None):
    if code is None:
        if not context.args:
            await _reply(update, "Usage: /open <code> [password]")
            return
        code = context.args[0]
        password = context.args[1] if len(context.args) > 1 else None

    session = db.get_session_by_code(code)
    if not session:
        await _reply(update, "No session found with that code.")
        return

    if is_expired(session):
        await _reply(update, "This share has expired.")
        return

    if session["password_hash"]:
        if not password or db.hash_password(password) != session["password_hash"]:
            await _reply(update, "This share is password protected. Usage: /open <code> <password>")
            return

    limit = session["download_limit"]
    if limit and session["downloads_used"] >= limit:
        await _reply(update, "This share has hit its download limit.")
        return

    items = db.get_items(session["id"])
    if not items:
        await _reply(update, "This session has no items.")
        return

    updated = db.increment_downloads(session["id"])
    if not updated:
        await _reply(update, "This share has hit its download limit.")
        return

    try:
        await _send_page(update, context, session, code, page=1)
    except Exception:
        await _reply(update, "⚠️ Delivery failed. Please try again later.")
        raise


def build_share_card(session: dict, bot_username: str):
    items = db.get_items(session["id"])
    code = session["code"]
    label = session["label"] or "Untitled"
    expires = session["expires_at"] or "never"
    limit = session["download_limit"]
    downloads_str = f"{session['downloads_used']}/{limit}" if limit else str(session["downloads_used"])

    text = (
        f"📦 *{md(label)}*\n"
        f"──────────\n"
        f"▸ Items — {len(items)}\n"
        f"▸ Expires — {expires}\n"
        f"▸ Downloads — {downloads_str}\n"
        f"▸ Code — {md(code)}\n"
        f"▸ 🔗 t.me/{md(bot_username)}?start={md(code)}\n"
        f"──────────\n"
        f"Open this share? ↓"
    )
    keyboard = InlineKeyboardMarkup([[
        InlineKeyboardButton("📧 Open", callback_data=f"open_share:{code}"),
        InlineKeyboardButton("❌ Cancel", callback_data="cancel_share"),
    ]])
    return text, keyboard


async def send_share_card(update: Update, context: ContextTypes.DEFAULT_TYPE, code: str):
    owner_id = update.effective_user.id
    session = db.get_session_by_code(code)
    if not session or session["owner_id"] != owner_id:
        await _reply(update, "Session not found.")
        return
    bot = await context.bot.get_me()
    text, keyboard = build_share_card(session, bot.username)
    await _reply(update, text, parse_mode="Markdown", reply_markup=keyboard)


async def open_share_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    code = query.data.split(":", 1)[1]
    await deliver_session(update, context, code=code)


async def cancel_share_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    await query.edit_message_text("Cancelled.")


def build_management_card(session: dict, bot_username: str, saved: bool = False):
    items = db.get_items(session["id"])
    code = session["code"]
    label = session["label"] or "Untitled"
    header = f"✅ *{md(label)} saved*" if saved else f"📦 *{md(label)}*"

    text = (
        f"{header}\n"
        f"──────────\n"
        f"▸ Items — {len(items)}\n"
        f"▸ Code — {md(code)}\n"
        f"▸ 🔗 t.me/{md(bot_username)}?start={md(code)}\n"
        f"──────────\n"
        f"Share the link, or manage it below ↓"
    )
    share_url = f"https://t.me/share/url?url={quote(f'https://t.me/{bot_username}?start={code}')}"
    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton("📁 Open", callback_data=f"open_share:{code}"),
         InlineKeyboardButton("ℹ️ Info", callback_data=f"card_info:{code}")],
        [InlineKeyboardButton("↗️ Share link", url=share_url)],
        [InlineKeyboardButton("✏️ Edit", callback_data=f"card_edit:{code}"),
         InlineKeyboardButton("🗑 Delete", callback_data=f"card_delete:{code}")],
    ])
    return text, keyboard


async def send_management_card(update: Update, context: ContextTypes.DEFAULT_TYPE, code: str, saved: bool = False):
    owner_id = update.effective_user.id
    session = db.get_session_by_code(code)
    if not session or session["owner_id"] != owner_id:
        await _reply(update, "Session not found.")
        return
    bot = await context.bot.get_me()
    text, keyboard = build_management_card(session, bot.username, saved=saved)
    await update.effective_message.reply_text(
        text, parse_mode="Markdown", reply_markup=keyboard, disable_web_page_preview=False
    )


async def card_view_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    code = query.data.split(":", 1)[1]
    await send_management_card(update, context, code, saved=False)


async def card_info_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    code = query.data.split(":", 1)[1]
    owner_id = update.effective_user.id
    session = db.get_session_by_code(code)
    if not session or session["owner_id"] != owner_id:
        await query.message.reply_text("Session not found.")
        return
    items = db.get_items(session["id"])
    tags = db.get_tags(session["id"])
    limit = session["download_limit"]
    limit_str = f"{session['downloads_used']}/{limit}" if limit else "unlimited"
    lock_str = "yes" if session["password_hash"] else "no"
    await query.message.reply_text(
        f"ℹ️ *Session Info*\n\n"
        f"Code: `{code}`\n"
        f"Label: {md(session['label']) if session['label'] else '(none)'}\n"
        f"Description: {md(session['description']) if session['description'] else '(none)'}\n"
        f"Items: {len(items)}\n"
        f"Tags: {md(', '.join(tags)) if tags else '(none)'}\n"
        f"Password protected: {lock_str}\n"
        f"Downloads used: {limit_str}\n"
        f"Expires: {session['expires_at'] or 'never'}\n"
        f"Status: {session['status']}",
        parse_mode="Markdown",
    )


async def card_edit_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    code = query.data.split(":", 1)[1]
    owner_id = update.effective_user.id
    session = db.get_session_by_code(code)
    if not session or session["owner_id"] != owner_id:
        await query.message.reply_text("Session not found.")
        return
    db.reopen_session(owner_id, session["id"])
    clear_stop_uploads(owner_id, session["id"])
    await query.message.reply_text(f"Reopened `{code}`. Send more files, then /stop.", parse_mode="Markdown")


async def card_delete_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    code = query.data.split(":", 1)[1]
    owner_id = update.effective_user.id
    session = db.get_session_by_code(code)
    if not session or session["owner_id"] != owner_id:
        await query.message.reply_text("Session not found.")
        return
    db.delete_session(owner_id, session["id"])
    await query.edit_message_text(f"🗑 Deleted `{code}`.", parse_mode="Markdown")


async def cloud_view(update: Update, context: ContextTypes.DEFAULT_TYPE):
    owner_id = update.effective_user.id
    sessions = db.list_sessions(owner_id, limit=50)

    rows = []
    for s in sessions:
        marker = "🟢" if s["status"] == "open" else "⚪"
        label = s["label"] or "Untitled"
        rows.append([InlineKeyboardButton(f"{marker} {label} ({s['code']})", callback_data=f"card_view:{s['code']}")])
    rows.append([InlineKeyboardButton("◀ Menu", callback_data="menu:root")])
    keyboard = InlineKeyboardMarkup(rows)

    if not sessions:
        text = (
            "📁 *My Cloud*\n"
            "──────────\n\n"
            "Nothing here yet — tap 📥 New Upload!"
        )
    else:
        text = (
            "📁 *My Cloud*\n"
            "──────────\n\n"
            "Tap a session to manage it:"
        )
    await update.effective_message.reply_text(text, parse_mode="Markdown", reply_markup=keyboard)


@restricted
async def remove(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.message
    if not message.reply_to_message:
        await message.reply_text("Reply to a delivered item with /remove to delete it.")
        return

    forward_origin = message.reply_to_message.forward_origin
    if not forward_origin or not hasattr(forward_origin, "message_id"):
        await message.reply_text("Couldn't identify that item. /remove only works on delivered files.")
        return

    item = db.get_item_by_vault_message(forward_origin.message_id)
    if not item:
        await message.reply_text("Couldn't find that item in any session.")
        return

    session = db.get_session_by_id(item["session_id"])
    if not session or session["owner_id"] != update.effective_user.id:
        await message.reply_text("Not authorized to remove this item.")
        return

    db.delete_item(item["id"])
    await message.reply_text("🗑 Removed.")


def _safe_zip_name(index: int, item: dict, used_names: set[str]) -> str:
    ftype = item.get("file_type") or "item"
    ext_map = {
        "photo": ".jpg",
        "video": ".mp4",
        "animation": ".mp4",
        "audio": ".mp3",
        "voice": ".ogg",
        "text": ".txt",
        "document": ".bin",
    }
    ext = ext_map.get(ftype, "")
    base = f"{index:03d}_{ftype}{ext}"
    base = re.sub(r"[^A-Za-z0-9._-]", "_", base)
    if base not in used_names:
        used_names.add(base)
        return base
    stem = f"{index:03d}_{ftype}"
    n = 2
    while f"{stem}_{n}{ext}" in used_names:
        n += 1
    name = f"{stem}_{n}{ext}"
    used_names.add(name)
    return name


@restricted
async def zip_download(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await _reply(update, "Usage: /zip <code>")
        return

    code = context.args[0].strip()
    owner_id = update.effective_user.id
    session = db.get_session_by_code(code)
    if not session or session["owner_id"] != owner_id:
        await _reply(update, "Session not found.")
        return
    if is_expired(session):
        await _reply(update, "This share has expired.")
        return

    items = db.get_items(session["id"])
    if not items:
        await _reply(update, "This session has no items.")
        return

    status_msg = await _reply(update, f"📦 Building ZIP for `{md(code)}`...", parse_mode="Markdown")

    zip_buf = io.BytesIO()
    manifest_lines = [f"Session: {session['code']} ({session.get('label') or 'Untitled'})", ""]
    total_bytes = 0
    added_files = 0
    skipped_items = []
    used_names: set[str] = set()

    with zipfile.ZipFile(zip_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for idx, item in enumerate(items, start=1):
            if added_files >= ZIP_MAX_ITEMS:
                skipped_items.append(f"#{idx} ({item['file_type']}): hit {ZIP_MAX_ITEMS}-item ZIP cap")
                continue

            ftype = item["file_type"]
            if ftype == "text":
                content = (item.get("caption") or "").encode("utf-8")
                if total_bytes + len(content) > ZIP_MAX_BYTES:
                    skipped_items.append(f"#{idx} (text): ZIP size cap reached")
                    continue
                arcname = _safe_zip_name(idx, item, used_names)
                zf.writestr(arcname, content)
                manifest_lines.append(f"{arcname} <- text")
                total_bytes += len(content)
                added_files += 1
                continue

            file_id = item.get("file_id")
            if not file_id:
                skipped_items.append(f"#{idx} ({ftype}): missing file_id")
                continue

            try:
                tg_file = await context.bot.get_file(file_id)
                data = bytes(await tg_file.download_as_bytearray())
            except Exception as exc:
                skipped_items.append(f"#{idx} ({ftype}): download failed ({type(exc).__name__})")
                continue

            if total_bytes + len(data) > ZIP_MAX_BYTES:
                skipped_items.append(f"#{idx} ({ftype}): ZIP size cap reached")
                continue

            arcname = _safe_zip_name(idx, item, used_names)
            zf.writestr(arcname, data)
            manifest_lines.append(f"{arcname} <- {ftype}")
            total_bytes += len(data)
            added_files += 1

        if skipped_items:
            manifest_lines.append("")
            manifest_lines.append("Skipped:")
            manifest_lines.extend(f"- {line}" for line in skipped_items)
        zf.writestr("manifest.txt", "\n".join(manifest_lines).encode("utf-8"))

    zip_buf.seek(0)
    filename = f"{session['code']}.zip"

    try:
        await update.effective_message.reply_document(
            document=InputFile(zip_buf, filename=filename),
            caption=f"📦 {added_files} file(s) archived"
            + (f", {len(skipped_items)} skipped (see manifest.txt)." if skipped_items else "."),
        )
    except Exception:
        await _reply(update, "⚠️ Failed to send ZIP (it may exceed Telegram's upload limit).")
    finally:
        if status_msg:
            try:
                await status_msg.delete()
            except Exception:
                pass


# ---------- Dead-file scanner (/scan) ----------
async def _probe_item_alive(context: ContextTypes.DEFAULT_TYPE, item: dict) -> tuple[str, str]:
    """Return ('alive', '') | ('dead', reason) | ('skipped', reason)."""
    ftype = item.get("file_type")
    if ftype == "text":
        return "skipped", "text item"

    file_id = item.get("file_id")
    if not file_id:
        return "dead", "missing file_id"

    for attempt in range(3):
        try:
            await context.bot.get_file(file_id)
            return "alive", ""
        except RetryAfter as e:
            await asyncio.sleep(float(e.retry_after) + 1.0)
        except BadRequest as e:
            msg = str(e).lower()
            if "too big" in msg or "file is too big" in msg:
                return "skipped", "file >20MB (Bot API limit)"
            return "dead", str(e)
        except TimedOut:
            if attempt == 2:
                return "skipped", "timeout"
            await asyncio.sleep(1.5 * (attempt + 1))
        except Exception as exc:
            if attempt == 2:
                return "skipped", type(exc).__name__
            await asyncio.sleep(1.0)

    return "skipped", "unknown"


@restricted
async def scan_dead(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await _reply(update, "Usage: /scan <code>  (or `/scan all`)", parse_mode="Markdown")
        return

    target = context.args[0].strip()
    owner_id = update.effective_user.id

    if target.lower() == "all":
        sessions = db.list_sessions(owner_id, limit=200)
        scope_label = "all sessions"
    else:
        session = db.get_session_by_code(target)
        if not session or session["owner_id"] != owner_id:
            await _reply(update, "Session not found.")
            return
        sessions = [session]
        scope_label = f"`{md(session['code'])}`"

    items_to_check = []
    for s in sessions:
        for item in db.get_items(s["id"]):
            items_to_check.append((s["code"], item))

    if not items_to_check:
        await _reply(update, f"No items found in {scope_label}.", parse_mode="Markdown")
        return

    truncated = False
    if len(items_to_check) > SCAN_MAX_ITEMS_PER_RUN:
        items_to_check = items_to_check[:SCAN_MAX_ITEMS_PER_RUN]
        truncated = True

    status_msg = await _reply(
        update,
        f"🔍 Scanning {len(items_to_check)} item(s) in {scope_label}...",
        parse_mode="Markdown",
    )

    alive_count = 0
    skipped_count = 0
    dead_items = []

    for idx, (code, item) in enumerate(items_to_check):
        state, reason = await _probe_item_alive(context, item)
        if state == "alive":
            alive_count += 1
        elif state == "dead":
            dead_items.append((item["id"], code, item.get("file_type") or "item", reason))
        else:
            skipped_count += 1

        if idx > 0 and idx % 50 == 0 and status_msg:
            try:
                await status_msg.edit_text(
                    f"🔍 Scanning {idx}/{len(items_to_check)}... ({len(dead_items)} dead so far)"
                )
            except Exception:
                pass
        await asyncio.sleep(SCAN_DELAY)

    if status_msg:
        try:
            await status_msg.delete()
        except Exception:
            pass

    trunc_note = f"\n⚠️ Capped at {SCAN_MAX_ITEMS_PER_RUN} items per scan." if truncated else ""

    if not dead_items:
        await _reply(
            update,
            f"✅ Scan complete ({scope_label})\n"
            f"• Alive: {alive_count}\n"
            f"• Skipped (text/>20MB): {skipped_count}\n"
            f"• Dead: 0{trunc_note}",
            parse_mode="Markdown",
        )
        return

    token = uuid.uuid4().hex[:10]
    scans = context.user_data.setdefault("dead_scans", {})
    scans[token] = [item_id for item_id, _, _, _ in dead_items]
    if len(scans) > 10:
        oldest_key = next(iter(scans))
        scans.pop(oldest_key, None)

    preview_lines = [
        f"• #{item_id} (`{md(code)}`, {ftype}) — {md(reason)}"
        for item_id, code, ftype, reason in dead_items[:15]
    ]
    more_line = f"\n…and {len(dead_items) - 15} more." if len(dead_items) > 15 else ""

    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton(f"🗑 Remove {len(dead_items)} dead", callback_data=f"purge_dead:{token}:confirm"),
            InlineKeyboardButton("❌ Cancel", callback_data=f"purge_dead:{token}:cancel"),
        ]
    ])

    await _reply(
        update,
        f"⚠️ *Scan Results ({scope_label})*\n"
        f"• Alive: {alive_count}\n"
        f"• Skipped: {skipped_count}\n"
        f"• Dead: *{len(dead_items)}*\n\n"
        + "\n".join(preview_lines)
        + more_line
        + trunc_note,
        parse_mode="Markdown",
        reply_markup=keyboard,
    )


@restricted
async def purge_dead_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    parts = query.data.split(":")
    if len(parts) < 3:
        return

    _, token, action = parts[0], parts[1], parts[2]
    scans = context.user_data.get("dead_scans", {})
    item_ids = scans.pop(token, None)

    if action == "cancel":
        await query.edit_message_text("Cancelled dead-file cleanup.")
        return

    if not item_ids:
        await query.edit_message_text("Scan expired or already cleaned.")
        return

    deleted = 0
    for item_id in item_ids:
        if db.delete_item(item_id):
            deleted += 1

    await query.edit_message_text(f"🗑 Removed {deleted} dead item(s) from the database.")


# ---------- Bulk item deletion (/clean) ----------
CLEAN_PAGE_SIZE = 8


def _clean_key(code: str) -> str:
    return f"clean_sel:{code.upper()}"


def _build_clean_keyboard(code: str, items: list[dict], page: int, selected: set[int]) -> InlineKeyboardMarkup:
    total = len(items)
    total_pages = max(1, (total + CLEAN_PAGE_SIZE - 1) // CLEAN_PAGE_SIZE)
    page = max(1, min(page, total_pages))
    start = (page - 1) * CLEAN_PAGE_SIZE
    chunk = items[start:start + CLEAN_PAGE_SIZE]

    rows = []
    for offset, item in enumerate(chunk, start=start + 1):
        item_id = item["id"]
        mark = "☑️" if item_id in selected else "☐"
        ftype = item["file_type"]
        rows.append([
            InlineKeyboardButton(
                f"{mark} #{offset} ({ftype})",
                callback_data=f"clean_page:{code}:{page}:toggle:{item_id}",
            )
        ])

    nav_row = []
    if page > 1:
        nav_row.append(InlineKeyboardButton("◀", callback_data=f"clean_page:{code}:{page-1}"))
    nav_row.append(InlineKeyboardButton(f"{page}/{total_pages}", callback_data="noop"))
    if page < total_pages:
        nav_row.append(InlineKeyboardButton("▶", callback_data=f"clean_page:{code}:{page+1}"))
    rows.append(nav_row)

    rows.append([
        InlineKeyboardButton(
            f"🗑 Delete selected ({len(selected)})",
            callback_data=f"clean_del:{code}:{page}",
        )
    ])
    return InlineKeyboardMarkup(rows)


@restricted
async def clean_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await _reply(update, "Usage: /clean <code>")
        return

    code = context.args[0].strip()
    owner_id = update.effective_user.id
    session = db.get_session_by_code(code)
    if not session or session["owner_id"] != owner_id:
        await _reply(update, "Session not found.")
        return

    items = db.get_items(session["id"])
    if not items:
        await _reply(update, "This session has no items to clean.")
        return

    key = _clean_key(session["code"])
    context.user_data[key] = set()
    keyboard = _build_clean_keyboard(session["code"], items, page=1, selected=set())
    await _reply(
        update,
        f"🗑 *Bulk Delete — `{md(session['code'])}`*\nTap items to select, then delete:",
        parse_mode="Markdown",
        reply_markup=keyboard,
    )


@restricted
async def clean_page_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    parts = query.data.split(":")
    if len(parts) < 3:
        return

    code = parts[1].strip()
    page = int(parts[2])
    owner_id = update.effective_user.id
    session = db.get_session_by_code(code)
    if not session or session["owner_id"] != owner_id:
        await query.edit_message_text("Session not found.")
        return

    key = _clean_key(session["code"])
    selected: set[int] = context.user_data.setdefault(key, set())

    if len(parts) >= 5 and parts[3] == "toggle":
        item_id = int(parts[4])
        if item_id in selected:
            selected.discard(item_id)
        else:
            selected.add(item_id)

    items = db.get_items(session["id"])
    if not items:
        context.user_data.pop(key, None)
        await query.edit_message_text("Session has no items left.")
        return

    keyboard = _build_clean_keyboard(session["code"], items, page=page, selected=selected)
    await query.edit_message_text(
        f"🗑 *Bulk Delete — `{md(session['code'])}`*\nTap items to select, then delete:",
        parse_mode="Markdown",
        reply_markup=keyboard,
    )


@restricted
async def clean_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    parts = query.data.split(":")
    code = parts[1].strip() if len(parts) >= 2 else ""
    page = int(parts[2]) if len(parts) >= 3 and parts[2].isdigit() else 1

    owner_id = update.effective_user.id
    session = db.get_session_by_code(code)
    if not session or session["owner_id"] != owner_id:
        await query.answer("Session not found.", show_alert=True)
        return

    key = _clean_key(session["code"])
    selected: set[int] = context.user_data.get(key, set())
    if not selected:
        await query.answer("Select at least one item first.", show_alert=True)
        return

    deleted = 0
    for item_id in list(selected):
        if db.delete_item(item_id):
            deleted += 1

    context.user_data.pop(key, None)
    await query.answer(f"Deleted {deleted} item(s).")

    remaining_items = db.get_items(session["id"])
    if not remaining_items:
        await query.edit_message_text(f"🗑 Deleted {deleted} item(s). Session is now empty.")
        return

    keyboard = _build_clean_keyboard(session["code"], remaining_items, page=page, selected=set())
    await query.edit_message_text(
        f"🗑 Deleted {deleted} item(s) from `{md(session['code'])}`.\nRemaining items:",
        parse_mode="Markdown",
        reply_markup=keyboard,
    )
