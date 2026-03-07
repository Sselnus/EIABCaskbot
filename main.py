import logging
import os
import html
import asyncio
import re
from datetime import datetime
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

# 3. Database Layer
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
                    answered_at TIMESTAMPTZ
                );
                CREATE INDEX IF NOT EXISTS idx_questions_status ON questions(status);

                CREATE TABLE IF NOT EXISTS users (
                    user_id BIGINT PRIMARY KEY,
                    pending_followup_id INTEGER
                );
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

# 4. Utilities
def esc(text: str) -> str:
    return html.escape(text)

# 5. Handlers
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 <b>Welcome!</b>\n\nSend me your question anonymously, and I will forward it to scholars for review.",
        parse_mode=constants.ParseMode.HTML
    )

async def handle_user_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.text: return
    
    user_id = update.effective_user.id
    text = update.message.text
    logger.info(f"User Message: Received from {user_id}. Text: {text[:50]}...")
    
    # 1. Check DB for persistent follow-up state (bulletproof)
    parent_id = await DB.get_pending_followup(user_id)
    if parent_id:
        logger.info(f"User Message: Found parent_id {parent_id} in DB")
        await DB.clear_pending_followup(user_id)
    
    # 2. Backup: Check if replying to ANY bot message with an ID (if DB state was somehow missed)
    if not parent_id and update.message.reply_to_message:
        replied_text = update.message.reply_to_message.text or ""
        logger.info(f"User Message: Reply detected. Replied text: {replied_text[:50]}...")
        match = re.search(r"#ID_(\d+)", replied_text)
        if match:
            parent_id = int(match.group(1))
            logger.info(f"User Message: Found parent_id {parent_id} via Regex in reply")
    
    qid = await DB.insert_question(user_id, text, parent_id)
    
    # Notify Admin
    keyboard = [[
        InlineKeyboardButton("✅ Approve", callback_data=f"adm_app_{qid}"),
        InlineKeyboardButton("❌ Reject", callback_data=f"adm_rej_{qid}")
    ]]
    
    title = f"📥 <b>{'Follow-up' if parent_id else 'New Question'} #ID_{qid}</b>"
    if parent_id: title += f" (Ref: #ID_{parent_id})"
    
    await context.bot.send_message(
        chat_id=ADMIN_GROUP_ID,
        text=f"{title}\n\n{esc(text)}",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode=constants.ParseMode.HTML
    )
    
    msg = "Your follow-up has been sent!" if parent_id else "✅ Question sent for review! I'll notify you once it's approved."
    await update.message.reply_text(msg)

async def handle_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    _, action, qid = query.data.split("_")
    qid = int(qid)
    
    q = await DB.get_question(qid)
    if not q or q['status'] != 'pending': return

    admin_name = update.effective_user.first_name
    
    if action == "app":
        await DB.update_status(qid, "approved")
        await query.edit_message_text(f"✅ Approved by {admin_name}\n\n{esc(q['question_text'])}", parse_mode=constants.ParseMode.HTML)
        
        try:
            await context.bot.send_message(q['user_id'], "✅ Your question was approved and is now with the scholars!")
        except Forbidden: pass

        # Route to scholars
        await route_to_scholars(context, q)
    else:
        await DB.update_status(qid, "rejected")
        await query.edit_message_text(f"❌ Rejected by {admin_name}\n\n{esc(q['question_text'])}", parse_mode=constants.ParseMode.HTML)
        if NOTIFY_REJECTED:
            try: await context.bot.send_message(q['user_id'], "❌ Sorry, your question was not approved for answering.")
            except Forbidden: pass

