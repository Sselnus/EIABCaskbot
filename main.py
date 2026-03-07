import logging
import os
import html
import asyncio
import re
from typing import Optional, Tuple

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
from telegram.error import Forbidden, BadRequest

# 1. Configuration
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
    """Initializes the database schema."""
    async with await get_db_conn() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                CREATE TABLE IF NOT EXISTS questions (
                    id SERIAL PRIMARY KEY,
                    user_id BIGINT NOT NULL,
                    scholar_id BIGINT,
                    scholar_name TEXT, 
                    parent_id INTEGER,
                    question_text TEXT NOT NULL,
                    answer_text TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TIMESTAMPTZ DEFAULT NOW(),
                    answered_at TIMESTAMPTZ
                );
                CREATE INDEX IF NOT EXISTS idx_questions_status ON questions(status);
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
                return row['id']

    @staticmethod
    async def get_question(qid: int):
        async with await get_db_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT * FROM questions WHERE id = %s", (qid,))
                return await cur.fetchone()

    @staticmethod
    async def assign_scholar(qid: int, scholar_id: int, scholar_name: str):
        """Assigns a scholar and sets status to answering."""
        async with await get_db_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE questions SET status = 'answering', scholar_id = %s, scholar_name = %s WHERE id = %s",
                    (scholar_id, scholar_name, qid)
                )
                await conn.commit()

    @staticmethod
    async def save_answer(qid: int, answer: str):
        """Saves the answer and marks as answered."""
        async with await get_db_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE questions SET status = 'answered', answer_text = %s, answered_at = NOW() WHERE id = %s",
                    (answer, qid)
                )
                await conn.commit()

    @staticmethod
    async def update_status(qid: int, status: str):
        """Generic status update (approved/rejected)."""
        async with await get_db_conn() as conn:
            async with conn.cursor() as cur:
                await cur.execute("UPDATE questions SET status = %s WHERE id = %s", (status, qid))
                await conn.commit()

# 4. Utilities
def esc(text: str) -> str:
    """Escape HTML."""
    if not text: return ""
    return html.escape(text)

def get_scholar_display_name(user) -> str:
    """Helper to get a display name/handle."""
    if user.username:
        return f"@{user.username}"
    return user.first_name

# 5. Handlers

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "👋 <b>Welcome!</b>\n\n"
        "Send me your question anonymously. It will be reviewed and forwarded to our scholars.",
        parse_mode=constants.ParseMode.HTML
    )

async def handle_user_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message.text: return
    
    user_id = update.effective_user.id
    text = update.message.text
    
    # Check if this is a follow-up
    parent_id = context.user_data.pop("pending_followup_parent", None)
    
    qid = await DB.insert_question(user_id, text, parent_id)
    
    # Notify Admin
    keyboard = [[
        InlineKeyboardButton("✅ Approve", callback_data=f"adm_app_{qid}"),
        InlineKeyboardButton("❌ Reject", callback_data=f"adm_rej_{qid}")
    ]]
    
    # UI: Show Ref ID if it's a follow-up
    title = f"📥 <b>{'Follow-up' if parent_id else 'New Question'} #ID_{qid}</b>"
    if parent_id: 
        title += f"\n(Ref: #ID_{parent_id})"
    
    try:
        await context.bot.send_message(
            chat_id=ADMIN_GROUP_ID,
            text=f"{title}\n\n{esc(text)}",
            reply_markup=InlineKeyboardMarkup(keyboard),
            parse_mode=constants.ParseMode.HTML
        )
        msg = "Your follow-up has been sent!" if parent_id else "✅ Question sent for review! I'll notify you when it's answered."
        await update.message.reply_text(msg)
    except Exception as e:
        logger.error(f"Failed to send to admin: {e}")
        await update.message.reply_text("❌ Error sending question. Please try again later.")

