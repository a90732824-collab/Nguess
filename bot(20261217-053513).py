import os
import re
import html
import uuid
import random
import threading
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from telegram import Update, BotCommand
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    ContextTypes,
    filters,
)

from db_compat import connect_db

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is missing. Add it in Render > Environment.")

DB = connect_db()

ROUND_SECONDS = 5 * 60
NORMAL_REWARD = 50
STREAK_MILESTONE = 50
STREAK_BONUS = 3000

# One active round per group, shared by all users in that group.
active_rounds = {}


def get_db():
    # Reuse the adapter connection; it reconnects to Neon when needed.
    return DB


def ensure_schema():
    db = get_db()
    cur = db.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS nguess_stats (
            user_id BIGINT PRIMARY KEY,
            streak BIGINT NOT NULL DEFAULT 0
        )
    """)
    db.commit()


def normalize_answer(value):
    value = unicodedata.normalize("NFKD", value or "")
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.casefold()
    return "".join(ch for ch in value if ch.isalnum())


def get_random_character():
    db = get_db()
    cur = db.cursor()
    cur.execute("""
        SELECT id, name, image_file_id
        FROM characters
        WHERE name IS NOT NULL
          AND TRIM(name) <> ''
          AND image_file_id IS NOT NULL
          AND TRIM(image_file_id) <> ''
        ORDER BY RANDOM()
        LIMIT 1
    """)
    row = cur.fetchone()
    return row


async def spawn_round(chat_id, context):
    if chat_id in active_rounds:
        return

    character = get_random_character()
    if not character:
        await context.bot.send_message(
            chat_id=chat_id,
            text=(
                "NGuess could not find any characters with saved Telegram "
                "images in the Waifu database. Please check characters.image_file_id."
            ),
        )
        return

    character_id, character_name, image_file_id = character
    round_id = uuid.uuid4().hex

    caption = (
        "🎭 NGUESS — GUESS THE CHARACTER!\n\n"
        "Reply to this photo with the character's name.\n"
        "🏆 First correct answer: +50 coins\n"
        "⏳ Time limit: 5 minutes"
    )

    try:
        message = await context.bot.send_photo(
            chat_id=chat_id,
            photo=image_file_id,
            caption=caption,
        )
    except Exception:
        # Keep the round playable even if a stored Telegram file_id is invalid.
        message = await context.bot.send_message(
            chat_id=chat_id,
            text=caption + "\n\n⚠️ Character image could not be loaded.",
        )

    timeout_job = context.job_queue.run_once(
        round_timeout,
        when=ROUND_SECONDS,
        data={"chat_id": chat_id, "round_id": round_id},
        name=f"nguess-timeout-{chat_id}-{round_id}",
    )

    active_rounds[chat_id] = {
        "round_id": round_id,
        "character_id": character_id,
        "answer": character_name,
        "message_id": message.message_id,
        "timeout_job": timeout_job,
    }


async def start_game(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    chat = update.effective_chat

    if chat.type not in ("group", "supergroup"):
        await message.reply_text("Add NGuess to a group and use /nguess there.")
        return

    if chat.id in active_rounds:
        await message.reply_text(
            "⚡ NGuess is already running in this group. "
            "Reply to the current character photo!"
        )
        return

    await message.reply_text("🎮 NGuess started! Get ready...")
    await spawn_round(chat.id, context)


async def round_timeout(context: ContextTypes.DEFAULT_TYPE):
    data = context.job.data
    chat_id = data["chat_id"]
    round_id = data["round_id"]

    current = active_rounds.get(chat_id)
    if not current or current["round_id"] != round_id:
        return

    answer = current["answer"]
    del active_rounds[chat_id]

    await context.bot.send_message(
        chat_id=chat_id,
        text=f"⏰ Time's up! The answer was: {answer}\n\nNext character coming up...",
    )
    await spawn_round(chat_id, context)


async def handle_guess(update: Update, context: ContextTypes.DEFAULT_TYPE):
    message = update.effective_message
    user = update.effective_user
    chat = update.effective_chat

    if not message or not user or user.is_bot or not message.reply_to_message:
        return
    if chat.type not in ("group", "supergroup"):
        return

    current = active_rounds.get(chat.id)
    if not current:
        return

    # Only accept replies to the current NGuess character message.
    if message.reply_to_message.message_id != current["message_id"]:
        return

    guess = normalize_answer(message.text)
    answer = normalize_answer(current["answer"])

    db = get_db()
    cur = db.cursor()

    # Ensure the player exists without changing an existing coin balance.
    cur.execute(
        "INSERT OR IGNORE INTO users (user_id, name, coins) VALUES (?, ?, 0)",
        (user.id, user.first_name or "Player"),
    )
    cur.execute(
        "UPDATE users SET name = ? WHERE user_id = ?",
        (user.first_name or "Player", user.id),
    )
    cur.execute(
        "INSERT OR IGNORE INTO nguess_stats (user_id, streak) VALUES (?, 0)",
        (user.id,),
    )

    if guess != answer:
        cur.execute(
            "UPDATE nguess_stats SET streak = 0 WHERE user_id = ?",
            (user.id,),
        )
        db.commit()
        await message.reply_text("❌ Wrong answer! Your NGuess streak is now 0.")
        return

    # First correct reply wins; remove the round before awarding to prevent
    # another reply from claiming the same character.
    del active_rounds[chat.id]
    current["timeout_job"].schedule_removal()

    cur.execute(
        "UPDATE nguess_stats SET streak = streak + 1 WHERE user_id = ?",
        (user.id,),
    )
    cur.execute(
        "SELECT streak FROM nguess_stats WHERE user_id = ?",
        (user.id,),
    )
    streak_row = cur.fetchone()
    streak = int(streak_row[0]) if streak_row else 1

    bonus = STREAK_BONUS if streak % STREAK_MILESTONE == 0 else 0
    reward = NORMAL_REWARD + bonus

    # This updates the SAME users.coins balance used by the Waifu Bot.
    cur.execute(
        "UPDATE users SET coins = COALESCE(coins, 0) + ? WHERE user_id = ?",
        (reward, user.id),
    )
    db.commit()

    bonus_line = (
        f"\n🎉 {streak}-STREAK MILESTONE! +{STREAK_BONUS:,} bonus coins!"
        if bonus
        else ""
    )

    await message.reply_text(
        f"✅ Correct! {html.escape(user.first_name or 'Player')} guessed "
        f"{html.escape(current['answer'])}!\n"
        f"🪙 Reward: +{reward:,} coins\n"
        f"🔥 Streak: {streak}{bonus_line}\n\n"
        "Next character coming up..."
    )

    # Small pause so the win announcement appears before the next photo.
    context.job_queue.run_once(
        spawn_next_round,
        when=2,
        data={"chat_id": chat.id},
        name=f"nguess-next-{chat.id}",
    )


async def spawn_next_round(context: ContextTypes.DEFAULT_TYPE):
    chat_id = context.job.data["chat_id"]
    if chat_id not in active_rounds:
        await spawn_round(chat_id, context)


async def streak_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user = update.effective_user
    db = get_db()
    cur = db.cursor()
    cur.execute(
        "SELECT streak FROM nguess_stats WHERE user_id = ?",
        (user.id,),
    )
    row = cur.fetchone()
    streak = int(row[0]) if row else 0
    next_milestone = STREAK_MILESTONE - (streak % STREAK_MILESTONE)
    if next_milestone == 0:
        next_milestone = STREAK_MILESTONE

    await update.effective_message.reply_text(
        f"🔥 Your NGuess streak: {streak}\n"
        f"🎁 Next +{STREAK_BONUS:,} bonus in {next_milestone} correct answers."
    )


async def help_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text(
        "🎭 NGuess Commands\n\n"
        "/nguess — Start the guessing game in a group\n"
        "/streak — Check your current streak\n"
        "/nghelp — Show this help\n\n"
        "Reply to the current character photo with its name.\n"
        "Correct: +50 coins. Every 50-streak milestone: +3,000 bonus coins.\n"
        "Wrong answer resets your streak. A timeout does not reset anyone's streak."
    )


async def post_init(application: Application):
    await application.bot.set_my_commands([
        BotCommand("nguess", "Start NGuess in this group"),
        BotCommand("streak", "Check your NGuess streak"),
        BotCommand("nghelp", "NGuess help"),
    ])


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"NGuess is running")

    def do_HEAD(self):
        self.send_response(200)
        self.end_headers()

    def log_message(self, *_args):
        pass


def start_health_server():
    port = int(os.environ.get("PORT", "10000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def main():
    ensure_schema()
    start_health_server()

    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )

    application.add_handler(CommandHandler("nguess", start_game))
    application.add_handler(CommandHandler("streak", streak_command))
    application.add_handler(CommandHandler("nghelp", help_command))
    application.add_handler(
        MessageHandler(
            filters.TEXT & ~filters.COMMAND & filters.REPLY,
            handle_guess,
        )
    )

    print("NGuess started.")
    application.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