async def route_to_scholars(context, q):
    qid = q['id']
    is_fup = bool(q['parent_id'])
    
    # If follow-up, try to find original scholar
    if is_fup:
        parent = await DB.get_question(q['parent_id'])
        if parent and parent['scholar_id']:
            scholar_id = parent['scholar_id']
            await DB.update_status(qid, "answering", scholar_id=scholar_id)
            await context.bot.send_message(
                chat_id=SCHOLARS_GROUP_ID,
                text=f"🔄 <b>Follow-up #ID_{qid}</b> (Original #ID_{q['parent_id']})\nRouting to previous <a href='tg://user?id={scholar_id}'>scholar</a>.\n\n{esc(q['question_text'])}\n\n💬 Please <b>REPLY</b> with your answer.",
                reply_markup=ForceReply(selective=True),
                parse_mode=constants.ParseMode.HTML
            )
            return

    # Normal routing or no previous scholar found
    keyboard = [[InlineKeyboardButton("🙋 Claim & Answer", callback_data=f"sch_claim_{qid}")]]
    await context.bot.send_message(
        chat_id=SCHOLARS_GROUP_ID,
        text=f"❓ <b>{'Follow-up' if is_fup else 'Question'} #ID_{qid}</b>\n\n{esc(q['question_text'])}",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode=constants.ParseMode.HTML
    )

async def handle_scholar_claim(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    qid = int(query.data.split("_")[2])
    scholar = update.effective_user
    
    q = await DB.get_question(qid)
    if not q or q['status'] != 'approved':
        await query.answer("Already claimed or processed.", show_alert=True)
        return

    await DB.update_status(qid, "answering", scholar_id=scholar.id)
    await query.edit_message_text(f"🔒 <b>Claimed by @{scholar.username or scholar.first_name}</b>\n\n{esc(q['question_text'])}", parse_mode=constants.ParseMode.HTML)
    
    await context.bot.send_message(
        chat_id=SCHOLARS_GROUP_ID,
        text=f"💬 @{scholar.username or scholar.first_name}, please <b>REPLY</b> to this message with your answer for #ID_{qid}.",
        reply_markup=ForceReply(selective=True),
        parse_mode=constants.ParseMode.HTML
    )

async def handle_scholar_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.reply_to_message or update.effective_chat.id != SCHOLARS_GROUP_ID: return
    
    replied_text = update.message.reply_to_message.text or ""
    match = re.search(r"#ID_(\d+)", replied_text)
    if not match: return
    
    qid = int(match.group(1))
    answer = update.message.text
    scholar_id = update.effective_user.id
    
    q = await DB.get_question(qid)
    if not q or q['status'] != 'answering': return
    
    # Check if the correct scholar is replying (allow reassignment for follow-ups so they don't lock forever)
    if q['scholar_id'] and q['scholar_id'] != scholar_id:
        if not q['parent_id']:
            return
    
    await DB.update_status(qid, "answered", answer=answer)
    await update.message.reply_text("✅ Answer published!")
    
    # Notify User
    fup_kb = [[InlineKeyboardButton("💬 Ask Follow-up", callback_data=f"usr_fup_{qid}")]]
    try:
        await context.bot.send_message(
            q['user_id'],
            f"🌟 <b>Your question has been answered!</b>\n\n<b>Q:</b> {esc(q['question_text'])}\n\n<b>A:</b> {esc(answer)}\n\n(Ref: #ID_{qid})",
            reply_markup=InlineKeyboardMarkup(fup_kb),
            parse_mode=constants.ParseMode.HTML
        )
    except Forbidden: pass
    
    # Post to Channel (Only for original questions, or maybe all?)
    channel_text = f"❓ <b>Question:</b>\n{esc(q['question_text'])}\n\n💡 <b>Answer:</b>\n<tg-spoiler>{esc(answer)}</tg-spoiler>"
    await context.bot.send_message(chat_id=PUBLIC_CHANNEL_ID, text=channel_text, parse_mode=constants.ParseMode.HTML)

async def handle_user_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    _, _, qid = query.data.split("_")
    qid = int(qid)
    logger.info(f"User Callback: Follow-up button clicked for #ID_{qid}")
    
    # Save to Database (Reliable across restarts)
    await DB.set_pending_followup(update.effective_user.id, qid)
    
    # Send ForceReply (UI guidance)
    await context.bot.send_message(
        chat_id=update.effective_chat.id,
        text=f"💬 Please <b>REPLY</b> to this message with your follow-up question.\n\n(Target: #ID_{qid})",
        reply_markup=ForceReply(selective=True),
        parse_mode=constants.ParseMode.HTML
    )

# 6. Health Check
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

# 7. Main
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
    
    # Keep alive
    await asyncio.Event().wait()

if __name__ == "__main__":
    asyncio.run(main())