async def handle_admin_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    data_parts = query.data.split("_")
    action = data_parts[1]
    qid = int(data_parts[2])
    
    q = await DB.get_question(qid)
    if not q:
        await query.edit_message_text("❌ Error: Question not found.")
        return
        
    if q['status'] != 'pending': 
        await query.edit_message_text(f"⚠️ Already processed. Status: {q['status']}")
        return

    admin_name = update.effective_user.first_name
    
    if action == "app":
        await DB.update_status(qid, "approved")
        
        # Admin feedback
        await query.edit_message_text(
            f"✅ <b>Approved by {admin_name}</b>\n\n{esc(q['question_text'])}", 
            parse_mode=constants.ParseMode.HTML
        )
        
        # User feedback
        try:
            await context.bot.send_message(q['user_id'], "✅ Your question was approved and is now with the scholars!")
        except Forbidden: pass

        # Route to scholars
        await route_to_scholars(context, q)
    else:
        await DB.update_status(qid, "rejected")
        await query.edit_message_text(
            f"❌ <b>Rejected by {admin_name}</b>\n\n{esc(q['question_text'])}", 
            parse_mode=constants.ParseMode.HTML
        )
        if NOTIFY_REJECTED:
            try: await context.bot.send_message(q['user_id'], "❌ Sorry, your question was not approved for answering.")
            except Forbidden: pass

async def route_to_scholars(context, q):
    qid = q['id']
    is_fup = bool(q['parent_id'])
    
    text_header = f"❓ <b>Question #ID_{qid}</b>"
    keyboard = []
    
    if is_fup:
        parent = await DB.get_question(q['parent_id'])
        
        # FIX: Even for follow-ups, we send a generic routing first, 
        # but we tag the specific scholar if we know them.
        
        if parent and parent['scholar_id']:
            # Assign explicitly in DB to the original scholar first
            scholar_name = parent.get('scholar_name', 'Scholar')
            await DB.assign_scholar(qid, parent['scholar_id'], scholar_name)
            
            # Button allows others to override if original is busy
            keyboard = [[InlineKeyboardButton("🙋 Take Over (Override)", callback_data=f"sch_force_{qid}")]]
            
            text_header = (
                f"🔄 <b>Follow-up #ID_{qid}</b>\n"
                f"<i>Ref: #ID_{q['parent_id']}</i>\n"
                f"Assigned to: {scholar_name} (ID: {parent['scholar_id']})"
            )
            
            # Send message tagging the user if possible
            await context.bot.send_message(
                chat_id=SCHOLARS_GROUP_ID,
                text=f"{text_header}\n\n{esc(q['question_text'])}\n\n"
                     f"👉 {scholar_name}, please <b>REPLY</b> to answer.\n"
                     f"⚠️ Others: Click button to take over if needed.",
                reply_markup=InlineKeyboardMarkup(keyboard),
                parse_mode=constants.ParseMode.HTML
            )
            return

    # Default routing for new questions or unassigned follow-ups
    keyboard = [[InlineKeyboardButton("🙋 Claim & Answer", callback_data=f"sch_claim_{qid}")]]
    
    await context.bot.send_message(
        chat_id=SCHOLARS_GROUP_ID,
        text=f"{text_header}\n\n{esc(q['question_text'])}",
        reply_markup=InlineKeyboardMarkup(keyboard),
        parse_mode=constants.ParseMode.HTML
    )

