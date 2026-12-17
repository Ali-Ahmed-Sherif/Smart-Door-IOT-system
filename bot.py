"""
Telegram bot: answers your commands from the events in MongoDB.

Run:  python bot.py
Commands: /start /status /last /today /denied /reset
Any other text message goes to the AI assistant (assistant.py).
"""
import asyncio
import html
import os
import re
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from pymongo import DESCENDING, MongoClient
from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

import assistant

load_dotenv()

TOKEN = os.getenv("TELEGRAM_TOKEN", "")
MY_CHAT_ID = int(os.getenv("TELEGRAM_CHAT_ID", "0"))
LOCAL_TZ = ZoneInfo(os.getenv("TIMEZONE", "Africa/Cairo"))

db = MongoClient(os.getenv("MONGO_URI", "mongodb://localhost:27017"))[os.getenv("MONGO_DB", "smarthome")]
events = db["events"]


def to_telegram_html(text: str) -> str:
    """The LLM writes Markdown (**bold**). Telegram shows it raw, so convert it to Telegram's HTML."""
    text = html.escape(text, quote=False)
    text = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", text, flags=re.S)
    return re.sub(r"`([^`\n]+)`", r"<code>\1</code>", text)


def is_me(update: Update) -> bool:
    return update.effective_chat is not None and update.effective_chat.id == MY_CHAT_ID


def local(t: datetime) -> datetime:
    if t.tzinfo is None:               # Mongo returns naive UTC datetimes
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(LOCAL_TZ)


def fmt(e: dict) -> str:
    line = f"{local(e['time']):%d/%m %H:%M:%S}  {e['type']}"
    if e.get("uid"):
        line += f"  ({e['uid']})"
    return line


async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_me(update):
        return
    await update.message.reply_text(
        "Smart home bot ready.\n"
        "/status - current system & door state\n"
        "/last - last 10 events\n"
        "/today - summary of today\n"
        "/denied - unknown tag attempts\n"
        "/reset - clear the chat memory\n\n"
        "Or just ask me, e.g. \"when was the door last opened?\" or \"did anyone try a wrong card today?\""
    )


async def status(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_me(update):
        return
    sys_ev = events.find_one({"type": {"$in": ["system_on", "system_off"]}}, sort=[("time", DESCENDING)])
    door_ev = events.find_one({"type": {"$in": ["door_open", "door_close"]}}, sort=[("time", DESCENDING)])
    last_ev = events.find_one(sort=[("time", DESCENDING)])

    system = "unknown" if not sys_ev else ("ON 🔓" if sys_ev["type"] == "system_on" else "OFF 🔒")
    door = "unknown" if not door_ev else ("OPEN" if door_ev["type"] == "door_open" else "CLOSED")
    seen = f"{local(last_ev['time']):%H:%M:%S}" if last_ev else "never"
    await update.message.reply_text(f"System: {system}\nDoor: {door}\nLast event: {seen}")


async def last(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_me(update):
        return
    docs = list(events.find().sort("time", DESCENDING).limit(10))
    await update.message.reply_text("\n".join(fmt(e) for e in docs) or "No events yet")


async def today(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_me(update):
        return
    start_local = datetime.now(LOCAL_TZ).replace(hour=0, minute=0, second=0, microsecond=0)
    since = start_local.astimezone(timezone.utc)
    pipeline = [
        {"$match": {"time": {"$gte": since}}},
        {"$group": {"_id": "$type", "count": {"$sum": 1}}},
        {"$sort": {"count": -1}},
    ]
    rows = list(events.aggregate(pipeline))
    if not rows:
        await update.message.reply_text("No events today")
        return
    text = "Today:\n" + "\n".join(f"{r['_id']}: {r['count']}" for r in rows)
    await update.message.reply_text(text)


async def denied(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_me(update):
        return
    since = datetime.now(timezone.utc) - timedelta(days=7)
    docs = list(events.find({"type": "tag_denied", "time": {"$gte": since}}).sort("time", DESCENDING).limit(10))
    if not docs:
        await update.message.reply_text("No unknown tag attempts in the last 7 days ✅")
        return
    await update.message.reply_text(f"{len(docs)} attempt(s) in the last 7 days:\n" + "\n".join(fmt(e) for e in docs))


# ---------- AI chat ----------
HISTORY_TURNS = 6                                     # remember the last 6 question/answer pairs
history = defaultdict(lambda: deque(maxlen=HISTORY_TURNS * 2))


async def reset(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_me(update):
        return
    history[update.effective_chat.id].clear()
    await update.message.reply_text("Chat memory cleared.")


async def chat(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    if not is_me(update):
        return
    chat_id = update.effective_chat.id
    question = update.message.text
    await ctx.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    try:
        # Groq client is blocking: run it in a thread so the bot stays responsive
        answer = await asyncio.to_thread(assistant.ask, question, list(history[chat_id]))
    except Exception as e:
        print("[assistant] error:", e)
        answer = "Sorry, the assistant is unavailable right now. Try again in a moment."
    history[chat_id].append({"role": "user", "content": question})
    history[chat_id].append({"role": "assistant", "content": answer})
    try:
        await update.message.reply_text(to_telegram_html(answer), parse_mode=ParseMode.HTML)
    except BadRequest:                     # formatting rejected by Telegram: send it as plain text
        await update.message.reply_text(answer)


def main():
    if not TOKEN or not MY_CHAT_ID:
        raise SystemExit("Set TELEGRAM_TOKEN and TELEGRAM_CHAT_ID in .env first")
    app = Application.builder().token(TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(CommandHandler("last", last))
    app.add_handler(CommandHandler("today", today))
    app.add_handler(CommandHandler("denied", denied))
    app.add_handler(CommandHandler("reset", reset))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat))
    print("Bot running... (Ctrl+C to stop)")
    app.run_polling()


if __name__ == "__main__":
    main()
