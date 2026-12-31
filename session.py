from datetime import datetime, timedelta, timezone

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes, ConversationHandler

import db
from utils import back_to_menu_keyboard, md, restricted

NAME, DESC = range(2)

DURATION_MAP = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "90d": timedelta(days=90),
}


def _cancel_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("❌ Cancel", callback_data="create:cancel")]]
    )

@restricted
async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    owner_id = update.effective_user.id
    closed = db.close_active_session(owner_id)
    if not closed:
        await update.effective_message.reply_text("No open session to close.")
        return
    from items import request_stop_uploads, flush_upload_progress, send_management_card

    request_stop_uploads(owner_id, closed["id"])
    if update.effective_chat:
        await flush_upload_progress(context, update.effective_chat.id)
    await send_management_card(update, context, closed["code"], saved=True)


@restricted
async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.args:
        code = context.args[0].strip()
        from items import deliver_session

        await deliver_session(update, context, code=code)
        return

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("📥 New Upload", callback_data="menu:upload"),
                InlineKeyboardButton("📁 My Cloud", callback_data="menu:cloud"),
            ],
            [
                InlineKeyboardButton("👤 Profile", callback_data="menu:profile"),
                InlineKeyboardButton("🔑 Open Code", callback_data="menu:opencode"),
            ],
            [
                InlineKeyboardButton("⚙️ Settings", callback_data="menu:settings"),
                InlineKeyboardButton("❓ Help", callback_data="menu:help"),
            ],
        ]
    )
    text = (
        "👻 *Ghost's Inventory*\n"
        "──────────\n"
        "Use /create to start a session, or pick an option below."
    )
    if update.callback_query:
        await update.callback_query.edit_message_text(text, parse_mode="Markdown", reply_markup=keyboard)
    else:
        await update.effective_message.reply_text(text, parse_mode="Markdown", reply_markup=keyboard)


@restricted
async def create_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    owner_id = update.effective_user.id
    session = db.create_session(owner_id)
    context.user_data["create_session_id"] = session["id"]
    context.user_data["create_code"] = session["code"]

    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("⏭ Skip name", callback_data="create:skipname")],
            [InlineKeyboardButton("❌ Cancel", callback_data="create:cancel")],
        ]
    )
    text = (
        f"📥 Started session `{session['code']}`.\n"
        "Send a name/label for this session, or tap *Skip name*."
    )
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text(text, parse_mode="Markdown", reply_markup=keyboard)
    else:
        await update.effective_message.reply_text(text, parse_mode="Markdown", reply_markup=keyboard)
    return NAME


async def create_skip_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("⏭ Skip description", callback_data="create:skipdesc")],
            [InlineKeyboardButton("❌ Cancel", callback_data="create:cancel")],
        ]
    )
    await query.edit_message_text("Send a short description, or tap *Skip description*.", parse_mode="Markdown", reply_markup=keyboard)
    return DESC


async def create_receive_name(update: Update, context: ContextTypes.DEFAULT_TYPE):
    owner_id = update.effective_user.id
    session_id = context.user_data.get("create_session_id")
    label = update.message.text.strip()[:120]
    if session_id and label:
        db.rename_session(owner_id, session_id, label)

    keyboard = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("⏭ Skip description", callback_data="create:skipdesc")],
            [InlineKeyboardButton("❌ Cancel", callback_data="create:cancel")],
        ]
    )
    await update.message.reply_text("Got it. Send a short description, or tap *Skip description*.", parse_mode="Markdown", reply_markup=keyboard)
    return DESC


async def create_skip_desc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    code = context.user_data.get("create_code")
    await query.edit_message_text(f"✅ Ready (`{code}`). Send your files now, then run /stop.", parse_mode="Markdown")
    return ConversationHandler.END


async def create_receive_desc(update: Update, context: ContextTypes.DEFAULT_TYPE):
    owner_id = update.effective_user.id
    session_id = context.user_data.get("create_session_id")
    code = context.user_data.get("create_code")
    desc = update.message.text.strip()[:500]
    if session_id:
        db.set_description(owner_id, session_id, desc)
    await update.message.reply_text(f"✅ Saved details for `{code}`. Send your files now, then run /stop.", parse_mode="Markdown")
    return ConversationHandler.END


async def create_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    owner_id = update.effective_user.id
    session_id = context.user_data.pop("create_session_id", None)
    context.user_data.pop("create_code", None)
    if session_id:
        db.delete_session(owner_id, session_id)
    if update.callback_query:
        await update.callback_query.answer()
        await update.callback_query.edit_message_text("Cancelled.")
    else:
        await update.effective_message.reply_text("Cancelled.")
    return ConversationHandler.END


@restricted
async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    owner_id = update.effective_user.id
    closed = db.close_active_session(owner_id)
    if not closed:
        await update.effective_message.reply_text("No open session to close.")
        return
    from items import send_management_card

    await send_management_card(update, context, closed["code"], saved=True)


@restricted
async def open_code(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from items import deliver_session

    code = context.args[0] if context.args else None
    password = context.args[1] if len(context.args) > 1 else None
    await deliver_session(update, context, code=code, password=password)


@restricted
async def list_sessions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    owner_id = update.effective_user.id
    sessions = db.list_sessions(owner_id, limit=20)
    if not sessions:
        await update.effective_message.reply_text("No sessions yet. Use /create to start one.")
        return
    lines = ["📦 *Your Sessions*"]
    for s in sessions:
        badge = "🟢" if s["status"] == "open" else "⚪"
        label = md(s["label"] or "Untitled")
        lines.append(f"{badge} `{s['code']}` — {label}")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")


@restricted
async def search(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.effective_message.reply_text("Usage: /search <term>")
        return
    term = " ".join(context.args)
    matches = db.search_sessions(update.effective_user.id, term)
    if not matches:
        await update.effective_message.reply_text(f"No sessions matching `{md(term)}`.", parse_mode="Markdown")
        return
    lines = [f"🔍 *Matches for {md(term)}*"]
    for s in matches:
        lines.append(f"• `{s['code']}` — {md(s['label'] or 'Untitled')}")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")


@restricted
async def share_details(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.effective_message.reply_text("Usage: /share <code>")
        return
    from items import send_share_card

    await send_share_card(update, context, context.args[0].strip())


@restricted
async def profile(update: Update, context: ContextTypes.DEFAULT_TYPE):
    owner_id = update.effective_user.id
    sessions = db.list_sessions(owner_id, limit=100)
    active = db.get_active_session(owner_id)
    active_code = active["code"] if active else "none"
    await update.effective_message.reply_text(
        f"👤 *Profile*\nID: `{owner_id}`\nSessions: {len(sessions)}\nActive: `{active_code}`",
        parse_mode="Markdown",
    )


@restricted
async def edit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.effective_message.reply_text("Usage: /edit <code>")
        return
    code = context.args[0].strip()
    session = db.get_session_by_code(code)
    if not session or session["owner_id"] != update.effective_user.id:
        await update.effective_message.reply_text("Session not found.")
        return
    db.reopen_session(update.effective_user.id, session["id"])
    await update.effective_message.reply_text(f"Reopened `{code}`. Send files, then /stop.", parse_mode="Markdown")


@restricted
async def label(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 2:
        await update.effective_message.reply_text("Usage: /label <code> <new label>")
        return
    code = context.args[0].strip()
    new_label = " ".join(context.args[1:]).strip()
    session = db.get_session_by_code(code)
    if not session or session["owner_id"] != update.effective_user.id:
        await update.effective_message.reply_text("Session not found.")
        return
    db.rename_session(update.effective_user.id, session["id"], new_label)
    await update.effective_message.reply_text(f"Renamed `{code}` to {md(new_label)}.", parse_mode="Markdown")


@restricted
async def duration(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 2:
        await update.effective_message.reply_text("Usage: /duration <code> <24h|7d|30d|90d|off>")
        return
    code = context.args[0].strip()
    choice = context.args[1].strip().lower()
    session = db.get_session_by_code(code)
    if not session or session["owner_id"] != update.effective_user.id:
        await update.effective_message.reply_text("Session not found.")
        return
    if choice == "off":
        expires_at = None
    elif choice in DURATION_MAP:
        expires_at = datetime.now(timezone.utc) + DURATION_MAP[choice]
    else:
        await update.effective_message.reply_text("Choose one of: 24h, 7d, 30d, 90d, off.")
        return
    db.set_expiry(update.effective_user.id, session["id"], expires_at)
    await update.effective_message.reply_text(f"Updated expiry for `{code}`.", parse_mode="Markdown")


@restricted
async def delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.effective_message.reply_text("Usage: /delete <code>")
        return
    code = context.args[0].strip()
    session = db.get_session_by_code(code)
    if not session or session["owner_id"] != update.effective_user.id:
        await update.effective_message.reply_text("Session not found.")
        return
    db.delete_session(update.effective_user.id, session["id"])
    await update.effective_message.reply_text(f"🗑 Deleted `{code}`.", parse_mode="Markdown")


@restricted
async def tag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 2:
        await update.effective_message.reply_text("Usage: /tag <code> <tag1> [tag2 ...]")
        return
    code = context.args[0].strip()
    session = db.get_session_by_code(code)
    if not session or session["owner_id"] != update.effective_user.id:
        await update.effective_message.reply_text("Session not found.")
        return
    db.add_tags(session["id"], context.args[1:])
    await update.effective_message.reply_text(f"Tagged `{code}`.", parse_mode="Markdown")


@restricted
async def untag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.effective_message.reply_text("Usage: /untag <code>")
        return
    code = context.args[0].strip()
    session = db.get_session_by_code(code)
    if not session or session["owner_id"] != update.effective_user.id:
        await update.effective_message.reply_text("Session not found.")
        return
    db.clear_tags(session["id"])
    await update.effective_message.reply_text(f"Cleared tags for `{code}`.", parse_mode="Markdown")
