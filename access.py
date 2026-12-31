from telegram import Update
from telegram.ext import ContextTypes

import db
from utils import restricted


@restricted
async def lock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/lock <code> <password>"""
    msg = update.effective_message
    if not context.args or len(context.args) < 2:
        await msg.reply_text("Usage: /lock <code> <password>")
        return
    owner_id = update.effective_user.id
    code, password = context.args[0].strip(), context.args[1]
    session = db.get_session_by_code(code)
    if not session or session["owner_id"] != owner_id:
        await msg.reply_text("Session not found.")
        return
    db.set_password(owner_id, session["id"], password)
    await msg.reply_text(f"\U0001F512 `{session['code']}` is now password protected.", parse_mode="Markdown")


@restricted
async def unlock(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/unlock <code>"""
    msg = update.effective_message
    if not context.args:
        await msg.reply_text("Usage: /unlock <code>")
        return
    owner_id = update.effective_user.id
    session = db.get_session_by_code(context.args[0].strip())
    if not session or session["owner_id"] != owner_id:
        await msg.reply_text("Session not found.")
        return
    db.set_password(owner_id, session["id"], None)
    await msg.reply_text(f"\U0001F513 Password removed from `{session['code']}`.", parse_mode="Markdown")


@restricted
async def limit(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/limit <code> <number|off>"""
    msg = update.effective_message
    if not context.args or len(context.args) < 2:
        await msg.reply_text("Usage: /limit <code> <number|off>")
        return
    owner_id = update.effective_user.id
    session = db.get_session_by_code(context.args[0].strip())
    if not session or session["owner_id"] != owner_id:
        await msg.reply_text("Session not found.")
        return

    token = context.args[1].strip().lower()
    if token == "off":
        value = None
    else:
        try:
            value = int(token)
        except ValueError:
            await msg.reply_text("Limit must be a positive number or `off`.", parse_mode="Markdown")
            return
        if value < 1:
            await msg.reply_text("Limit must be at least 1, or use `off`.", parse_mode="Markdown")
            return

    db.set_download_limit(owner_id, session["id"], value)
    label = "unlimited" if value is None else str(value)
    await msg.reply_text(
        f"Download limit for `{session['code']}` set to {label}.", parse_mode="Markdown"
    )