async def handle_scholar_claim(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    data = query.data.split("_")
    action = data[1] # 'claim' or 'force'
    qid = int(data[2])
    
    scholar = update.effective_user
    scholar_name = get_scholar_display_name(scholar)
    
    q = await DB.get_question(qid)
    
    # Validation checks
    if not q:
        await query.answer("Question not found.", show_alert=True)
        return

    # If simple claim, check if already taken
    if action == "claim" and q['status'] != 'approved':
        await query.edit_message_text(
            f"⚠️ <b>Already claimed or processed.</b>\n\n{esc(q['question_text'])}", 
            parse_mode=constants.ParseMode.HTML
        )
        return
        
    # Apply assignment
    await DB.assign_scholar(qid, scholar.id, scholar_name)
    
    # Update the message in the group
    claim_text = f"🔒 <b>Claimed by {scholar_name}</b>"
    if action == "force":
        claim_text = f"🔄 <b>Taken over by {scholar_name}</b>"

    await query.edit_message_text(
        f"{claim_text}\n#ID_{qid}\n\n{esc(q['question_text'])}", 
        parse_mode=constants.ParseMode.HTML
    )
    
    # Prompt specific user to reply
    await context.bot.send_message(
        chat_id=SCHOLARS_GROUP_ID,
        text=f"💬 {scholar_name}, please <b>REPLY</b> to this message with your answer for #ID_{qid}.",
        reply_markup=ForceReply(selective=True),
        parse_mode=constants.ParseMode.HTML
    )

async def handle_scholar_reply(update: Update, context: ContextTypes.DEFAULT_TYPE):
    # Ensure it's a reply in the scholars group
    if update.effective_chat.id != SCHOLARS_GROUP_ID: return
    if not update.message.reply_to_message: return
    
    # ROBUSTNESS: Check both the replied text (if available) and the text of the reply object
    replied_text = update.message.reply_to_message.text or ""
    
    # Extract ID
    match = re.search(r"#ID_(\d+)", replied_text)
    if not match: return
    
    qid = int(match.group(1))
    answer = update.message.text
    scholar_id = update.effective_user.id
    
    q = await DB.get_question(qid)
    
    if not q: return
    if q['status'] != 'answering':
        await update.message.reply_text("⚠️ This question is not in 'answering' status (maybe already answered?).")
        return

    # LOCK CHECK: Only the assigned scholar can answer
    if q['scholar_id'] != scholar_id:
        await update.message.reply_text(
            f"✋ This question is assigned to {q.get('scholar_name', 'another scholar')}.\n"
            f"If you want to answer, please find the main message and click 'Take Over'."
        )
        return
    
    # Save Answer
    await DB.save_answer(qid, answer)
    await update.message.reply_text("✅ Answer published!")
    
    # Notify User
    fup_kb = [[InlineKeyboardButton("💬 Ask Follow-up", callback_data=f"usr_fup_{qid}")]]
    try:
        user_msg = (
            f"🌟 <b>New Reply</b>\n\n"
            f"<b>Q:</b> {esc(q['question_text'])}\n\n"
            f"<b>A:</b> {esc(answer)}\n\n"
            f"<i>Answered by: {esc(q.get('scholar_name', 'Scholar'))}</i>"
        )
        await context.bot.send_message(
            q['user_id'],
            user_msg,
            reply_markup=InlineKeyboardMarkup(fup_kb),
            parse_mode=constants.ParseMode.HTML
        )
    except Forbidden: pass
    
    # Post to Public Channel
    if PUBLIC_CHANNEL_ID:
        channel_text = ""
        
        # Add context if it's a follow-up
        if q['parent_id']:
            parent = await DB.get_question(q['parent_id'])
            if parent:
                channel_text += f"📜 <b>Context:</b> <i>{esc(parent['question_text'][:100])}...</i>\n\n"
        
        channel_text += (
            f"❓ <b>Question:</b>\n{esc(q['question_text'])}\n\n"
            f"💡 <b>Answer:</b>\n<tg-spoiler>{esc(answer)}</tg-spoiler>"
        )
        
        try:
            await context.bot.send_message(chat_id=PUBLIC_CHANNEL_ID, text=channel_text, parse_mode=constants.ParseMode.HTML)
        except Exception as e:
            logger.error(f"Failed to post to channel: {e}")

async def handle_user_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    
    try:
        _, _, qid = query.data.split("_")
        context.user_data["pending_followup_parent"] = int(qid)
        await query.message.reply_text(
            "💬 <b>Follow-up Mode</b>\n\n"
            "Please type your follow-up question now. I will link it to the previous answer.",
            parse_mode=constants.ParseMode.HTML
        )
    except Exception as e:
        logger.error(e)
        await query.message.reply_text("❌ Error initiating follow-up.")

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
        logger.error("Missing TELEGRAM_BOT_TOKEN")
        return
    if not DATABASE_URL:
        logger.error("Missing DATABASE_URL")
        return

    await init_db()
    
    # Start health server in background
    asyncio.create_task(start_health_server())

    app = Application.builder().token(TOKEN).build()
    
    # Commands
    app.add_handler(CommandHandler("start", start_cmd))
    
    # Messages
    app.add_handler(MessageHandler(filters.TEXT & filters.ChatType.PRIVATE, handle_user_message))
    app.add_handler(MessageHandler(filters.REPLY & filters.Chat(SCHOLARS_GROUP_ID), handle_scholar_reply))
    
    # Callbacks
    app.add_handler(CallbackQueryHandler(handle_admin_callback, pattern="^adm_"))
    app.add_handler(CallbackQueryHandler(handle_scholar_claim, pattern="^sch_"))
    app.add_handler(CallbackQueryHandler(handle_user_callback, pattern="^usr_fup_"))

    logger.info("Bot starting...")
    await app.initialize()
    await app.start()
    await app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    
    # Keep alive indefinitely
    await asyncio.Event().wait()

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass