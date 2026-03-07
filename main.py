# Force Redeploy: 2026-03-07 21:28
import logging
import os
import html
import asyncio
import re
from typing import Optional

import psycopg
from psycopg.rows import dict_row
from aiohttp import web
from dotenv import load_dotenv

from telegram import (
    Update,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    ForceReply,
    ReplyParameters,
    constants
)
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters
)
from telegram.error import Forbidden

# 1. Load configuration
load_dotenv()

def get_int_env(key: str, default: int) -> int:
    val = os.getenv(key, "")
    if not val or not val.strip():
        return default
    try:
        return int(val.strip())
    except ValueError:
        return default

TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
ADMIN_GROUP_ID = get_int_env("ADMIN_GROUP_ID", 0)
SCHOLARS_GROUP_ID = get_int_env("SCHOLARS_GROUP_ID", 0)
PUBLIC_CHANNEL_ID = get_int_env("PUBLIC_CHANNEL_ID", 0)
DATABASE_URL = os.getenv("DATABASE_URL")
PORT = get_int_env("PORT", 10000)
NOTIFY_REJECTED = os.getenv("NOTIFY_REJECTED_QUESTION", "False").lower() == "true"

# 2. Logging
logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO
)
logger = logging.getLogger(__name__)

BOT_USERNAME = "" # Populated at startup

def get_msg_link(chat_id: int, msg_id: int) -> str:
    if not msg_id: return ""
    cid_str = str(chat_id)
    if cid_str.startswith("-100"):
        cid_str = cid_str[4:]
    return f"https://t.me/c/{cid_str}/{msg_id}"

# ─────────────────────────────────────────
# 3. Database Layer
# ─────────────────────────────────────────

async def get_db_conn():
    return await psycopg.AsyncConnection.connect(DATABASE_URL, row_factory=dict_row)

async def init_db():
    """Initializes the database schema if it doesn't exist."""
    async with await get_db_conn() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                CREATE TABLE IF NOT EXISTS questions (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    scholar_id BIGINT,
                    parent_id INTEGER,
                    question_text TEXT NOT NULL,
                    answer_text TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    answered_at TIMESTAMPTZ,
                    scholars_msg_id BIGINT
                );
                CREATE INDEX IF NOT EXISTS idx_questions_status ON questions(status);

                CREATE TABLE IF NOT EXISTS users (
                    user_id BIGINT PRIMARY KEY,
                    pending_followup_id INTEGER
                );
            """)
            # Migration: add scholars_msg_id if it doesn't exist yet
            await cur.execute("""
                ALTER TABLE questions
                ADD COLUMN IF NOT EXISTS scholars_msg_id BIGINT;
            """)
            await conn.commit()
    logger.info("Database initialized.")


class DB:
    @staticmethod
    async def insert_question(user_id: int, text: str, parent_id: Optional[int] = None) -> int:
        async with await get_db_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO questions (user_id, question_text, parent_id) VALUES (%s, %s, %s) RETURNING id",
                    (user_id, text, parent_id)
                )
                row = await cur.fetchone()
                await conn.commit()
                qid = row['id']
                logger.info(f"Database: Inserted question #ID_{qid} (Parent: {parent_id})")
                return qid

    @staticmethod
    async def get_question(qid: int):
        async with await get_db_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT * FROM questions WHERE id = %s", (qid,))
                return await cur.fetchone()

    @staticmethod
    async def update_status(qid: int, status: str, scholar_id: Optional[int] = None, answer: Optional[str] = None):
        async with await get_db_conn() as conn:
            async with conn.cursor() as cur:
                if status == "answered":
                    await cur.execute(
                        "UPDATE questions SET status = %s, answer_text = %s, answered_at = NOW() WHERE id = %s",
                        (status, answer, qid)
                    )
                elif scholar_id:
                    await cur.execute(
                        "UPDATE questions SET status = %s, scholar_id = %s WHERE id = %s",
                        (status, scholar_id, qid)
                    )
                else:
                    await cur.execute("UPDATE questions SET status = %s WHERE id = %s", (status, qid))
                await conn.commit()

    @staticmethod
    async def save_scholars_msg_id(qid: int, msg_id: int):
        async with await get_db_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE questions SET scholars_msg_id = %s WHERE id = %s",
                    (msg_id, qid)
                )
                await conn.commit()

    @staticmethod
    async def set_pending_followup(user_id: int, qid: int):
        async with await get_db_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO users (user_id, pending_followup_id) VALUES (%s, %s) ON CONFLICT (user_id) DO UPDATE SET pending_followup_id = %s",
                    (user_id, qid, qid)
                )
                await conn.commit()

    @staticmethod
    async def get_pending_followup(user_id: int) -> Optional[int]:
        async with await get_db_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT pending_followup_id FROM users WHERE user_id = %s", (user_id,))
                row = await cur.fetchone()
                return row['pending_followup_id'] if row else None

    @staticmethod
    async def clear_pending_followup(user_id: int):
        async with await get_db_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM users WHERE user_id = %s", (user_id,))
                await conn.commit()


# ─────────────────────────────────────────
# 4. Message Templates
# ─────────────────────────────────────────

DIV = "─" * 20

def fmt_new_question(qid: int, text: str) -> str:
    return (
        f"📥 <b>New Question</b>  <code>#{qid}</code>\n"
        f"{DIV}\n"
        f"{esc(text)}\n"
        f"{DIV}"
    )

def fmt_followup_question(qid: int, parent_id: int, text: str) -> str:
    return (
        f"🔁 <b>Follow-up Question</b>  <code>#{qid}</code>\n"
        f"↳ Refers to <code>#{parent_id}</code>\n"
        f"{DIV}\n"
        f"{esc(text)}\n"
        f"{DIV}"
    )

def fmt_scholars_question(qid: int, text: str) -> str:
    return (
        f"❓ <b>Question</b>  <code>#{qid}</code>\n"
        f"{DIV}\n"
        f"{esc(text)}\n"
        f"{DIV}\n"
        f"🙋 Claim to answer this question."
    )

def fmt_scholars_followup(qid: int, parent_id: int, text: str, scholar_id: Optional[int] = None, parent_msg_id: Optional[int] = None) -> str:
    routing = (
        f"📌 Routed to previous scholar (<a href='tg://user?id={scholar_id}'>view</a>)."
        if scholar_id
        else "🙋 Claim to answer this follow-up."
    )
    parent_link = f"<a href='{get_msg_link(SCHOLARS_GROUP_ID, parent_msg_id)}'>#{parent_id}</a>" if parent_msg_id else f"#{parent_id}"
    return (
        f"🔁 <b>Follow-up Question</b>  <code>#{qid}</code>\n"
        f"↳ Original: {parent_link}\n"
        f"{DIV}\n"
        f"{esc(text)}\n"
        f"{DIV}\n"
        f"{routing}"
    )

def fmt_answer_for_user(question_text: str, answer_text: str, qid: int) -> str:
    return (
        f"🌟 <b>Your Question Has Been Answered</b>\n"
        f"{DIV}\n"
        f"🔹 <b>Q:</b> {esc(question_text)}\n\n"
        f"💡 <b>A:</b> {esc(answer_text)}\n"
        f"{DIV}\n"
        f"<i>Ref: <code>#{qid}</code></i>"
    )

def fmt_channel_post(q: dict, answer_text: str, parent_msg_id: Optional[int] = None):
    qid = q['id']
    is_fup = bool(q.get('parent_id'))
    
    parent_link = ""
    if is_fup and parent_msg_id:
        parent_link = f"\n↳ <i>Refers to <a href='{get_msg_link(PUBLIC_CHANNEL_ID, parent_msg_id)}'>#{q['parent_id']}</a></i>"

    header = f"❓ <b>Question</b> <code>#{qid}</code>"
    if is_fup:
        header = f"🔁 <b>Follow-up</b> <code>#{qid}</code>{parent_link}"
    
    text = (
        f"{header}\n"
        f"{DIV}\n"
        f"{esc(q['question_text'])}\n"
        f"{DIV}\n"
        f"💡 <b>Answer</b>\n"
        f"<tg-spoiler>{esc(answer_text)}</tg-spoiler>"
    )
    
    keyboard = [[
        InlineKeyboardButton("🔁 Ask Follow-up", url=f"https://t.me/{BOT_USERNAME}?start=fup_{qid}")
    ]]
    return text, InlineKeyboardMarkup(keyboard)

def esc(text: str) -> str:
    return html.escape(text)


# ─────────────────────────────────────────
# 5. Handlers
# ─────────────────────────────────────────

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if context.args and context.args[0].startswith("fup_"):
        try:
            parent_id = int(context.args[0].split("_")[1])
            await DB.set_pending_followup(update.effective_user.id, parent_id)
            await update.message.reply_text(
                f"🔁 <b>Follow-up for question #{parent_id}</b>\n\n"
                "Please send your follow-up question now.",
                parse_mode=constants.ParseMode.HTML
            )
            return
        except (IndexError, ValueError):
            pass

    await update.message.reply_text(
        "👋 <b>Welcome!</b>\n\n"
        "Send me your question anonymously and I'll forward it to scholars for review.\n\n"
        "You'll be notified once it's answered.",
        parse_mode=constants.ParseMode.HTML
    )


async def handle_user_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.text:
        return

    user_id = update.effective_user.id
    text = update.message.text
    logger.info(f"User Message: Received from {user_id}. Text: {text[:50]}...")

    # 1. Check DB for persistent follow-up state
    parent_id = await DB.get_pending_followup(user_id)
    if parent_id:
        logger.info(f"User Message: Found parent_id {parent_id} in DB")
        await DB.clear_pending_followup(user_id)

    # 2. Backup: Check if replying to a bot message containing an ID
    if not parent_id and update.message.reply_to_message:
        replied_text = update.message.reply_to_message.text or ""
        logger.info(f"User Message: Reply detected. Replied text: {replied_text[:50]}...")
        match = re.search(r"#(\d+)", replied_text)
        if match:
            parent_id = int(match.group(1))
            logger.info(f"User Message: Found parent_id {parent_id} via Regex in reply")

    qid = await DB.insert_question(user_id, text, parent_id)

    # Notify Admin
    keyboard = [[
        InlineKeyboardButton("✅ Approve", callback_data=f"adm_app_{qid}"),
        InlineKeyboardButton("❌ Reject", callback_data=f"adm_rej_{qid}")
    ]]

    msg_text = (
        fmt_followup_question(qid, parent_id, text)
        if parent_id
        else fmt_new_question(qid, text)
    )

    await context.bot.send_message(
        chat_id=ADMIN_GROUP_ID,
        text=msg_text,
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode=constants.ParseMode.HTML
    )

    reply = (
        "🔁 Your follow-up has been sent for review!"
        if parent_id
        else "✅ Question sent for review! You'll be notified once it's approved."
    )
    await update.message.reply_text(reply)


async def handle_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    _, action, qid = query.data.split("_")
    qid = int(qid)

    q = await DB.get_question(qid)
    if not q or q['status'] != 'pending':
        return

    admin_name = esc(update.effective_user.first_name)

    if action == "app":
        await DB.update_status(qid, "approved")
        approved_text = (
            f"✅ <b>Approved</b> by {admin_name}\n"
            f"{DIV}\n"
            f"{esc(q['question_text'])}"
        )
        await query.edit_message_text(approved_text, parse_mode=constants.ParseMode.HTML)

        try:
            await context.bot.send_message(
                q['user_id'],
                "✅ Your question was approved and is now with the scholars!"
            )
        except Forbidden:
            pass

        await route_to_scholars(context, q)

    else:
        await DB.update_status(qid, "rejected")
        rejected_text = (
            f"❌ <b>Rejected</b> by {admin_name}\n"
            f"{DIV}\n"
            f"{esc(q['question_text'])}"
        )
        await query.edit_message_text(rejected_text, parse_mode=constants.ParseMode.HTML)

        if NOTIFY_REJECTED:
            try:
                await context.bot.send_message(
                    q['user_id'],
                    "❌ Sorry, your question was not approved for answering."
                )
            except Forbidden:
                pass


async def route_to_scholars(context, q):
    """
    Routes an approved question to the scholars group.
    Follow-ups are threaded (replied) under the original question's message.
    """
    qid = q['id']
    is_fup = bool(q['parent_id'])

    # Single DB fetch for parent — used for both thread anchor and scholar routing
    parent = None
    reply_params = None
    if is_fup:
        parent = await DB.get_question(q['parent_id'])
        if parent and parent.get('scholars_msg_id'):
            reply_params = ReplyParameters(message_id=parent['scholars_msg_id'])
            logger.info(f"Threading follow-up #{qid} under scholars message {parent['scholars_msg_id']}")

    # If follow-up AND we know the previous scholar, route directly to them
    if is_fup and parent and parent['scholar_id']:
        scholar_id = parent['scholar_id']
        await DB.update_status(qid, "answering", scholar_id=scholar_id)

        sent = await context.bot.send_message(
            chat_id=SCHOLARS_GROUP_ID,
            text=fmt_scholars_followup(qid, q['parent_id'], q['question_text'], scholar_id=scholar_id, parent_msg_id=parent['scholars_msg_id']),
            reply_markup=ForceReply(selective=True),
            reply_parameters=reply_params,
            parse_mode=constants.ParseMode.HTML
        )
        await DB.save_scholars_msg_id(qid, sent.message_id)
        return

    # Normal routing (new question, or follow-up with no previous scholar)
    keyboard = [[InlineKeyboardButton("🙋 Claim & Answer", callback_data=f"sch_claim_{qid}")]]
    msg_text = (
        fmt_scholars_followup(qid, q['parent_id'], q['question_text'], parent_msg_id=parent['scholars_msg_id'] if parent else None)
        if is_fup
        else fmt_scholars_question(qid, q['question_text'])
    )

    sent = await context.bot.send_message(
        chat_id=SCHOLARS_GROUP_ID,
        text=msg_text,
        reply_markup=InlineKeyboardMarkup(keyboard),
        reply_parameters=reply_params,
        parse_mode=constants.ParseMode.HTML
    )
    # Save message ID only for root questions (used to thread future follow-ups)
    if not is_fup:
        await DB.save_scholars_msg_id(qid, sent.message_id)


async def handle_scholar_claim(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    # query.answer() is called exactly once below, depending on outcome

    qid = int(query.data.split("_")[2])
    scholar = update.effective_user

    q = await DB.get_question(qid)
    if not q or q['status'] != 'approved':
        await query.answer("Already claimed or unavailable.", show_alert=True)
        return

    await query.answer()
    await DB.update_status(qid, "answering", scholar_id=scholar.id)

    claimed_text = (
        f"🔒 <b>Claimed</b> by @{esc(scholar.username or scholar.first_name)}\n"
        f"{DIV}\n"
        f"{esc(q['question_text'])}"
    )
    await query.edit_message_text(claimed_text, parse_mode=constants.ParseMode.HTML)

    await context.bot.send_message(
        chat_id=SCHOLARS_GROUP_ID,
        text=(
            f"💬 @{esc(scholar.username or scholar.first_name)}, please <b>REPLY</b> to this message "
            f"with your answer for <code>#{qid}</code>."
        ),
        reply_markup=ForceReply(selective=True),
        parse_mode=constants.ParseMode.HTML
    )


async def handle_scholar_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.reply_to_message or update.effective_chat.id != SCHOLARS_GROUP_ID:
        return

    replied_text = update.message.reply_to_message.text or ""
    match = re.search(r"#(\d+)", replied_text)
    if not match:
        return

    qid = int(match.group(1))
    answer = update.message.text
    scholar_id = update.effective_user.id

    q = await DB.get_question(qid)
    if not q or q['status'] != 'answering':
        return

    # Only the assigned scholar may answer (unless it's a follow-up)
    if q['scholar_id'] and q['scholar_id'] != scholar_id:
        if not q['parent_id']:
            return

    await DB.update_status(qid, "answered", answer=answer)
    await update.message.reply_text("✅ Answer published!")

    # Notify the user
    fup_kb = [[InlineKeyboardButton("🔁 Ask Follow-up", callback_data=f"usr_fup_{qid}")]]
    try:
        await context.bot.send_message(
            q['user_id'],
            fmt_answer_for_user(q['question_text'], answer, qid),
            reply_markup=InlineKeyboardMarkup(fup_kb),
            parse_mode=constants.ParseMode.HTML
        )
    except Forbidden:
        pass

    # Post to public channel (with fallback if threading fails)
    channel_reply_params = None
    parent_pub_msg_id = None
    if q.get('parent_id'):
        parent = await DB.get_question(q['parent_id'])
        if parent:
            parent_pub_msg_id = parent.get('public_msg_id')
            if parent_pub_msg_id:
                channel_reply_params = ReplyParameters(message_id=parent_pub_msg_id)

    msg_text, msg_markup = fmt_channel_post(q, answer, parent_pub_msg_id)

    try:
        sent_public = await context.bot.send_message(
            chat_id=PUBLIC_CHANNEL_ID,
            text=msg_text,
            reply_markup=msg_markup,
            reply_parameters=channel_reply_params,
            parse_mode=constants.ParseMode.HTML
        )
    except Exception as e:
        logger.warning(f"Public channel post with threading failed: {e}. Retrying without threading.")
        sent_public = await context.bot.send_message(
            chat_id=PUBLIC_CHANNEL_ID,
            text=msg_text,
            reply_markup=msg_markup,
            parse_mode=constants.ParseMode.HTML
        )

    # Save the public message ID (for future follow-ups to reply to)
    await DB.save_public_msg_id(qid, sent_public.message_id)


async def handle_user_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    _, _, qid = query.data.split("_")
    qid = int(qid)
    logger.info(f"User Callback: Follow-up button clicked for #ID_{qid}")

    # Save to DB (reliable across restarts)
    await DB.set_pending_followup(update.effective_user.id, qid)

    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=(
            f"🔁 <b>Follow-up for <code>#{qid}</code></b>\n\n"
            f"Please <b>REPLY</b> to this message with your follow-up question."
        ),
        reply_markup=ForceReply(selective=True),
        parse_mode=constants.ParseMode.HTML
    )


# ─────────────────────────────────────────
# 6. Health Check
# ─────────────────────────────────────────

async def handle_health(request):
    return web.Response(text="HEALTHY", status=200)

async def start_health_server():
    app = web.Application()
    app.router.add_get("/", handle_health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    logger.info(f"Health server on port {PORT}")


# ─────────────────────────────────────────
# 7. Main
# ─────────────────────────────────────────

async def main():
    if not TOKEN:
        logger.error("❌ TELEGRAM_BOT_TOKEN is missing!")
    if not DATABASE_URL:
        logger.error("❌ DATABASE_URL is missing!")

    if not TOKEN or not DATABASE_URL:
        return

    await init_db()
    asyncio.create_task(start_health_server())

    app = Application.builder().token(TOKEN).build()
    
    # Pre-fetch bot username for construction of deep-links
    await app.initialize()
    global BOT_USERNAME
    BOT_USERNAME = (await app.bot.get_me()).username
    logger.info(f"Bot initialized as @{BOT_USERNAME}")

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(MessageHandler(filters.TEXT & filters.ChatType.PRIVATE, handle_user_message))
    app.add_handler(MessageHandler(filters.REPLY & filters.Chat(SCHOLARS_GROUP_ID), handle_scholar_reply))
    app.add_handler(CallbackQueryHandler(handle_admin_callback, pattern="^adm_"))
    app.add_handler(CallbackQueryHandler(handle_scholar_claim, pattern="^sch_claim_"))
    app.add_handler(CallbackQueryHandler(handle_user_callback, pattern="^usr_fup_"))

    logger.info("Bot starting...")
    await app.initialize()
    await app.start()
    await app.updater.start_polling()

    await asyncio.Event().wait()


if __name__ == "__main__":
    asyncio.run(main())